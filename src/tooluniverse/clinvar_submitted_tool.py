"""
ClinVar Submitted (per-submitter / SCV) Records Tool

The standard ClinVar tools (ClinVarSearchVariants / GetVariantDetails /
GetClinicalSignificance) use esearch/esummary and expose only the AGGREGATE
germline classification for a variant. They do NOT return the individual
submitter assertions (SCV / ClinicalAssertion records).

This tool fills that gap. It calls NCBI eutils efetch on the ``clinvar`` db
with ``rettype=vcv`` to retrieve the full ``VariationArchive`` XML, then parses
every ``ClinicalAssertion`` (SCV) so callers can see who submitted what
classification, with which review status and for which condition.

Keyless endpoint (verified live):
    https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi
        ?db=clinvar&rettype=vcv&id=VCV000013961
"""

import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional

import requests

from .base_tool import BaseTool
from .provider_rate_limit import enforce_provider_rate_limit
from .tool_registry import register_tool


def _normalize_variant_id(raw: str) -> Optional[str]:
    """Normalize a user-supplied identifier to a VCV accession.

    Accepts:
      - A VCV accession (e.g. ``"VCV000013961"`` or lowercase ``"vcv13961"``)
      - A versioned VCV accession (e.g. ``"VCV000995609.18"``)
      - A bare ClinVar variation id (e.g. ``"13961"`` or ``13961``)

    Bare numeric ids are zero-padded to the ``VCV%09d`` form. A version suffix
    is preserved exactly. Returns ``None`` when the input cannot be interpreted.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None

    upper = text.upper()
    if upper.startswith("VCV"):
        accession = upper[3:]
        if accession.isdigit():
            return "VCV{:09d}".format(int(accession))
        base, separator, version = accession.partition(".")
        if separator and base.isdigit() and version.isdigit():
            return f"VCV{int(base):09d}.{version}"
        return None

    if text.isdigit():
        return "VCV{:09d}".format(int(text))

    return None


def _first_preferred_condition(trait_set: Optional[ET.Element]) -> Optional[str]:
    """Extract the condition name from a ClinicalAssertion TraitSet.

    Prefers the ``Preferred`` ElementValue; falls back to the first available
    Name ElementValue. Returns ``None`` when no usable name is present (some
    traits carry only an XRef and no Name).
    """
    if trait_set is None:
        return None

    fallback = None
    for trait in trait_set.findall("Trait"):
        for name in trait.findall("Name"):
            element_value = name.find("ElementValue")
            if element_value is None or not (element_value.text or "").strip():
                continue
            value = element_value.text.strip()
            if element_value.get("Type") == "Preferred":
                return value
            if fallback is None:
                fallback = value
    return fallback


def _assertion_classification(
    classification: Optional[ET.Element],
) -> Dict[str, Optional[str]]:
    """Pull the classification value, type, review status and eval date from an SCV.

    A ClinicalAssertion carries exactly one of GermlineClassification,
    SomaticClinicalImpact or OncogenicityClassification. Note the SCV-level
    somatic tag is ``SomaticClinicalImpact`` (whose text is a tier such as
    "Tier I - Strong"), distinct from the aggregate-level
    ``SomaticClinicalImpactClassification`` tag.
    """
    empty = {
        "classification": None,
        "classification_type": None,
        "review_status": None,
        "last_evaluated": None,
    }
    if classification is None:
        return empty

    value = None
    classification_type = None
    for tag, label in (
        ("GermlineClassification", "germline"),
        ("SomaticClinicalImpact", "somatic_clinical_impact"),
        ("OncogenicityClassification", "oncogenicity"),
    ):
        element = classification.find(tag)
        if element is not None and (element.text or "").strip():
            value = element.text.strip()
            classification_type = label
            break

    return {
        "classification": value,
        "classification_type": classification_type,
        "review_status": classification.findtext("ReviewStatus"),
        "last_evaluated": classification.get("DateLastEvaluated"),
    }


def _aggregate_classification(
    classifications: Optional[ET.Element],
) -> Dict[str, Optional[str]]:
    """Pull the aggregate (record-level) classification from Classifications."""
    if classifications is None:
        return {"description": None, "review_status": None}

    for tag in (
        "GermlineClassification",
        "SomaticClinicalImpact",
        "OncogenicityClassification",
    ):
        block = classifications.find(tag)
        if block is not None:
            return {
                "description": block.findtext("Description"),
                "review_status": block.findtext("ReviewStatus"),
            }
    return {"description": None, "review_status": None}


def _observed_in_details(assertion: ET.Element) -> Dict[str, Any]:
    """Who was observed, how, and with what features, from an SCV's ObservedInList.

    These are per-submission facts the aggregate record cannot carry, and a
    caller weighing two disagreeing submitters needs them: "clinical testing on
    an affected germline sample" and "curation from literature" are not the
    same evidence. Measured on VCV000013961 (BRAF V600E, 45 submissions):
    MethodType, Origin and AffectedStatus are present on all 45, Sex on 5 and
    Age on 4, and clinical features arrive as HPO cross-references under a
    Finding TraitSet rather than a ClinicalFeaturesList.

    An assertion may carry several ObservedIn blocks, so each value is a list
    in document order with duplicates removed, and an absent element yields an
    empty list rather than a null that reads like "unknown".
    """

    def _uniq(values):
        seen, out = set(), []
        for value in values:
            text = (value or "").strip()
            if text and text not in seen:
                seen.add(text)
                out.append(text)
        return out

    methods, origins, affected, sexes, ages, features = [], [], [], [], [], []
    families = None
    for observed in assertion.findall("ObservedInList/ObservedIn"):
        methods.extend(e.text for e in observed.findall("Method/MethodType"))
        sample = observed.find("Sample")
        if sample is not None:
            origins.extend(e.text for e in sample.findall("Origin"))
            affected.extend(e.text for e in sample.findall("AffectedStatus"))
            sexes.extend(e.text for e in sample.findall("Sex"))
            for age in sample.findall("Age"):
                value = (age.text or "").strip()
                if not value:
                    continue
                ages.append(
                    {
                        "type": age.get("Type"),
                        "value": value,
                        "unit": age.get("age_unit"),
                    }
                )
            family = sample.find("FamilyData")
            if family is not None and family.get("NumFamiliesWithVariant"):
                families = family.get("NumFamiliesWithVariant")
        for trait in observed.findall('TraitSet[@Type="Finding"]/Trait'):
            name = None
            for element in trait.findall("Name/ElementValue"):
                if (element.text or "").strip():
                    name = element.text.strip()
                    break
            hpo = None
            for xref in trait.findall("XRef"):
                if xref.get("DB") == "HP":
                    hpo = xref.get("ID")
                    break
            if name or hpo:
                features.append(
                    {
                        "name": name,
                        "hpo_id": hpo,
                        "status": trait.get("ClinicalFeaturesAffectedStatus"),
                    }
                )

    return {
        "collection_methods": _uniq(methods),
        "origins": _uniq(origins),
        "affected_status": _uniq(affected),
        "sex": _uniq(sexes),
        "ages": ages,
        "clinical_features": features,
        "families_with_variant": families,
    }


def _assertion_method(assertion: ET.Element) -> Optional[str]:
    """The guideline the submitter says it classified under, when declared."""
    for attribute in assertion.findall("AttributeSet/Attribute"):
        if attribute.get("Type") == "AssertionMethod":
            text = (attribute.text or "").strip()
            if text:
                return text
    return None


def _citation_ids(assertion: ET.Element) -> List[str]:
    """PubMed ids cited by this submission's classification, in document order."""
    seen, out = set(), []
    for citation in assertion.findall("Classification/Citation"):
        for identifier in citation.findall("ID"):
            if identifier.get("Source") != "PubMed":
                continue
            text = (identifier.text or "").strip()
            if text and text not in seen:
                seen.add(text)
                out.append(text)
    return out


# The locations a ClinicalAssertion cites literature (Fix-F01-20261013:
# confirmed against live VCV000013961 XML): a citation attached to the
# classification itself (e.g. the functional-study basis of a Pathogenic
# call), a citation attached to an AttributeSet (e.g. the methodology
# reference of the asserting lab), a citation on observed evidence under
# ObservedInList/ObservedIn/ObservedData, and a Citation placed directly
# under the ClinicalAssertion. All are reported, each with its provenance,
# because the same PMID can legitimately appear in several places for
# different reasons.
_CITATION_SOURCE_PATHS = (
    "Citation",
    "Classification/Citation",
    "AttributeSet/Citation",
    "ObservedInList/ObservedIn/ObservedData/Citation",
)


def _citations_from_assertion(
    assertion: ET.Element, warnings: List[str]
) -> List[Dict[str, Any]]:
    """Collect per-submitter citations from a ClinicalAssertion.

    Returns ``[{"pmid": ..., "title": None, "source_path": ...}, ...]`` --
    titles are backfilled later from PubMed esummary. Only PubMed-sourced
    IDs are exposed as ``pmid``; any other citation source is recorded as a
    warning instead of being silently dropped. Duplicate (pmid, source_path)
    pairs within the same submission are collapsed; the same PMID under a
    DIFFERENT source_path is kept so the classification-vs-methodology-vs-
    observed-evidence provenance survives.

    Fix-F01-20261013: every ``Citation`` element in the assertion is
    located by its relative path; a Citation found at a path OUTSIDE
    ``_CITATION_SOURCE_PATHS`` is disclosed as a parse warning (so
    ``citations_complete`` flips to False) rather than silently dropped --
    no unfounded recursive collection of IDs from unknown locations.
    """
    citations: List[Dict[str, Any]] = []
    seen = set()
    scv_hint = None
    accession = assertion.find("ClinVarAccession")
    if accession is not None:
        scv_hint = accession.get("Accession")
    known_paths = frozenset(_CITATION_SOURCE_PATHS)
    warned_paths = set()
    # ElementTree elements carry no parent pointer: map descendants to
    # parents once so each Citation's path relative to the assertion can
    # be reconstructed cheaply.
    parent_of = {child: parent for parent in assertion.iter() for child in parent}
    for citation in assertion.iter("Citation"):
        parts: List[str] = []
        node: Optional[ET.Element] = citation
        while node is not assertion:
            parts.append(node.tag)
            node = parent_of.get(node)
        source_path = "/".join(reversed(parts))
        if source_path not in known_paths:
            if source_path not in warned_paths:
                warned_paths.add(source_path)
                warnings.append(
                    f"{scv_hint or 'submission'}: citation present at "
                    f"unsupported location {source_path!r}; not captured"
                )
            continue
        for id_element in citation.findall("ID"):
            source = id_element.get("Source")
            pmid = (id_element.text or "").strip()
            if not pmid:
                continue
            if source != "PubMed":
                warnings.append(
                    f"{scv_hint or 'submission'} {source_path}: citation "
                    f"ID source {source!r} is not PubMed; not exposed as pmid"
                )
                continue
            key = (pmid, source_path)
            if key in seen:
                continue
            seen.add(key)
            citations.append({"pmid": pmid, "title": None, "source_path": source_path})
    return citations


@register_tool("ClinVarSubmittedRecordsTool")
class ClinVarSubmittedRecordsTool(BaseTool):
    """Return per-submitter (SCV / ClinicalAssertion) ClinVar records."""

    EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

    def __init__(self, tool_config):
        super().__init__(tool_config)
        self.timeout = 30

    def run(
        self, arguments=None, stream_callback=None, use_cache=False, validate=True
    ) -> Dict[str, Any]:
        arguments = arguments or {}
        raw_id = arguments.get("variant_id")
        if raw_id is None or str(raw_id).strip() == "":
            return {
                "status": "error",
                "error": "Parameter 'variant_id' is required (a VCV accession "
                "like 'VCV000013961' or a bare ClinVar variation id like '13961').",
            }

        vcv = _normalize_variant_id(raw_id)
        if vcv is None:
            return {
                "status": "error",
                "error": (
                    f"Could not interpret variant_id={raw_id!r} as a VCV accession "
                    "or a numeric ClinVar variation id."
                ),
            }

        params = {"db": "clinvar", "rettype": "vcv", "id": vcv}
        # NCBI publishes its ceiling in the response -- X-Ratelimit-Limit: 3
        # without a key, 10 with one -- and pubmed, icite and medgen already
        # share a process-wide "ncbi" bucket at those rates. This tool called
        # efetch with neither the key nor the bucket, so a sweep running it
        # alongside those three spent their budget as well as its own, and it
        # answered "NCBI efetch returned HTTP 429". Same provider, same bucket.
        api_key = self.credential("NCBI_API_KEY") or ""
        if api_key:
            params["api_key"] = api_key
        enforce_provider_rate_limit("ncbi", api_key, 10.0 if api_key else 3.0)
        try:
            response = requests.get(
                self.EFETCH_URL,
                params=params,
                timeout=self.timeout,
                headers={"User-Agent": "ToolUniverse/1.0"},
            )
        except requests.exceptions.RequestException as exc:
            return {
                "status": "error",
                "error": f"Request to NCBI efetch failed: {exc}",
                "variant_id": vcv,
            }

        if response.status_code != 200:
            return {
                "status": "error",
                "error": (
                    f"NCBI efetch returned HTTP {response.status_code} for {vcv}."
                ),
                "variant_id": vcv,
            }

        if not response.content or not response.content.strip():
            return {
                "status": "error",
                "error": f"Empty ClinVar XML response for {vcv}; no record was returned.",
                "variant_id": vcv,
            }

        try:
            root = ET.fromstring(response.content)
        except ET.ParseError as exc:
            return {
                "status": "error",
                "error": f"Failed to parse ClinVar XML for {vcv}: {exc}",
                "variant_id": vcv,
            }

        variation_archive = root.find("VariationArchive")
        if variation_archive is None:
            return {
                "status": "error",
                "error": (
                    f"No VariationArchive found for {vcv}. The id may not exist "
                    "in ClinVar, or it may be a non-classified record."
                ),
                "variant_id": vcv,
            }

        if "." in vcv:
            requested_accession, requested_version = vcv.rsplit(".", 1)
            response_accession = variation_archive.get("Accession")
            response_version = variation_archive.get("Version")
            if response_accession != requested_accession:
                return {
                    "status": "error",
                    "error": (
                        f"ClinVar accession mismatch for {vcv}: response contains "
                        f"{response_accession or 'no accession'}; no fallback was attempted."
                    ),
                    "variant_id": vcv,
                }
            if not response_version:
                return {
                    "status": "error",
                    "error": (
                        f"ClinVar response for {vcv} has no Version attribute; "
                        "the requested version cannot be verified and no fallback was attempted."
                    ),
                    "variant_id": vcv,
                }
            if response_version != requested_version:
                return {
                    "status": "error",
                    "error": (
                        f"ClinVar version mismatch for {vcv}: response contains "
                        f"version {response_version}; no fallback was attempted."
                    ),
                    "variant_id": vcv,
                }

        return self._build_result(vcv, variation_archive)

    def _build_result(self, vcv: str, variation_archive: ET.Element) -> Dict[str, Any]:
        name = variation_archive.get("VariationName")
        variation_id = variation_archive.get("VariationID")

        # ClassifiedRecord holds the aggregate Classifications and the
        # per-submitter ClinicalAssertionList. IncludedRecord (sub-variants)
        # uses a different layout and has no ClinicalAssertionList.
        record = variation_archive.find("ClassifiedRecord")
        if record is None:
            record = variation_archive.find("IncludedRecord")

        aggregate = {"description": None, "review_status": None}
        submissions: List[Dict[str, Any]] = []
        citation_warnings: List[str] = []
        if record is not None:
            aggregate = _aggregate_classification(record.find("Classifications"))
            submissions, citation_warnings = self._parse_assertions(
                record.find("ClinicalAssertionList")
            )

        data = {
            "variation_id": variation_id,
            "vcv_accession": variation_archive.get("Accession") or vcv,
            "name": name,
            "aggregate_classification": aggregate["description"],
            "aggregate_review_status": aggregate["review_status"],
            "total_submissions": len(submissions),
            "submissions": submissions,
        }
        # Fix-E-20260918: expose each submitter's citation_details (PMID,
        # title, source path) and a single completeness flag. Titles are not in the
        # VCV XML, so they are backfilled with ONE batch PubMed esummary
        # request; backfill failure leaves title=None, records a warning and
        # flips citations_complete to False -- it never discards the variant
        # details that were already successfully retrieved.
        all_pmids = sorted(
            {
                citation["pmid"]
                for submission in submissions
                for citation in submission.get("citation_details", [])
            }
        )
        titles: Dict[str, Optional[str]] = {}
        if all_pmids:
            titles, backfill_warnings = self._backfill_pubmed_titles(all_pmids)
            citation_warnings.extend(backfill_warnings)
            for submission in submissions:
                for citation in submission.get("citation_details", []):
                    citation["title"] = titles.get(citation["pmid"])
            missing = [
                citation["pmid"]
                for submission in submissions
                for citation in submission.get("citation_details", [])
                if citation.get("title") is None
            ]
            if missing:
                citation_warnings.append(
                    "No PubMed title retrieved for PMID(s): "
                    + ", ".join(sorted(set(missing)))
                )
        # Fix-R2-20260922: complete only when BOTH parsing and enrichment
        # finished cleanly. "No citations at all" is complete, but a
        # parse warning must NOT be overridden by the empty-PMID shortcut
        # (e.g. a non-PubMed citation ID produced a warning and zero
        # outputtable PMIDs -- enrichment cannot be called complete).
        data["citations_complete"] = not citation_warnings and (
            not all_pmids or all(titles.get(pmid) is not None for pmid in all_pmids)
        )
        if citation_warnings:
            data["citation_warnings"] = citation_warnings
        metadata = {
            "source": "NCBI ClinVar efetch (rettype=vcv)",
            "endpoint": self.EFETCH_URL,
            "queried_id": vcv,
            "number_of_submissions_reported": variation_archive.get(
                "NumberOfSubmissions"
            ),
            "number_of_submitters_reported": variation_archive.get(
                "NumberOfSubmitters"
            ),
            "date_last_updated": variation_archive.get("DateLastUpdated"),
        }
        return {"status": "success", "data": data, "metadata": metadata}

    @staticmethod
    def _backfill_pubmed_titles(
        pmids: List[str],
    ) -> "tuple[Dict[str, Optional[str]], List[str]]":
        """Fetch article titles for PMIDs with ONE batch PubMed esummary call.

        Mirrors the request shape of pubmed_tool.py's summary fetch (same
        endpoint, same retmode) without adding a dependency on that tool's
        session/rate-limit machinery. Returns (titles, warnings); a failed
        fetch/parse yields ({}, [warning]) so every title stays None and
        citations_complete flips to False downstream.
        """
        url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
        try:
            response = requests.get(
                url,
                params={"db": "pubmed", "id": ",".join(pmids), "retmode": "json"},
                timeout=30,
                headers={"User-Agent": "ToolUniverse/1.0"},
            )
        except requests.exceptions.RequestException as exc:
            return {}, [f"PubMed title backfill request failed: {exc}"]
        if response.status_code != 200:
            return {}, [f"PubMed title backfill returned HTTP {response.status_code}"]
        try:
            payload = response.json()
        except ValueError as exc:
            return {}, [f"PubMed title backfill returned invalid JSON: {exc}"]
        # Fix-R2-20260922: the top-level JSON value is not guaranteed to be
        # an object -- a proxy can hand back [], null or a scalar, and
        # calling .get on those would raise AttributeError out of the tool
        # and discard the already-retrieved variant record.
        if not isinstance(payload, dict):
            return {}, [
                "PubMed title backfill response was not a JSON object "
                f"(got {type(payload).__name__}); all titles left unresolved"
            ]
        result = payload.get("result", {})
        if not isinstance(result, dict):
            return {}, ["PubMed title backfill response missing 'result' object"]
        titles: Dict[str, Optional[str]] = {}
        for pmid in pmids:
            article = result.get(pmid)
            if isinstance(article, dict):
                # Fix-R2-20260922: a title is only usable as a non-blank
                # string; missing/blank/wrong-typed values stay None so the
                # PMID is disclosed downstream as unresolved.
                title = article.get("title")
                titles[pmid] = (
                    title if isinstance(title, str) and title.strip() else None
                )
            else:
                titles[pmid] = None
        return titles, []

    @staticmethod
    def _parse_assertions(
        assertion_list: Optional[ET.Element],
    ) -> "tuple[List[Dict[str, Any]], List[str]]":
        """Return (submissions, parse_warnings)."""
        if assertion_list is None:
            return [], []

        parse_warnings: List[str] = []
        submissions: List[Dict[str, Any]] = []
        for assertion in assertion_list.findall("ClinicalAssertion"):
            accession = assertion.find("ClinVarAccession")
            classification = _assertion_classification(assertion.find("Classification"))
            scv_accession = None
            submitter = None
            org_id = None
            org_category = None
            if accession is not None:
                scv_accession = accession.get("Accession")
                version = accession.get("Version")
                if scv_accession and version:
                    scv_accession = f"{scv_accession}.{version}"
                submitter = accession.get("SubmitterName")
                org_id = accession.get("OrgID")
                org_category = accession.get("OrganizationCategory")

            # ContributesToAggregateClassification is an attribute of the
            # ClinicalAssertion itself. ClinVar shows it as the C/N badge
            # beside each submission, and without it a caller cannot tell
            # which of several disagreeing submitters the aggregate actually
            # counted.
            contributes = assertion.get("ContributesToAggregateClassification")
            record = {
                "scv_accession": scv_accession,
                "classification": classification["classification"],
                "classification_type": classification["classification_type"],
                "review_status": classification["review_status"],
                "submitter": submitter,
                "submitter_org_id": org_id,
                "submitter_category": org_category,
                "condition": _first_preferred_condition(assertion.find("TraitSet")),
                "last_evaluated": classification["last_evaluated"],
                "submission_date": assertion.get("SubmissionDate"),
                "date_last_updated": assertion.get("DateLastUpdated"),
                "contributes_to_aggregate_classification": (
                    None if contributes is None else contributes.lower() == "true"
                ),
                "assertion_method": _assertion_method(assertion),
                "citations": _citation_ids(assertion),
                "citation_details": _citations_from_assertion(
                    assertion, parse_warnings
                ),
            }
            record.update(_observed_in_details(assertion))
            submissions.append(record)
        return submissions, parse_warnings
