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

ClinVar represents three classification types -- germline, somatic clinical
impact and oncogenicity -- and a submitted record carries exactly one of them
(https://www.ncbi.nlm.nih.gov/clinvar/docs/clinsig/). The adapter therefore
keeps, next to the legacy fields:

- version and snapshot provenance (``vcv_version``, ``vcv_accession_versioned``,
  ``snapshot``) -- the VCV ``@Version`` a versioned request verified used to be
  discarded after the check;
- the per-type aggregate blocks (``aggregate_classifications``) and which type
  the legacy ``aggregate_classification`` came from
  (``aggregate_classification_type``), so a somatic-only record is never read as
  a germline aggregate;
- per-type counts (``classification_type_counts``) computed from each SCV's
  ``classification_type`` alone -- never from sample origin and never from the
  record total;
- per-SCV ``assertion_type`` (variation to disease / variation to included
  disease, distinct from the ``assertion_method`` guideline), the somatic
  ``somatic_impact_*`` attributes, ``record_status``, ``date_created``, an
  explicit ``assertion_flags`` list for malformed or removed assertions, and a
  conservative origin roll-up (``origin_categories``, ``origin_pattern``,
  ``is_de_novo``) beside the raw ``origins`` literals.

``independent_acmg_evidence`` is always ``false``: a submission is a submitter's
assertion about the variant, not ACMG/AMP criterion evidence, and
``contributes_to_aggregate_classification`` is ClinVar's own aggregation flag,
not an evidence weight.
"""

import hashlib
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from .base_tool import BaseTool
from .provider_rate_limit import enforce_provider_rate_limit
from .tool_registry import register_tool


# The three classification types and the XML element that carries each, at SCV
# level and -- with the SAME tag -- in the aggregate Classifications block
# (verified live on VCV000013961: there is no "SomaticClinicalImpactClassification"
# element). Order is ClinVar's, and it is the order the legacy aggregate fields
# have always used to pick "the first block".
_CLASSIFICATION_ELEMENTS: Tuple[Tuple[str, str], ...] = (
    ("GermlineClassification", "germline"),
    ("SomaticClinicalImpact", "somatic_clinical_impact"),
    ("OncogenicityClassification", "oncogenicity"),
)
_CLASSIFICATION_TYPE_BY_TAG = dict(_CLASSIFICATION_ELEMENTS)
_CLASSIFICATION_TYPES = tuple(label for _, label in _CLASSIFICATION_ELEMENTS)
# Children of a Classification that are not a classification value. Any other
# child is a type this adapter does not know and is flagged, never guessed.
_CLASSIFICATION_NON_VALUE_TAGS = frozenset({"ReviewStatus", "Citation", "Comment"})

# Conservative origin buckets beside the raw ``origins`` literals. Observed
# live on 2026-11-30: germline, somatic, unknown, de novo (VCV000013961,
# VCV004953512). The remaining entries are ClinVar's submission vocabulary;
# anything else is kept raw and bucketed as ``other`` rather than dropped.
# de novo and the inherited family are kept apart from ``germline`` on purpose:
# an origin is what a submitter observed, and one is never inferred from another.
_ORIGIN_CATEGORY_BY_LITERAL = {
    "germline": "germline",
    "somatic": "somatic",
    "de novo": "de_novo",
    "inherited": "inherited",
    "maternal": "inherited",
    "paternal": "inherited",
    "biparental": "inherited",
    "unknown": "unknown",
    "not provided": "unknown",
    "unspecified": "unknown",
    "not applicable": "unknown",
}


def _utc_now_iso() -> str:
    """Wall clock of the fetch, UTC, second precision (``snapshot.retrieved_at``)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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
) -> Dict[str, Any]:
    """Pull the classification value, type, review status and eval date from an SCV.

    A ClinicalAssertion carries exactly one of GermlineClassification,
    SomaticClinicalImpact or OncogenicityClassification, and the first of them
    with a non-blank value is what the legacy ``classification`` and
    ``classification_type`` report -- unchanged. Note the somatic tag is
    ``SomaticClinicalImpact`` at SCV level (whose text is a tier such as
    "Tier I - Strong"), and the aggregate Classifications block uses the same
    tag for its somatic entry.

    Added beside the legacy values: the somatic ``ClinicalImpactAssertionType``
    / ``ClinicalImpactClinicalSignificance`` / ``DrugForTherapeuticAssertion``
    attributes (therapeutic, diagnostic or prognostic -- not the assertion
    method guideline), and ``assertion_flags`` naming anything malformed: a
    missing Classification, a Classification with no type element, a type
    element whose text is blank, more than one type element, an unrecognized
    type element, or a somatic element without its assertion type. A flagged
    or blank value never becomes a type: it stays ``None``.
    """

    def _attr(element: Optional[ET.Element], name: str) -> Optional[str]:
        if element is None:
            return None
        value = (element.get(name) or "").strip()
        return value or None

    present: List[Tuple[str, ET.Element]] = []
    flags: List[str] = []
    if classification is not None:
        by_tag: Dict[str, ET.Element] = {}
        for child in classification:
            if child.tag in _CLASSIFICATION_TYPE_BY_TAG:
                by_tag[child.tag] = child
            elif child.tag not in _CLASSIFICATION_NON_VALUE_TAGS:
                flags.append(f"unrecognized_classification_element:{child.tag}")
        # ClinVar's order, not document order: the legacy fields have always
        # taken the first KNOWN element in this order.
        present = [
            (label, by_tag[tag])
            for tag, label in _CLASSIFICATION_ELEMENTS
            if tag in by_tag
        ]
        if not present and not flags:
            flags.append("classification_element_missing")
    else:
        flags.append("classification_missing")

    selected = next(
        (
            (label, element)
            for label, element in present
            if (element.text or "").strip()
        ),
        None,
    )
    if classification is not None and present and selected is None:
        flags.append("classification_text_empty")
    if len(present) > 1:
        flags.append("multiple_classification_elements")
    somatic = next(
        (element for label, element in present if label == "somatic_clinical_impact"),
        None,
    )
    if somatic is not None and _attr(somatic, "ClinicalImpactAssertionType") is None:
        flags.append("somatic_impact_assertion_type_missing")

    return {
        "classification": selected[1].text.strip() if selected else None,
        "classification_type": selected[0] if selected else None,
        "review_status": (
            classification.findtext("ReviewStatus")
            if classification is not None
            else None
        ),
        "last_evaluated": (
            classification.get("DateLastEvaluated")
            if classification is not None
            else None
        ),
        "somatic_impact_assertion_type": _attr(somatic, "ClinicalImpactAssertionType"),
        "somatic_impact_clinical_significance": _attr(
            somatic, "ClinicalImpactClinicalSignificance"
        ),
        "somatic_impact_drugs": _attr(somatic, "DrugForTherapeuticAssertion"),
        "assertion_flags": flags,
    }


def _aggregate_classifications(
    classifications: Optional[ET.Element],
) -> List[Dict[str, Optional[str]]]:
    """One entry per aggregate classification block, in document order.

    ClinVar reports an aggregate classification for each type that has
    submitted data, so a record may carry one, two or three blocks. Each is
    returned with the counts and dates ClinVar itself put on it. A block this
    adapter does not recognize is listed as ``unknown`` with its element name
    rather than dropped.
    """
    if classifications is None:
        return []
    blocks: List[Dict[str, Optional[str]]] = []
    for block in classifications:
        label = _CLASSIFICATION_TYPE_BY_TAG.get(block.tag)
        if label is None and block.tag not in _CLASSIFICATION_NON_VALUE_TAGS:
            label = "unknown"
        if label is None:
            continue
        blocks.append(
            {
                "classification_type": label,
                "element": block.tag,
                "description": block.findtext("Description"),
                "review_status": block.findtext("ReviewStatus"),
                "explanation": block.findtext("Explanation"),
                "date_last_evaluated": block.get("DateLastEvaluated"),
                "number_of_submissions": block.get("NumberOfSubmissions"),
                "number_of_submitters": block.get("NumberOfSubmitters"),
                "date_created": block.get("DateCreated"),
                "most_recent_submission": block.get("MostRecentSubmission"),
            }
        )
    return blocks


def _legacy_aggregate(
    blocks: List[Dict[str, Optional[str]]],
) -> Dict[str, Optional[str]]:
    """The legacy aggregate fields: the first KNOWN block in ClinVar's order.

    Preserved exactly (``aggregate_classification`` / ``aggregate_review_status``
    have always been the first of germline, somatic clinical impact,
    oncogenicity), now with ``aggregate_classification_type`` saying which type
    that was, so a somatic-only record cannot be read as a germline aggregate.
    """
    first = next(
        (
            block
            for block in blocks
            if block["classification_type"] in _CLASSIFICATION_TYPES
        ),
        None,
    )
    if first is None:
        return {
            "description": None,
            "review_status": None,
            "classification_type": None,
        }
    return {
        "description": first["description"],
        "review_status": first["review_status"],
        "classification_type": first["classification_type"],
    }


def _origin_summary(origins: List[str]) -> Dict[str, Any]:
    """Conservative roll-up of the raw ``origins`` literals.

    ``origin_categories`` buckets each literal (germline, somatic, de_novo,
    inherited, unknown, other); ``origin_pattern`` is the single category when
    there is one, ``mixed`` when several, or ``not_provided`` when no Origin
    element exists at all -- an explicit "unknown" stays distinct from a
    missing element. ``is_de_novo`` is the submitter's observation only: it is
    not a PS2/PM6 assertion (no parentage is confirmed here).
    """
    categories = sorted({_ORIGIN_CATEGORY_BY_LITERAL.get(o, "other") for o in origins})
    if not origins:
        pattern = "not_provided"
    elif len(categories) > 1:
        pattern = "mixed"
    else:
        pattern = categories[0]
    return {
        "origin_categories": categories,
        "origin_pattern": pattern,
        "is_de_novo": "de novo" in origins,
    }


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

    origins = _uniq(origins)
    return {
        "collection_methods": _uniq(methods),
        "origins": origins,
        "affected_status": _uniq(affected),
        "sex": _uniq(sexes),
        "ages": ages,
        "clinical_features": features,
        "families_with_variant": families,
        # Raw literals above; the conservative roll-up is derived from exactly
        # that list, so the two can never disagree.
        **_origin_summary(origins),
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

        return self._build_result(vcv, variation_archive, response.content)

    def _build_result(
        self,
        vcv: str,
        variation_archive: ET.Element,
        raw_content: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        name = variation_archive.get("VariationName")
        variation_id = variation_archive.get("VariationID")

        # ClassifiedRecord holds the aggregate Classifications and the
        # per-submitter ClinicalAssertionList. IncludedRecord (sub-variants)
        # uses a different layout and has no ClinicalAssertionList.
        record = variation_archive.find("ClassifiedRecord")
        if record is None:
            record = variation_archive.find("IncludedRecord")

        aggregate_blocks: List[Dict[str, Optional[str]]] = []
        submissions: List[Dict[str, Any]] = []
        citation_warnings: List[str] = []
        deleted_submissions: List[Dict[str, Optional[str]]] = []
        if record is not None:
            aggregate_blocks = _aggregate_classifications(
                record.find("Classifications")
            )
            submissions, citation_warnings = self._parse_assertions(
                record.find("ClinicalAssertionList")
            )
            deleted_submissions = _deleted_submissions(record)
        aggregate = _legacy_aggregate(aggregate_blocks)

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

        # Version and snapshot provenance. ``vcv_accession`` above keeps its
        # legacy unversioned value; the version a versioned request verified is
        # no longer dropped after the check. The snapshot names what was asked,
        # what was served, whether the version was pinned (``version_verified``
        # is null for an unversioned "latest" request -- nothing was verified),
        # ClinVar's own dates, the fetch clock, and a hash of the raw bytes.
        if "." in vcv:
            requested_id, requested_version = vcv.rsplit(".", 1)
        else:
            requested_id, requested_version = vcv, None
        base_accession = variation_archive.get("Accession") or requested_id
        vcv_version = (variation_archive.get("Version") or "").strip() or None
        vcv_accession_versioned = (
            f"{base_accession}.{vcv_version}" if vcv_version else None
        )
        record_type = variation_archive.get("RecordType")
        record_status = (
            variation_archive.findtext("RecordStatus") or ""
        ).strip() or None
        date_created = variation_archive.get("DateCreated")
        most_recent_submission = variation_archive.get("MostRecentSubmission")
        data.update(
            {
                "vcv_version": vcv_version,
                "vcv_accession_versioned": vcv_accession_versioned,
                "record_type": record_type,
                "record_status": record_status,
                "date_created": date_created,
                "most_recent_submission": most_recent_submission,
                "aggregate_classification_type": aggregate["classification_type"],
                "aggregate_classifications": aggregate_blocks,
                "classification_type_counts": _classification_type_counts(submissions),
                "deleted_submissions": deleted_submissions,
                "snapshot": {
                    "vcv_accession": base_accession,
                    "vcv_version": vcv_version,
                    "vcv_accession_versioned": vcv_accession_versioned,
                    "requested_id": vcv,
                    "requested_version": requested_version,
                    "version_verified": (
                        requested_version is not None
                        and requested_version == vcv_version
                    )
                    if requested_version is not None
                    else None,
                    "record_type": record_type,
                    "record_status": record_status,
                    "date_created": date_created,
                    "date_last_updated": variation_archive.get("DateLastUpdated"),
                    "most_recent_submission": most_recent_submission,
                    "retrieved_at": _utc_now_iso(),
                    "content_sha256": (
                        hashlib.sha256(raw_content).hexdigest()
                        if raw_content is not None
                        else None
                    ),
                },
                # A submission is a submitter's assertion about the variant
                # (ClinVar does not calculate it); it is not ACMG/AMP criterion
                # evidence and is never to be mapped to PS/PM/PP/BS/BP or scored.
                # ``contributes_to_aggregate_classification`` is ClinVar's own
                # aggregation flag, not an evidence weight.
                "independent_acmg_evidence": False,
            }
        )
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
            # RecordStatus is an element of the ClinicalAssertion (current /
            # replaced / removed). A missing element is an explicit null and is
            # never read as current.
            record_status = (assertion.findtext("RecordStatus") or "").strip() or None
            assertion_type = (assertion.findtext("Assertion") or "").strip() or None
            flags = list(classification["assertion_flags"])
            if record_status is None:
                flags.append("record_status_missing")
            elif record_status != "current":
                flags.append("record_status_not_current")
            if scv_accession is None:
                flags.append("clinvar_accession_missing")
            if assertion_type is None:
                flags.append("assertion_type_missing")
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
                # The <Assertion> element (variation to disease / variation to
                # included disease), which is not the assertion_method guideline.
                "assertion_type": assertion_type,
                "record_status": record_status,
                "record_is_current": None
                if record_status is None
                else record_status == "current",
                "date_created": assertion.get("DateCreated"),
                "somatic_impact_assertion_type": classification[
                    "somatic_impact_assertion_type"
                ],
                "somatic_impact_clinical_significance": classification[
                    "somatic_impact_clinical_significance"
                ],
                "somatic_impact_drugs": classification["somatic_impact_drugs"],
                "assertion_flags": flags,
            }
            record.update(_observed_in_details(assertion))
            submissions.append(record)
        return submissions, parse_warnings


def _classification_type_counts(
    submissions: List[Dict[str, Any]],
) -> Dict[str, Dict[str, int]]:
    """Per-type submission counts, always one entry per known type plus ``unknown``.

    Bucketed by each SCV's ``classification_type`` only -- never by sample
    origin, never by the record total -- so a submission whose type is missing
    or unreadable is counted under ``unknown`` and never under germline.
    ``current`` counts record_status == current; ``contributes_to_aggregate``
    counts ClinVar's own aggregation flag.
    """
    counts = {
        label: {"submissions": 0, "current": 0, "contributes_to_aggregate": 0}
        for label in _CLASSIFICATION_TYPES + ("unknown",)
    }
    for submission in submissions:
        bucket = counts.get(submission["classification_type"]) or counts["unknown"]
        bucket["submissions"] += 1
        if submission["record_is_current"] is True:
            bucket["current"] += 1
        if submission["contributes_to_aggregate_classification"] is True:
            bucket["contributes_to_aggregate"] += 1
    return counts


def _deleted_submissions(record: ET.Element) -> List[Dict[str, Optional[str]]]:
    """SCVs ClinVar already removed from the record (``DeletedSCVList``).

    These are not submissions and are never counted in ``total_submissions`` or
    the per-type counts; they are listed so a caller can see that a versioned
    SCV they hold was replaced.
    """
    deleted: List[Dict[str, Optional[str]]] = []
    for scv in record.findall("DeletedSCVList/SCV"):
        accession = scv.find("Accession")
        scv_accession = None
        if accession is not None:
            base = (accession.text or "").strip()
            version = (accession.get("Version") or "").strip()
            if base and version:
                scv_accession = f"{base}.{version}"
            elif base:
                scv_accession = base
        deleted.append(
            {
                "scv_accession": scv_accession,
                "date_deleted": (
                    accession.get("DateDeleted") if accession is not None else None
                ),
                "description": (scv.findtext("Description") or "").strip() or None,
            }
        )
    return deleted
