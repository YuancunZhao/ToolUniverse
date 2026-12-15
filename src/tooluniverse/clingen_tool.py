"""
ClinGen Database REST API Tool

This tool provides access to ClinGen (Clinical Genome Resource) data including:
- Gene-Disease Validity curations
- Dosage Sensitivity curations
- Clinical Actionability curations
- Variant Pathogenicity data

ClinGen is a NIH-funded resource providing authoritative information on
gene-disease relationships for use in clinical genomics.
"""

import requests
import csv
import io
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, List, Optional, Tuple
from urllib.parse import quote
from .base_tool import BaseTool
from .tool_registry import register_tool
from .http_utils import upstream_reason_suffix

# Base URLs for ClinGen APIs
CLINGEN_BASE_URL = "https://search.clinicalgenome.org"
HGNC_REST_BASE_URL = "https://rest.genenames.org"
ACTIONABILITY_ADULT_URL = "https://actionability.clinicalgenome.org/ac/Adult/api"
ACTIONABILITY_PEDIATRIC_URL = (
    "https://actionability.clinicalgenome.org/ac/Pediatric/api"
)
EREPO_BASE_URL = "https://erepo.clinicalgenome.org/evrepo/api"
ALLELE_REGISTRY_URL = "https://reg.genome.network/allele"

# CAid and ClinVar VariationID lookups use `summary/classifications` with exact
# matching instead of `classifications` (confirmed live):
#   * `classifications` stores an empty `caid` on some records, so `caid=`
#     misses them -- CA015543 (APC c.847C>T, Pathogenic) returned nothing
#   * its `caid` and `variationId` filters match on substring:
#     `variationId=804` returned 57 records, `caid=CA11913` two unrelated ones
#   * it can lag the current document version: CA16020878 is Likely
#     Pathogenic in v2.0.0 but Uncertain Significance there
# The summary endpoint answers a query with no match with HTTP 404. A few
# records carry no CAid in either endpoint; a CAid with no match is retried by
# the allele's ClinVar VariationIDs from the ClinGen Allele Registry.
_SUMMARY_COLUMN = {"caid": "caId", "variationId": "cvId"}
CSPEC_API_BASE_URL = "https://cspec.genome.network/cspec/api"
CSPEC_UI_DOC_URL = "https://cspec.genome.network/cspec/ui/svi/doc"

# Verified live (2026-11-20, re-confirmed 2026-12-01) against the CSpec index
# (https://cspec.genome.network/cspec/api/svis): GN015 version 1.0's only
# rule set 135641398 carries no gene binding, and the rule set's panel on the
# version-bound page (https://cspec.genome.network/cspec/ui/svi/doc/GN015
# ?version=1.0) is titled "Rules for Mitochondrial Genes". This is the ONLY
# unbound candidate whose scope is pre-verified; any new version or any other
# rule set id stays on the candidate-verification path. The pin lets the search
# filter the rule set locally; the resolver re-binds it to that page before it
# relies on it (see cspec_scope and cspec_runtime.resolve_cspec).
_MTDNA_ONLY_SCOPE = {
    "specification_id": "GN015",
    "version": "1.0",
    "rule_set_id": "135641398",
    "spec_page_url": "https://cspec.genome.network/cspec/ui/svi/doc/GN015?version=1.0",
    "scope_statement": "Rules for Mitochondrial Genes",
}

# The genes encoded by the human mitochondrial reference genome (rCRS,
# NC_012920.1) and named by HGNC: 13 protein-coding, 22 tRNA and 2 rRNA
# standard symbols (https://blog.genenames.org/hgnc/2021/06/25/
# Naming-genes-in-the-mitochondrial-genome). Verified live against HGNC on
# 2026-11-20: 56 Approved MT-prefixed symbols carry location
# "mitochondria", exactly 37 of which have a gene locus_type -- the other
# 19 are regulatory regions (CSB/HSP/LSP/OHR/OLR/TAS/...) or lncRNA, not
# reference-genome genes, and are deliberately excluded. Membership is an
# EXACT match on the uppercased query symbol; matching is local so no
# registry request is ever made at search time.
_MTDNA_REFERENCE_GENOME_GENES = frozenset(
    {
        # 13 protein-coding
        "MT-ATP6",
        "MT-ATP8",
        "MT-CO1",
        "MT-CO2",
        "MT-CO3",
        "MT-CYB",
        "MT-ND1",
        "MT-ND2",
        "MT-ND3",
        "MT-ND4",
        "MT-ND4L",
        "MT-ND5",
        "MT-ND6",
        # 2 rRNA
        "MT-RNR1",
        "MT-RNR2",
        # 22 tRNA
        "MT-TA",
        "MT-TC",
        "MT-TD",
        "MT-TE",
        "MT-TF",
        "MT-TG",
        "MT-TH",
        "MT-TI",
        "MT-TK",
        "MT-TL1",
        "MT-TL2",
        "MT-TM",
        "MT-TN",
        "MT-TP",
        "MT-TQ",
        "MT-TR",
        "MT-TS1",
        "MT-TS2",
        "MT-TT",
        "MT-TV",
        "MT-TW",
        "MT-TY",
    }
)

# Confirmed live against the Evidence Repository's `classifications` endpoint:
#   * `gene`, `caid`, `hgvs` and `variationId` are real server-side filters
#   * `variant` is not a parameter at all -- it is accepted and ignored, so the
#     request degrades to an unfiltered listing of the whole repository. A
#     deliberately bogus `variant=ZZZNOTAVARIANT` returned the same first rows
#     as sending no filter whatsoever.
#   * the response carries no total, and an unspecified `matchLimit` pages at 25
# Those two facts together understated PAH by 32x -- `total: 25` reported for a
# gene with 817 curated classifications -- and reported curated variants as
# absent, because the old client-side narrowing ran over an arbitrary 25-row
# page: CAID CA16020993 (PAH c.1315+1G>T) is row 401 of PAH's 817, so it was
# answered "No variant classifications found ... Not all genes have active
# VCEPs" when in fact the Phenylketonuria VCEP had classified it.
#
# The largest single gene is RUNX1 at 1,648 rows and the entire repository is
# 13,084 rows, so this cap covers any gene-scoped query outright.
_EREPO_MATCH_LIMIT = 5000

# `data` stays capped so a listing cannot return tens of MB; `total` reports the
# real count beside it and the gap is now disclosed rather than left to be
# inferred from counting rows.
_MAX_PUBLISHED = 100


def _published(
    rows: List[Dict[str, Any]],
    narrow_hint: str,
    total_is_capped: bool = False,
    limit: int = _MAX_PUBLISHED,
    offset: int = 0,
) -> Dict[str, Any]:
    """Publish one `limit`/`offset` page of `rows` and state it beside the total.

    Every listing in this module pages `data` for payload size while reporting
    the full `total` next to it. Undisclosed, that reads as a total which
    disagrees with the rows printed beside it: ClinGen_get_gene_validity
    published `total: 3659` directly above exactly 100 rows, on a tool whose
    own description promises a "comprehensive list".

    `truncated` / `truncation_note` follow the repo-wide disclosure convention
    (see cbioportal_tool._truncation_fields and clinvar_tool.
    _truncation_disclosure) so a caller reading truncation generically does not
    need a spelling unique to this module. `total_is_capped` marks the case
    where the upstream request itself filled `_EREPO_MATCH_LIMIT`, which makes
    `total` a lower bound rather than a count. `has_more` / `next_offset` say
    how to fetch the rest.
    """
    published = rows[offset : offset + limit]
    next_offset = offset + len(published)
    has_more = next_offset < len(rows)
    result: Dict[str, Any] = {
        "data": published,
        "total": len(rows),
        "returned": len(published),
        "offset": offset,
        "limit": limit,
        "has_more": has_more,
        "next_offset": next_offset if has_more else None,
    }
    span = (
        f"rows {offset + 1}-{next_offset}"
        if published
        else f"no rows at offset {offset}"
    )
    more = f" Pass offset={next_offset} for the next page." if has_more else ""
    if total_is_capped:
        result["truncated"] = True
        result["truncation_note"] = (
            f"The query filled the {_EREPO_MATCH_LIMIT}-row request cap, so "
            f"`total` is a lower bound rather than the true count, and `data` "
            f"carries {span} ({len(published)} rows).{more} {narrow_hint}"
        )
    elif len(published) < len(rows):
        result["truncated"] = True
        result["truncation_note"] = (
            f"`total` is the full count for this query; `data` carries {span} "
            f"({len(published)} rows).{more} {narrow_hint}"
        )
    else:
        result["truncated"] = False
    return result


def _clean(value: Any) -> Optional[str]:
    """Normalise a filter argument to a non-blank string, or None."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _variant_query_param(variant: Any) -> tuple:
    """Map a variant identifier onto the erepo parameter that filters on it.

    Returns an (endpoint parameter name, value) pair. `hgvs` is the fallback
    because it matches protein-change strings as well as full HGVS -- confirmed
    live that `hgvs=p.Arg408Trp` resolves to a single classification.
    """
    value = str(variant).strip()
    caid = value.upper().removeprefix("CAR:")
    if re.fullmatch(r"CA\d+", caid):
        return "caid", caid
    if value.isdigit():
        return "variationId", value
    return "hgvs", value


def _not_a_gene_symbol(gene: str) -> Optional[Dict[str, Any]]:
    """Refuse an identifier this file cannot be keyed by, instead of '[]'.

    ClinGen's gene-validity and gene-dosage downloads are CSVs keyed by HGNC
    symbol. There is no coordinate, Ensembl or HGVS index in them, so any
    other kind of identifier filters to nothing -- and `{"status": "success",
    "data": [], "total": 0}` is exactly what a curated gene with no
    classifications would return. Measured 2026-11-12:

        gene="BRCA1"                    -> 2 Definitive curations
        gene="chr17:43044295-43125483"  -> success, [], 0

    Same locus. An agent reading the second concludes the region is
    uncurated. The capability gap is small; the silence is the defect.
    """
    value = gene.strip()
    kind = None
    # `chr`-prefixed only. A bare "X", "M" or "T" is a chromosome name AND a
    # real gene symbol -- T was HGNC's symbol for brachyury before TBXT -- and
    # refusing a real symbol would be the same defect pointed the other way.
    # A bare number is caught below as a number, which no symbol is.
    if re.fullmatch(r"chr[0-9]{1,2}|chr[XYM]|chrMT", value, re.IGNORECASE):
        kind = "a chromosome name"
    elif re.match(r"^(chr)?[0-9XYMT]{1,2}\s*[:\-]\s*[\d,]+", value, re.IGNORECASE):
        kind = "a genomic coordinate or range"
    elif re.fullmatch(r"ENS[A-Z]*[GTP]\d{6,}(\.\d+)?", value, re.IGNORECASE):
        kind = "an Ensembl identifier"
    elif re.match(r"^(NM|NR|NP|NC|NG|XM|XR|XP)_\d+", value, re.IGNORECASE):
        kind = "a RefSeq accession"
    elif re.search(r":[cgnpmr]\.", value, re.IGNORECASE):
        kind = "an HGVS expression"
    elif re.fullmatch(r"(MONDO|OMIM|DOID|HP|MEDGEN)[:_]?\d+", value, re.IGNORECASE):
        kind = "a disease or phenotype identifier"
    elif re.fullmatch(r"\d+", value):
        kind = "a bare number"
    if kind is None:
        return None
    return {
        "status": "error",
        "error": (
            f"`gene` takes an HGNC gene symbol such as BRCA1; {value!r} is "
            f"{kind}. ClinGen's curation files are keyed by symbol and carry "
            "no coordinate, transcript or ontology index, so this cannot be "
            "resolved here -- and an empty result would have been "
            "indistinguishable from a gene that has no curations. Resolve it "
            "to one or more symbols first (Ensembl_get_region_features for a "
            "region, Ensembl_lookup_id or translate-id for an accession) and "
            "call again per symbol."
        ),
        "error_details": {
            "type": "UnsupportedIdentifier",
            "submitted": value,
            "submitted_looks_like": kind,
            "parameter_accepts": "HGNC gene symbol",
            "retriable": False,
            "next_steps": [
                "Ensembl_get_region_features with feature_types='gene' turns a "
                "region into gene symbols",
                "Call this tool once per symbol",
            ],
        },
    }


def _same_gene(label: Any, gene: str) -> bool:
    """Exact HGNC symbol match; the `gene` filter matches on substring
    server-side, so `gene=ATM` also returns GATM classifications."""
    return str(label or "").strip().upper() == gene.upper()


def _is_no_records(response: Any) -> bool:
    """True for the summary endpoint's 404 meaning "no record matched"."""
    try:
        status = response.json().get("status") or {}
    except ValueError:
        return False
    return "no records" in str(status.get("msg", "")).lower()


@register_tool("ClinGenTool")
class ClinGenTool(BaseTool):
    """
    ClinGen Database REST API tool.

    Provides access to ClinGen curated data including gene-disease validity,
    dosage sensitivity, and clinical actionability.
    """

    def __init__(self, tool_config):
        super().__init__(tool_config)
        self.parameter = tool_config.get("parameter", {})
        self.required = self.parameter.get("required", [])
        fields = tool_config.get("fields", {})
        self.operation = fields.get("operation", "")
        self.timeout = fields.get("timeout", 60)

    def run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Route to operation handler based on config."""
        operation = self.operation or arguments.get("operation")

        if not operation:
            return {"status": "error", "error": "Missing: operation"}

        operation_map = {
            "get_gene_validity": self._get_gene_validity,
            "search_gene_validity": self._search_gene_validity,
            "get_dosage_sensitivity": self._get_dosage_sensitivity,
            "search_dosage_sensitivity": self._search_dosage_sensitivity,
            "get_actionability_adult": self._get_actionability_adult,
            "get_actionability_pediatric": self._get_actionability_pediatric,
            "search_actionability": self._search_actionability,
            "get_variant_classifications": self._get_variant_classifications,
            "search_cspec": self._search_cspec,
            "resolve_cspec": self._resolve_cspec,
        }

        handler = operation_map.get(operation)
        if not handler:
            return {"status": "error", "error": f"Unknown operation: {operation}"}

        # Every ClinGen operation that takes `gene` means an HGNC symbol, and
        # every one of them answers anything else with an empty success. One
        # gate here, before any download, rather than six that can drift.
        gene = arguments.get("gene")
        if gene:
            refusal = _not_a_gene_symbol(str(gene))
            if refusal is not None:
                return refusal

        return handler(arguments)

    def _get_gene_validity(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Get all gene-disease validity curations from ClinGen."""
        try:
            url = f"{CLINGEN_BASE_URL}/kb/gene-validity/download"

            response = requests.get(url, timeout=self.timeout)
            response.raise_for_status()

            # Parse CSV response
            curations = self._parse_csv(response.text)

            # Optional filtering by gene
            gene = arguments.get("gene")
            if gene:
                gene_upper = gene.upper()
                # Handle both "GENE SYMBOL" (from CSV) and "Gene Symbol" key formats
                curations = [
                    c
                    for c in curations
                    if c.get("GENE SYMBOL", c.get("Gene Symbol", "")).upper()
                    == gene_upper
                ]

            try:
                limit = max(1, min(int(arguments.get("limit") or 100), 500))
                offset = max(0, int(arguments.get("offset", 0)))
            except (TypeError, ValueError):
                return {
                    "status": "error",
                    "error": "Parameters 'limit' and 'offset' must be integers.",
                }
            page = _published(
                curations,
                "Pass `gene` to narrow to one gene's curations, or use "
                "ClinGen_search_gene_validity, which returns every match.",
                limit=limit,
                offset=offset,
            )
            return {
                "status": "success",
                **page,
                "metadata": {
                    key: page[key]
                    for key in (
                        "total",
                        "returned",
                        "offset",
                        "limit",
                        "has_more",
                        "truncated",
                        "next_offset",
                    )
                },
                "source": "ClinGen Gene-Disease Validity",
            }
        except requests.exceptions.Timeout:
            return {"status": "error", "error": f"Timeout after {self.timeout}s"}
        except requests.exceptions.HTTPError as e:
            return {
                "status": "error",
                "error": f"HTTP {e.response.status_code}{upstream_reason_suffix(e.response)}",
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def _search_gene_validity(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Search gene-disease validity curations by gene symbol."""
        gene = arguments.get("gene")
        if not gene:
            return {"status": "error", "error": "Missing required parameter: gene"}

        try:
            url = f"{CLINGEN_BASE_URL}/kb/gene-validity/download"

            response = requests.get(url, timeout=self.timeout)
            response.raise_for_status()

            # Parse CSV response
            curations = self._parse_csv(response.text)

            # Filter by gene symbol (case-insensitive, EXACT match -- this
            # column holds a single precise HGNC symbol, not free text, and
            # substring matching silently pulled in unrelated genes whose
            # symbol happens to contain the query, e.g. "OTC" -> "NOTCH1"/
            # "NOTCH2" (confirmed live). Mirrors _get_gene_validity's already-
            # correct exact-match filter above.
            gene_upper = gene.upper()
            matches = [
                c
                for c in curations
                if c.get("GENE SYMBOL", c.get("Gene Symbol", "")).upper() == gene_upper
            ]

            result = {
                "status": "success",
                "data": matches,
                "total": len(matches),
                "gene_searched": gene,
                "curated_genes_in_file": len(
                    {
                        (c.get("GENE SYMBOL") or c.get("Gene Symbol") or "").upper()
                        for c in curations
                    }
                    - {""}
                ),
                "source": "ClinGen Gene-Disease Validity",
            }
            # An empty result has two meanings and they are not the same
            # answer: ClinGen has never curated this symbol, or the symbol is
            # not a symbol. The second is refused above; the first is said
            # here rather than left as a bare zero.
            if not matches:
                result["note"] = (
                    f"{gene} does not appear in ClinGen's gene-validity file, "
                    f"which covers {result['curated_genes_in_file']} genes. "
                    "That is a statement about ClinGen's curation coverage, "
                    "not about the gene: most human genes have no gene-disease "
                    "validity curation. Check the symbol is the current HGNC "
                    "one (an older alias will not match) before concluding "
                    "anything from this."
                )
            return result
        except requests.exceptions.Timeout:
            return {"status": "error", "error": f"Timeout after {self.timeout}s"}
        except requests.exceptions.HTTPError as e:
            return {
                "status": "error",
                "error": f"HTTP {e.response.status_code}{upstream_reason_suffix(e.response)}",
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    @staticmethod
    def _parse_dosage_csv(
        csv_text: str,
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """Parse and validate ClinGen dosage sensitivity CSV text.

        Returns (rows, error_message). Unlike `_parse_csv`, this refuses
        missing or malformed dosage headers (e.g. HTML error pages or schema
        drift) instead of silently returning an empty list.
        """
        if not isinstance(csv_text, str) or not csv_text.strip():
            return [], "ClinGen dosage CSV response was empty."

        lines = csv_text.strip().splitlines()
        header_idx: Optional[int] = None
        for i, line in enumerate(lines):
            upper = line.upper()
            if "GENE SYMBOL" in upper or "GENE/REGION" in upper:
                header_idx = i
                break

        if header_idx is None:
            return (
                [],
                "ClinGen dosage CSV missing expected header row "
                "(GENE SYMBOL or GENE/REGION).",
            )

        try:
            header_cols = next(csv.reader([lines[header_idx]]), [])
        except Exception as exc:
            return [], f"ClinGen dosage CSV header could not be parsed: {exc}"

        normalized_cols = {col.strip().upper() for col in header_cols if col}
        has_gene_col = bool(normalized_cols & {"GENE SYMBOL", "GENE/REGION"})
        required_score_cols = {"HAPLOINSUFFICIENCY", "TRIPLOSENSITIVITY"}
        missing_score_cols = sorted(required_score_cols - normalized_cols)
        if not has_gene_col or missing_score_cols:
            missing_parts = []
            if not has_gene_col:
                missing_parts.append("GENE SYMBOL/GENE/REGION")
            missing_parts.extend(missing_score_cols)
            return (
                [],
                "ClinGen dosage CSV missing required header column(s): "
                + ", ".join(missing_parts),
            )

        data_start = header_idx + 1
        if data_start < len(lines) and "+++++" in lines[data_start]:
            data_start += 1

        header_line = lines[header_idx]
        data_lines = [line for line in lines[data_start:] if "+++++" not in line]
        csv_content = header_line + "\n" + "\n".join(data_lines)

        rows: List[Dict[str, Any]] = []
        try:
            reader = csv.DictReader(io.StringIO(csv_content))
            for row in reader:
                cleaned = {}
                for k, v in row.items():
                    if v and k:
                        k_clean = k.strip()
                        v_clean = v.strip()
                        if v_clean:
                            cleaned[k_clean] = v_clean
                if cleaned and len(cleaned) > 2:
                    rows.append(cleaned)
        except Exception as exc:
            return [], f"ClinGen dosage CSV rows could not be parsed: {exc}"

        if not rows:
            return [], "ClinGen dosage CSV has no usable rows."
        return rows, None

    def _verify_hgnc_gene_identity(self, gene: str) -> Tuple[str, Dict[str, Any], str]:
        """Verify an uncurated dosage symbol against HGNC REST API.

        Returns (curation_status, hgnc_verification, note) where
        `curation_status` is one of `no_entry`, `gene_not_found`, or `unknown`.
        Never infers loss-of-function (LoF) mechanism from absence of a dosage
        curation.
        """
        gene_clean = str(gene).strip()
        gene_upper = gene_clean.upper()
        headers = {"Accept": "application/json"}
        hgnc_timeout = min(self.timeout, 15)
        no_lof_clause = (
            "Absence of a ClinGen dosage sensitivity curation does not rule "
            "out a loss-of-function (LoF) or haploinsufficiency disease "
            "mechanism; never infer LoF status from this result."
        )

        def _fetch_hgnc(field: str) -> List[Dict[str, Any]]:
            url = f"{HGNC_REST_BASE_URL}/fetch/{field}/{quote(gene_upper, safe='')}"
            resp = requests.get(url, headers=headers, timeout=hgnc_timeout)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict) or not isinstance(
                payload.get("response"), dict
            ):
                raise ValueError("HGNC response lacked a valid response object")
            docs = payload["response"].get("docs")
            if not isinstance(docs, list):
                raise ValueError("HGNC response lacked a docs list")
            return [d for d in docs if isinstance(d, dict)]

        try:
            symbol_docs = _fetch_hgnc("symbol")
            exact_docs = [
                d
                for d in symbol_docs
                if str(d.get("symbol") or "").strip().upper() == gene_upper
            ]
            if exact_docs:
                doc = exact_docs[0]
                hgnc_status = str(doc.get("status") or "Approved").strip()
                hgnc_id = doc.get("hgnc_id")
                approved_symbol = doc.get("symbol") or gene_upper
                if hgnc_status.lower() == "approved":
                    verification = {
                        "status": "approved",
                        "approved_symbol": approved_symbol,
                        "hgnc_id": hgnc_id,
                        "hgnc_status": hgnc_status,
                    }
                    id_suffix = f" ({hgnc_id})" if hgnc_id else ""
                    note = (
                        f"{approved_symbol}{id_suffix} is an HGNC-approved gene "
                        "symbol, but it has no ClinGen dosage sensitivity "
                        f"curation entry. {no_lof_clause}"
                    )
                    return "no_entry", verification, note

                verification = {
                    "status": "retired",
                    "submitted_symbol": gene_clean,
                    "hgnc_id": hgnc_id,
                    "hgnc_status": hgnc_status,
                }
                note = (
                    f"{gene_clean} has HGNC status '{hgnc_status}' (retired/"
                    "withdrawn, not a currently approved HGNC symbol) and was "
                    f"not found in ClinGen dosage sensitivity curations. {no_lof_clause}"
                )
                return "gene_not_found", verification, note

            for field, rel_status, rel_label in (
                ("prev_symbol", "previous_symbol", "retired/previous HGNC symbol"),
                ("alias_symbol", "alias_symbol", "HGNC alias symbol"),
            ):
                docs = _fetch_hgnc(field)
                if docs:
                    approved_docs = [
                        d
                        for d in docs
                        if str(d.get("status") or "Approved").strip().lower()
                        == "approved"
                    ] or docs
                    approved_symbols = sorted(
                        {
                            str(d.get("symbol")).strip()
                            for d in approved_docs
                            if d.get("symbol")
                        }
                    )
                    hgnc_ids = sorted(
                        {
                            str(d.get("hgnc_id")).strip()
                            for d in approved_docs
                            if d.get("hgnc_id")
                        }
                    )
                    verification = {
                        "status": rel_status,
                        "submitted_symbol": gene_clean,
                        "approved_symbols": approved_symbols,
                        "hgnc_ids": hgnc_ids,
                    }
                    suggestion = (
                        f" Re-query using the current HGNC-approved symbol(s): "
                        f"{', '.join(approved_symbols)}."
                        if approved_symbols
                        else ""
                    )
                    note = (
                        f"{gene_clean} is a {rel_label}, not a current "
                        "HGNC-approved symbol, so ClinGen's symbol-keyed dosage "
                        f"file did not match it.{suggestion} {no_lof_clause}"
                    )
                    return "gene_not_found", verification, note

            verification = {
                "status": "not_found",
                "submitted_symbol": gene_clean,
            }
            note = (
                f"{gene_clean} was not found as an approved, previous, or alias "
                "symbol in HGNC and has no ClinGen dosage sensitivity curation. "
                f"{no_lof_clause}"
            )
            return "gene_not_found", verification, note
        except Exception as exc:
            verification = {
                "status": "service_error",
                "submitted_symbol": gene_clean,
                "error": f"{type(exc).__name__}: {exc}",
            }
            note = (
                f"{gene_clean} was not found in ClinGen's dosage sensitivity "
                f"file, and HGNC identity verification failed ({type(exc).__name__}: "
                f"{exc}); curation status is therefore unknown. {no_lof_clause}"
            )
            return "unknown", verification, note

    def _get_dosage_sensitivity(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Get all dosage sensitivity curations from ClinGen."""
        include_regions = arguments.get("include_regions", False)

        try:
            if include_regions:
                url = f"{CLINGEN_BASE_URL}/kb/gene-dosage/downloadall"
            else:
                url = f"{CLINGEN_BASE_URL}/kb/gene-dosage/download"

            response = requests.get(url, timeout=self.timeout)
            response.raise_for_status()

            # Parse CSV response
            curations = self._parse_csv(response.text)

            # Optional filtering by gene -- EXACT match (case-insensitive):
            # this column holds a single precise HGNC symbol, not free text,
            # and substring matching silently pulled in unrelated genes
            # whose symbol happens to contain the query, e.g. "OTC" ->
            # "NOTCH1"/"NOTCH2" (confirmed live).
            gene = arguments.get("gene")
            if gene:
                gene_upper = gene.upper()
                # Handle both "GENE SYMBOL" and "Gene Symbol" key formats
                curations = [
                    c
                    for c in curations
                    if c.get("GENE SYMBOL", c.get("Gene Symbol", "")).upper()
                    == gene_upper
                ]

            try:
                limit = max(1, min(int(arguments.get("limit") or 100), 500))
                offset = max(0, int(arguments.get("offset", 0)))
            except (TypeError, ValueError):
                return {
                    "status": "error",
                    "error": "Parameters 'limit' and 'offset' must be integers.",
                }
            return {
                "status": "success",
                **_published(
                    curations,
                    "Pass `gene` to narrow to one gene's dosage curations.",
                    limit=limit,
                    offset=offset,
                ),
                "include_regions": include_regions,
                "source": "ClinGen Dosage Sensitivity",
            }
        except requests.exceptions.Timeout:
            return {
                "status": "error",
                "error": f"Timeout after {self.timeout}s",
                "curation_status": "unknown",
            }
        except requests.exceptions.HTTPError as e:
            return {
                "status": "error",
                "error": f"HTTP {e.response.status_code}{upstream_reason_suffix(e.response)}",
                "curation_status": "unknown",
            }
        except Exception as e:
            return {
                "status": "error",
                "error": str(e),
                "curation_status": "unknown",
            }

    def _search_dosage_sensitivity(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Search dosage sensitivity curations by gene symbol."""
        gene = arguments.get("gene")
        if not gene:
            return {"status": "error", "error": "Missing required parameter: gene"}

        try:
            # Use the simpler download endpoint (genes only) for searching
            url = f"{CLINGEN_BASE_URL}/kb/gene-dosage/download"

            response = requests.get(url, timeout=self.timeout)
            response.raise_for_status()

            # Parse and validate CSV response headers
            curations, parse_error = self._parse_dosage_csv(response.text)
            if parse_error:
                return {
                    "status": "error",
                    "error": parse_error,
                    "curation_status": "unknown",
                }

            # Filter by gene symbol (case-insensitive, EXACT match -- this
            # column holds a single precise HGNC symbol, not free text, and
            # substring matching silently pulled in unrelated genes whose
            # symbol happens to contain the query, e.g. "OTC" -> "NOTCH1"/
            # "NOTCH2" (confirmed live).
            # Handle different column name formats from different endpoints
            gene_upper = gene.upper()
            matches = [
                c
                for c in curations
                if c.get(
                    "GENE SYMBOL", c.get("GENE/REGION", c.get("Gene Symbol", ""))
                ).upper()
                == gene_upper
            ]

            result: Dict[str, Any] = {
                "status": "success",
                "data": matches,
                "total": len(matches),
                "gene_searched": gene,
                "source": "ClinGen Dosage Sensitivity",
            }
            if matches:
                result["curation_status"] = "has_entry"
            else:
                curation_status, hgnc_verification, note = (
                    self._verify_hgnc_gene_identity(gene)
                )
                result["curation_status"] = curation_status
                result["hgnc_verification"] = hgnc_verification
                result["note"] = note
            return result
        except requests.exceptions.Timeout:
            return {
                "status": "error",
                "error": f"Timeout after {self.timeout}s",
                "curation_status": "unknown",
            }
        except requests.exceptions.HTTPError as e:
            return {
                "status": "error",
                "error": f"HTTP {e.response.status_code}{upstream_reason_suffix(e.response)}",
                "curation_status": "unknown",
            }
        except Exception as e:
            return {
                "status": "error",
                "error": str(e),
                "curation_status": "unknown",
            }

    def _get_actionability_adult(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Get clinical actionability curations for adult context."""
        return self._get_actionability(arguments, "Adult")

    def _get_actionability_pediatric(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Get clinical actionability curations for pediatric context."""
        return self._get_actionability(arguments, "Pediatric")

    @staticmethod
    def _actionability_rows_to_dicts(data: Any) -> list:
        """The ?flavor=flat actionability API returns a columnar table --
        {"columns": [...], "rows": [[...], ...]} -- not a list of record
        dicts (confirmed live). Neither older code path recognized this
        shape (isinstance(data, list) is False and there's no "data" key),
        so the gene filter silently matched nothing and the raw un-parsed
        table was returned as-is. Zip columns with each row into dicts.
        """
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("columns"), list):
            columns = data["columns"]
            return [
                dict(zip(columns, row))
                for row in data.get("rows", [])
                if isinstance(row, list)
            ]
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            return data["data"]
        return []

    def _get_actionability(
        self, arguments: Dict[str, Any], context: str
    ) -> Dict[str, Any]:
        """Get clinical actionability curations for a specific context."""
        try:
            base_url = (
                ACTIONABILITY_ADULT_URL
                if context == "Adult"
                else ACTIONABILITY_PEDIATRIC_URL
            )

            # Use flat format for easier parsing
            url = f"{base_url}/summ?flavor=flat"

            headers = {"Accept": "application/json"}
            response = requests.get(url, headers=headers, timeout=self.timeout)
            response.raise_for_status()

            curations = self._actionability_rows_to_dicts(response.json())

            # Optional filtering by gene. geneOrVariant is a comma-joined
            # multi-gene field for panel curations (e.g. "BRCA1,BRCA2"), so
            # substring match rather than exact-match the whole field.
            gene = arguments.get("gene")
            if gene:
                gene_upper = gene.upper()
                curations = [
                    c
                    for c in curations
                    if gene_upper in str(c.get("geneOrVariant", "")).upper()
                    or gene_upper in str(c.get("gene", "")).upper()
                    or gene_upper in str(c.get("Gene", "")).upper()
                    or gene_upper in str(c.get("hgncId", "")).upper()
                ]

            try:
                limit = max(1, min(int(arguments.get("limit") or 100), 500))
                offset = max(0, int(arguments.get("offset", 0)))
            except (TypeError, ValueError):
                return {
                    "status": "error",
                    "error": "Parameters 'limit' and 'offset' must be integers.",
                }
            return {
                "status": "success",
                **_published(
                    curations,
                    "Pass `gene` to narrow to one gene's actionability curations.",
                    limit=limit,
                    offset=offset,
                ),
                "context": context,
                "source": f"ClinGen Clinical Actionability ({context})",
            }
        except requests.exceptions.Timeout:
            return {"status": "error", "error": f"Timeout after {self.timeout}s"}
        except requests.exceptions.HTTPError as e:
            return {
                "status": "error",
                "error": f"HTTP {e.response.status_code}{upstream_reason_suffix(e.response)}",
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def _fetch_actionability_context(
        self, base_url: str, gene: str
    ) -> List[Dict[str, Any]]:
        """Fetch and gene-filter one actionability context (Adult/Pediatric).
        Raises on failure -- the caller decides how to handle a failed context."""
        url = f"{base_url}/summ?flavor=flat"
        headers = {"Accept": "application/json"}
        response = requests.get(url, headers=headers, timeout=self.timeout)
        response.raise_for_status()

        curations = self._actionability_rows_to_dicts(response.json())

        # Filter by gene. geneOrVariant is a comma-joined multi-gene field
        # for panel curations, so substring match rather than exact-match
        # the whole field.
        gene_upper = gene.upper()
        return [
            c
            for c in curations
            if gene_upper in str(c.get("geneOrVariant", "")).upper()
            or gene_upper in str(c.get("gene", "")).upper()
            or gene_upper in str(c.get("Gene", "")).upper()
            or gene_upper in str(c.get("hgncId", "")).upper()
        ]

    def _search_actionability(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Search clinical actionability across both adult and pediatric contexts."""
        gene = arguments.get("gene")
        if not gene:
            return {"status": "error", "error": "Missing required parameter: gene"}

        try:
            # Fix-R53A-1: the Adult and Pediatric actionability endpoints are
            # each independently slow (confirmed live: the Adult endpoint
            # alone took ~124s for a 138KB response -- expensive server-side
            # computation, not a network issue) but are fetched one after
            # the other despite being fully independent requests, so a
            # caller paid the sum of both (up to ~4 minutes, and close to
            # this tool's own 120s per-request timeout budget even for a
            # single context). Fetching them concurrently bounds the wait
            # to the slower of the two instead of the sum of both.
            contexts = [
                ("Adult", ACTIONABILITY_ADULT_URL),
                ("Pediatric", ACTIONABILITY_PEDIATRIC_URL),
            ]
            results = {"Adult": [], "Pediatric": []}
            # Fix-R43-1: a failed context must not read as a genuine zero, so
            # record which ones failed rather than swallowing the exception.
            failures: Dict[str, str] = {}
            with ThreadPoolExecutor(max_workers=len(contexts)) as executor:
                futures = {
                    executor.submit(
                        self._fetch_actionability_context, base_url, gene
                    ): context
                    for context, base_url in contexts
                }
                for future in futures:
                    context = futures[future]
                    try:
                        results[context] = future.result()
                    except Exception as exc:
                        failures[context] = f"{type(exc).__name__}: {exc}"

            response: Dict[str, Any] = {
                "gene_searched": gene,
                "source": "ClinGen Clinical Actionability",
            }
            if failures:
                response["failed_contexts"] = failures
            if len(failures) == len(contexts):
                # Both counts would be a fabricated zero. proteins_api_tool
                # likewise reports error when nothing at all was retrieved.
                response["status"] = "error"
                response["error"] = (
                    f"All ClinGen actionability contexts failed to fetch for "
                    f"{gene}; see failed_contexts. No count can be reported."
                )
                return response

            response.update(
                status="success",
                data=results,
                adult_count=len(results["Adult"]),
                pediatric_count=len(results["Pediatric"]),
            )
            if failures:
                response["note"] = (
                    f"Partial result: {', '.join(sorted(failures))} could not be "
                    "fetched, so its count of 0 means 'not retrieved', not "
                    "'no curation exists'. Retry for a complete answer."
                )
            return response
        except Exception as e:
            return {"status": "error", "error": str(e)}

    @staticmethod
    def _flatten_classification(item: Dict[str, Any]) -> Dict[str, Any]:
        """Map one `classifications` JSON record to the tool's
        declared 7-field return_schema (Variation, ClinVar Variation Id,
        HGNC Gene Symbol, Disease, Mondo Id, Assertion, Expert Panel)."""
        hgvs = item.get("hgvs") or []
        gene = item.get("gene") or {}
        condition = item.get("condition") or {}
        guidelines = item.get("guidelines") or []
        first_guideline = guidelines[0] if guidelines else {}
        agents = first_guideline.get("agents") or []
        first_agent = agents[0] if agents else {}
        return {
            # The last hgvs entry is the gene-and-protein-notation form,
            # e.g. "NM_000277.2(PAH):c.1A>G (p.Met1Val)" -- matches the old
            # TSV "Variation" column's format.
            "Variation": hgvs[-1] if hgvs else None,
            "ClinVar Variation Id": item.get("variationId"),
            "HGNC Gene Symbol": gene.get("label"),
            "Disease": condition.get("label"),
            "Mondo Id": condition.get("@id"),
            "Assertion": (first_guideline.get("outcome") or {}).get("label"),
            "Expert Panel": first_agent.get("affiliation"),
            # WHICH specification was applied. A pathogenicity call under the
            # ENIGMA BRCA1 panel's version 1.0.0 of the ACMG/AMP guidelines is
            # a different claim from one under the generic rules, and the
            # record names the specification, its version and its CSPEC id.
            "Guidelines": [
                {
                    "label": guideline.get("label"),
                    "version": guideline.get("version"),
                    "outcome": (guideline.get("outcome") or {}).get("label"),
                    "cspec_id": guideline.get("cspecId"),
                    "id": guideline.get("@id"),
                    "agents": [
                        {
                            "label": agent.get("label"),
                            "affiliation": agent.get("affiliation"),
                            "id": agent.get("@id"),
                        }
                        for agent in (guideline.get("agents") or [])
                        if isinstance(agent, dict)
                    ],
                }
                for guideline in guidelines
                if isinstance(guideline, dict)
            ],
            # The curator's warnings on this interpretation, dropped whole.
            # One of BRCA1's reads "Gene obtained from curated document aligns
            # with the Allele Registry but not with ClinVar data" -- a stated
            # disagreement with ClinVar about a pathogenicity classification,
            # and the caller saw the classification without it.
            "Warnings": [
                {
                    "id": (warning.get("warningId") or {}).get("value"),
                    "message": (
                        (
                            (
                                (warning.get("warningId") or {}).get("properties") or {}
                            ).get("msg")
                            or {}
                        ).get("value")
                    ),
                }
                for warning in (item.get("warnings") or [])
                if isinstance(warning, dict)
            ],
            "Published Date": item.get("publishedDate"),
            "UUID": item.get("uuid"),
            "CAID": item.get("caid"),
            "HGVS": hgvs,
            "Evidence Links": item.get("evidenceLinks") or [],
        }

    @staticmethod
    def _flatten_summary_row(row: Dict[str, Any]) -> Dict[str, Any]:
        """Map one `summary/classifications` row to the same 7 fields, plus the
        criteria, evidence summary, dates and identifiers that flat record
        carries and the compact projection omitted."""
        hgvs = row.get("hgvs") or []
        return {
            "Variation": hgvs[-1] if hgvs else row.get("preferredVarTitle"),
            "ClinVar Variation Id": row.get("cvId"),
            "HGNC Gene Symbol": row.get("gene"),
            "Disease": row.get("condition"),
            "Mondo Id": row.get("mondoId"),
            "Assertion": row.get("classification"),
            "Expert Panel": row.get("ep"),
            "CAID": row.get("caId"),
            "Mode of Inheritance": row.get("moi"),
            "Met Criteria": row.get("metCodes") or [],
            "Unmet Criteria": row.get("unMetCodes") or [],
            "Summary": row.get("summaryDesc"),
            "Approved Date": row.get("approvedDate"),
            "Published Date": row.get("publishedDate"),
            "Document Version": row.get("docVersion"),
            "UUID": row.get("uuid"),
            "HGVS": hgvs,
        }

    def _summary_rows(self, key: str, value: str) -> List[Dict[str, Any]]:
        """Summary rows whose CAid (`caid`) or ClinVar VariationID
        (`variationId`) equals `value` exactly."""
        column = _SUMMARY_COLUMN[key]
        response = requests.get(
            f"{EREPO_BASE_URL}/summary/classifications",
            params={
                "columns": column,
                "values": value,
                "matchTypes": "exact",
                "pgSize": _EREPO_MATCH_LIMIT,
                "pg": 1,
            },
            timeout=self.timeout,
        )
        if response.status_code == 404 and _is_no_records(response):
            return []
        response.raise_for_status()
        rows = response.json().get("data") or []
        return [r for r in rows if str(r.get(column) or "") == value]

    def _clinvar_ids_for_caid(self, caid: str) -> List[str]:
        """ClinVar VariationIDs the ClinGen Allele Registry links to `caid`."""
        response = requests.get(f"{ALLELE_REGISTRY_URL}/{caid}", timeout=self.timeout)
        if response.status_code == 404:
            return []
        response.raise_for_status()
        records = (response.json().get("externalRecords") or {}).get(
            "ClinVarVariations"
        ) or []
        return sorted({str(r["variationId"]) for r in records if r.get("variationId")})

    def _lookup_by_identifier(self, key: str, value: str) -> Dict[str, Any]:
        """Exact CAid / ClinVar VariationID lookup.

        Returns the matching summary rows plus, for a CAid with no direct
        match, the ClinVar VariationIDs tried and any Allele Registry error.
        """
        rows = self._summary_rows(key, value)
        lookup: Dict[str, Any] = {"rows": rows, "clinvar_ids": [], "error": None}
        if rows or key != "caid":
            return lookup
        try:
            lookup["clinvar_ids"] = self._clinvar_ids_for_caid(value)
        except requests.exceptions.RequestException as e:
            lookup["error"] = str(e)
            return lookup
        by_uuid: Dict[Any, Dict[str, Any]] = {}
        for clinvar_id in lookup["clinvar_ids"]:
            for row in self._summary_rows("variationId", clinvar_id):
                by_uuid[row.get("uuid") or id(row)] = row
        lookup["rows"] = list(by_uuid.values())
        return lookup

    @staticmethod
    def _empty_variant_note(
        variant: str, key: str, value: str, gene: Optional[str], lookup: Dict
    ) -> str:
        scope = f" for gene '{gene}'" if gene else ""
        if key == "caid":
            note = (
                f"No ClinGen Evidence Repository classification matches CAid "
                f"'{value}'{scope}."
            )
            if lookup.get("error"):
                note += (
                    " The ClinGen Allele Registry could not be reached "
                    f"({lookup['error']}), so records stored without a CAid "
                    "were not checked; retry, or query by ClinVar VariationID."
                )
            elif lookup.get("clinvar_ids"):
                note += (
                    " Also checked its ClinVar VariationID(s) "
                    f"{', '.join(lookup['clinvar_ids'])} from the ClinGen "
                    "Allele Registry."
                )
        elif key == "variationId":
            note = (
                f"No ClinGen Evidence Repository classification matches ClinVar "
                f"VariationID '{value}'{scope}."
            )
        else:
            note = (
                f"No classification's stored HGVS contains '{variant}'{scope}. "
                "Each record stores one notation, so an equivalent form (another "
                "transcript version, dup vs repeat notation) will not match; try "
                "the CAid or ClinVar VariationID."
            )
        return note + " Use ClinVar_search_variants for ClinVar classifications."

    def _get_variant_classifications(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Get variant pathogenicity classifications from ClinGen Evidence Repository.

        classifications/all fetches the *entire* ~22MB, ~10k-row repository
        with no server-side filter and filters client-side -- confirmed live
        this routinely took 2-5+ minutes (and sometimes hung past a 300s
        client timeout) even for a gene with zero curated variants. The
        classifications endpoint (no /all) supports real server-side filtering.
        Calling it with neither gene nor variant set is just as unbounded as
        classifications/all (confirmed live: also hangs past 30s with no
        params), so require at least one.

        A CAid or ClinVar VariationID is matched exactly on the summary
        endpoint (see `_SUMMARY_COLUMN`). `gene` and HGVS / protein-change
        strings are filtered by the `classifications` endpoint, with the gene
        symbol re-checked exactly. See `_variant_query_param` and
        `_EREPO_MATCH_LIMIT` for why the tool must name the parameter the
        endpoint actually implements and must state its own page size.

        Cost of stating the page size: asking for every row is what makes
        `total` a count rather than a page size, and the endpoint reports no
        total of its own, so there is no cheaper way to get it. Measured live,
        gene queries go from 44 KB / 0.8s to 1.5 MB / ~5s (PAH) and 8.1 MB /
        ~15s at the worst case in the repository (RUNX1, 1,648 rows). That sits
        inside this tool's 120s timeout with roughly 8x headroom.
        """
        # Strip before the guard, not after. A whitespace-only `variant` is
        # truthy, so it satisfied "at least one filter" and then resolved to an
        # empty `hgvs=`, sending exactly the unfiltered request this guard
        # exists to prevent -- measured live at a full 120s timeout, with the
        # cost paid upstream as well as here.
        gene = _clean(arguments.get("gene"))
        variant = _clean(arguments.get("variant"))
        if not gene and not variant:
            return {
                "status": "error",
                "error": (
                    "gene or variant parameter is required. The ClinGen "
                    "Evidence Repository's classifications endpoint has no "
                    "working unfiltered listing (an unfiltered request is "
                    "just as unbounded as the bulk classifications/all "
                    "download) -- query by gene and/or variant instead."
                ),
            }
        try:
            try:
                limit = max(1, min(int(arguments.get("limit", _MAX_PUBLISHED)), 500))
            except (TypeError, ValueError):
                limit = _MAX_PUBLISHED
            try:
                offset = max(0, int(arguments.get("offset", 0)))
            except (TypeError, ValueError):
                offset = 0

            variant_key = variant_value = None
            if variant:
                variant_key, variant_value = _variant_query_param(variant)

            lookup: Dict[str, Any] = {}
            if variant_key in _SUMMARY_COLUMN:
                lookup = self._lookup_by_identifier(variant_key, variant_value)
                rows = lookup["rows"]
                if gene:
                    rows = [r for r in rows if _same_gene(r.get("gene"), gene)]
                data = [self._flatten_summary_row(r) for r in rows]
                capped = False
            else:
                params: Dict[str, Any] = {"matchLimit": _EREPO_MATCH_LIMIT}
                if gene:
                    params["gene"] = gene
                if variant_key:
                    params[variant_key] = variant_value

                response = requests.get(
                    f"{EREPO_BASE_URL}/classifications",
                    params=params,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                payload = response.json()
                items = payload.get("variantInterpretations", [])
                capped = len(items) >= _EREPO_MATCH_LIMIT
                if gene:
                    items = [
                        i
                        for i in items
                        if _same_gene((i.get("gene") or {}).get("label"), gene)
                    ]

                # Flattening every row and publishing 100 wastes ~0.6ms at the
                # repository's worst case (RUNX1, 1,648 rows), against a ~15s
                # round trip. Slicing first would make `total` count the slice
                # instead of the query, so the list stays whole.
                data = [self._flatten_classification(item) for item in items]

            result = {
                "status": "success",
                **_published(
                    data,
                    "Pass `variant` (a ClinGen CAID, a ClinVar VariationID or an "
                    "HGVS/protein-change string) to retrieve a specific row.",
                    # No gene can fill the cap -- the largest is RUNX1 at 1,648
                    # -- but `hgvs` matches on substring, so a short fragment
                    # can sweep the repository. Reachable, and `total` would be
                    # a floor rather than a count if it were reached.
                    total_is_capped=capped,
                    limit=limit,
                    offset=offset,
                ),
                "source": "ClinGen Evidence Repository",
            }
            if data and lookup.get("clinvar_ids"):
                result["note"] = (
                    f"Matched through ClinVar VariationID(s) "
                    f"{', '.join(lookup['clinvar_ids'])}: the Evidence Repository "
                    f"stores this classification without CAid '{variant_value}'."
                )
            elif not data and variant:
                result["note"] = self._empty_variant_note(
                    variant, variant_key, variant_value, gene, lookup
                )
            elif not data:
                result["note"] = (
                    f"No variant classifications found for gene '{gene}'. "
                    "The ClinGen Evidence Repository only contains variants "
                    "curated by Variant Curation Expert Panels (VCEPs), and "
                    "not all genes have an active VCEP. Try "
                    "ClinGen_get_gene_validity for gene-disease validity or "
                    "ClinVar_search_variants for ClinVar classifications."
                )
            elif not result["data"]:
                result["note"] = (
                    f"Requested offset {offset} is beyond the {len(data)} matching "
                    "variant classifications."
                )
            return result
        except requests.exceptions.Timeout:
            return {"status": "error", "error": f"Timeout after {self.timeout}s"}
        except requests.exceptions.HTTPError as e:
            return {
                "status": "error",
                "error": f"HTTP {e.response.status_code}{upstream_reason_suffix(e.response)}",
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    # ------------------------------------------------------------------ #
    # CSpec (Sequence Variant Interpretation) specifications
    # ------------------------------------------------------------------ #
    @staticmethod
    def _released_cspec(record: Dict[str, Any]) -> bool:
        return str(record.get("status") or "").strip().casefold() == "released"

    @staticmethod
    def _cspec_id(iri: Any) -> str:
        """Extract an ID from a non-empty string; invalid input yields empty.

        Non-strings (numbers, objects) and blank/pure-slash strings yield ""
        rather than being coerced through ``str()`` -- a coerced ID would
        masquerade as valid downstream (e.g., a damaged detail rule set
        being filtered out as "unrelated" instead of being disclosed).
        """
        if not isinstance(iri, str):
            return ""
        return iri.strip().rstrip("/").rsplit("/", 1)[-1].strip()

    @staticmethod
    def _cspec_organization(record: Dict[str, Any]) -> str:
        affiliation = record.get("affiliation")
        if isinstance(affiliation, dict) and affiliation.get("label"):
            return str(affiliation["label"])
        return ""

    @staticmethod
    def _cspec_diseases(gene_entry: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Normalize one gene entry's diseases to name / MONDO id / inheritance."""
        diseases: List[Dict[str, Any]] = []
        for disease in gene_entry.get("diseases") or []:
            if not isinstance(disease, dict):
                continue
            inheritance = [
                str(item.get("@label") or "")
                for item in disease.get("modeOfInheritance") or []
                if isinstance(item, dict)
            ]
            label = str(disease.get("label") or "")
            diseases.append(
                {
                    "name": label,
                    "mondo_id": label,
                    "inheritance": inheritance,
                }
            )
        return diseases

    @staticmethod
    def _cspec_index_structure_error(records: List[Any], gene: str) -> Optional[str]:
        """Validate the index structure the applicability decision depends on.

        Returns an error message describing the first structural defect, or
        None when the index is sufficient to decide applicability. A broken
        record that is silently skipped would read downstream as "no
        specification exists for this gene" -- the exact misreading this
        check exists to prevent. Non-Released records (draft, retired) are
        filtered by status as before and are NOT required to carry full
        Released detail structure. Structural damage includes semantic
        contradiction: an explicit binding of the queried gene to the
        pre-verified mtDNA-only rule set (GN015 v1.0 / 135641398) when the
        gene is outside the 37 rCRS symbols cannot be a valid match, so it
        fails here -- before any detail request -- instead of surfacing as
        a hit.
        """
        for position, record in enumerate(records):
            where = f"index data[{position}]"
            if not isinstance(record, dict):
                return f"{where} is not an object"
            status = record.get("status")
            if not isinstance(status, str) or not status.strip():
                return f"{where}.status is missing or not a string"
            if status.strip().casefold() != "released":
                continue
            spec_ref = record.get("@id")
            if not isinstance(spec_ref, str) or not spec_ref.strip():
                return f"{where} is Released but has no usable @id"
            rule_sets = record.get("ruleSets")
            if not isinstance(rule_sets, list):
                return f"{where} ({spec_ref.rsplit('/', 1)[-1]}) is Released but ruleSets is not a list"
            for rs_position, rule_set in enumerate(rule_sets):
                rs_where = f"{where}.ruleSets[{rs_position}]"
                if not isinstance(rule_set, dict):
                    return f"{rs_where} is not an object"
                genes = rule_set.get("genes")
                if genes is None or genes == []:
                    # No explicit gene binding in the index. That says
                    # nothing about applicability (GN015's official page
                    # provides mitochondrial gene rules while the API lists
                    # none), so the caller keeps such rule sets as
                    # unresolved-scope candidates -- never as "covers
                    # nothing" and never as damage.
                    continue
                if not isinstance(genes, list):
                    return f"{rs_where}.genes is not a list"
                for g_position, gene_entry in enumerate(genes):
                    if not isinstance(gene_entry, dict):
                        return f"{rs_where}.genes[{g_position}] is not an object"
                    label = gene_entry.get("label")
                    if not isinstance(label, str) or not label.strip():
                        return (
                            f"{rs_where}.genes[{g_position}].label is missing "
                            "or not a string"
                        )
                    if label.strip().upper() != gene.upper():
                        # The nested disease/inheritance binding check below
                        # is limited to the requested gene's entries; damage
                        # under other genes' entries simply does not match.
                        continue
                    g_where = f"{rs_where}.genes[{g_position}]"
                    # An explicit binding that contradicts the verified
                    # scope is index damage, not a match: the pre-verified
                    # mtDNA-only rule set cannot cover a query symbol
                    # outside the 37 rCRS genes, so an index binding it to
                    # such a symbol fails the lookup before any detail
                    # request -- never surfacing as a valid hit.
                    if ClinGenTool._cspec_id(rule_set.get("@id")) == _MTDNA_ONLY_SCOPE[
                        "rule_set_id"
                    ] and (
                        ClinGenTool._cspec_pinned_mtdna_rule_set_inapplicable(
                            ClinGenTool._cspec_id(spec_ref),
                            record.get("version"),
                            gene,
                        )
                    ):
                        return (
                            f"{g_where} explicitly binds {gene} to rule set "
                            f"{_MTDNA_ONLY_SCOPE['rule_set_id']} of "
                            f"specification {_MTDNA_ONLY_SCOPE['specification_id']} "
                            f"version {_MTDNA_ONLY_SCOPE['version']}, but that "
                            "rule set's verified scope is limited to the "
                            "mtDNA genes of the human mitochondrial "
                            f"reference genome and does not include {gene}"
                        )
                    binding_error = ClinGenTool._cspec_binding_structure_error(
                        gene_entry, g_where
                    )
                    if binding_error:
                        return binding_error
        return None

    @staticmethod
    def _cspec_binding_structure_error(
        gene_entry: Dict[str, Any], where: str
    ) -> Optional[str]:
        """Validate the requested gene's disease/inheritance binding shape.

        Missing, null, or empty `diseases`/`modeOfInheritance` stay legal
        defaults; a wrong container type, a non-object element, or a
        missing/unusable label is reported with its full path so damaged
        bindings surface as top-level errors instead of being silently
        dropped by `_cspec_diseases` normalization (which keeps its
        responsibilities unchanged).
        """
        diseases = gene_entry.get("diseases")
        if diseases is not None:
            if not isinstance(diseases, list):
                return f"{where}.diseases is not a list"
            for d_index, disease in enumerate(diseases):
                d_where = f"{where}.diseases[{d_index}]"
                if not isinstance(disease, dict):
                    return f"{d_where} is not an object"
                d_label = disease.get("label")
                if not isinstance(d_label, str) or not d_label.strip():
                    return f"{d_where}.label is missing or not a usable string"
                moi = disease.get("modeOfInheritance")
                if moi is not None:
                    if not isinstance(moi, list):
                        return f"{d_where}.modeOfInheritance is not a list"
                    for m_index, item in enumerate(moi):
                        m_where = f"{d_where}.modeOfInheritance[{m_index}]"
                        if not isinstance(item, dict):
                            return f"{m_where} is not an object"
                        m_label = item.get("@label")
                        if not isinstance(m_label, str) or not m_label.strip():
                            return f"{m_where}.@label is missing or not a usable string"
        return None

    def _cspec_matching_rule_sets(self, record: Dict[str, Any], gene: str) -> tuple:
        """Rule sets of `record` split into explicit matches and unresolved.

        Returns (matches, unresolved_rule_set_ids, error_message). Explicit
        matches keep the gene-disease binding of their rule set. Rule sets
        without an index-level gene list (`genes` missing, null, or empty)
        cannot be judged from the index alone -- they are returned as
        unresolved-scope identifiers for the caller to expose as candidates,
        never silently dropped and never treated as determinately
        inapplicable. A rule set that matches (or is unresolved) without a
        usable @id is an error: a blank identifier would silently mix rule
        sets in the detail phase.
        """
        matches: List[Dict[str, Any]] = []
        unresolved: List[str] = []
        for rs_position, rule_set in enumerate(record.get("ruleSets") or []):
            genes_list = rule_set.get("genes")
            if genes_list is None or genes_list == []:
                rule_set_id = self._cspec_id(rule_set.get("@id"))
                if not rule_set_id:
                    return (
                        [],
                        [],
                        (
                            f"ruleSets[{rs_position}] has unresolved gene scope "
                            "but no usable @id"
                        ),
                    )
                unresolved.append(rule_set_id)
                continue
            genes = []
            for gene_entry in genes_list:
                if str(gene_entry.get("label") or "").strip().upper() != gene:
                    continue
                genes.append(
                    {
                        "symbol": str(gene_entry.get("label") or ""),
                        "diseases": self._cspec_diseases(gene_entry),
                    }
                )
            if not genes:
                continue
            rule_set_id = self._cspec_id(rule_set.get("@id"))
            if not rule_set_id:
                return (
                    [],
                    [],
                    (f"ruleSets[{rs_position}] covers {gene} but has no usable @id"),
                )
            matches.append(
                {
                    "rule_set_id": rule_set_id,
                    "genes": genes,
                }
            )
        return matches, unresolved, None

    @staticmethod
    def _cspec_version(content: Dict[str, Any]) -> str:
        version = str(content.get("version") or "").strip()
        if version:
            return version
        match = re.search(
            r"\bversion\s+([0-9]+(?:\.[0-9]+){1,2})\b",
            str(content.get("label") or content.get("title") or ""),
            re.IGNORECASE,
        )
        return match.group(1) if match else ""

    @staticmethod
    def _cspec_pinned_mtdna_rule_set_inapplicable(
        specification_id: str, version: Any, gene: str
    ) -> bool:
        """True when the verified mtDNA-only rule set cannot cover `gene`.

        Only the index-verified combination -- GN015 version 1.0 (the
        index ``version`` field must BE the string "1.0": a JSON number
        or a version inferred from label prose is not the verified index
        fact), rule set 135641398, limited by its official page to the
        genes of the mitochondrial reference genome -- is judged here, and
        the judgement is a local exact-match against
        ``_MTDNA_REFERENCE_GENOME_GENES``: a query symbol outside that
        set (including nuclear-encoded mitochondrial-disease genes such as
        POLG) can never be covered by the rule set, while a symbol
        inside it still discovers the specification as a candidate for
        official-material adjudication. New versions and any other rule
        set id return False and stay on the candidate-verification path.
        No registry request is involved.
        """
        if specification_id != _MTDNA_ONLY_SCOPE["specification_id"]:
            return False
        if not isinstance(version, str) or (
            version.strip() != _MTDNA_ONLY_SCOPE["version"]
        ):
            return False
        return gene not in _MTDNA_REFERENCE_GENOME_GENES

    def _cspec_criteria_for_rule_sets(
        self, detail: Dict[str, Any], rule_set_ids: List[str]
    ) -> tuple:
        """Criterion specifications from `detail`, bound to their rule set id.

        Returns ``(criteria, structure_errors)``. Mirrors the API shape
        confirmed live: each rule set carries its own ``criteriaCodes``, and
        each code lists per-strength ``applicability`` plus a VCEP-specific
        ``description`` when the strength is specified. Valid entries are
        parsed and returned even when sibling elements are damaged; the
        damage is reported with an element-level path in
        ``structure_errors`` (e.g.
        ``detail.ruleSets[0].criteriaCodes[2].evidenceStrengths[1]``)
        instead of being silently dropped. Missing optional prose and
        absent or empty collections are legitimate shapes, not damage, and
        the document is NOT required to carry exactly 28 criteria. A rule
        set element whose @id cannot be read cannot be attributed, so its
        damage is always reported; damage inside a rule set that is clearly
        NOT one of ``rule_set_ids`` is skipped so it cannot contaminate the
        selected rule sets' criteria.
        """
        criteria: List[Dict[str, Any]] = []
        errors: List[str] = []
        rule_sets = detail.get("ruleSets")
        if rule_sets is None:
            return criteria, errors
        if not isinstance(rule_sets, list):
            return criteria, ["detail.ruleSets is not a list"]
        for rs_index, rule_set in enumerate(rule_sets):
            rs_path = f"detail.ruleSets[{rs_index}]"
            if not isinstance(rule_set, dict):
                errors.append(f"{rs_path} is not an object")
                continue
            rule_set_id = self._cspec_id(rule_set.get("@id"))
            if not rule_set_id:
                errors.append(f"{rs_path}.@id is missing or not usable")
                continue
            if rule_set_ids and rule_set_id not in rule_set_ids:
                continue
            codes = rule_set.get("criteriaCodes")
            if codes is None:
                continue
            if not isinstance(codes, list):
                errors.append(f"{rs_path}.criteriaCodes is not a list")
                continue
            for code_index, item in enumerate(codes):
                code_path = f"{rs_path}.criteriaCodes[{code_index}]"
                if not isinstance(item, dict):
                    errors.append(f"{code_path} is not an object")
                    continue
                label = item.get("label")
                if not isinstance(label, str) or not label.strip():
                    errors.append(f"{code_path}.label is not a usable string")
                    continue
                strengths = []
                descriptors = item.get("evidenceStrengths")
                if descriptors is not None:
                    strengths_path = f"{code_path}.evidenceStrengths"
                    if not isinstance(descriptors, list):
                        errors.append(f"{strengths_path} is not a list")
                        descriptors = []
                    for st_index, descriptor in enumerate(descriptors):
                        st_path = f"{strengths_path}[{st_index}]"
                        if not isinstance(descriptor, dict):
                            errors.append(f"{st_path} is not an object")
                            continue
                        st_label = descriptor.get("label")
                        if not isinstance(st_label, str) or not st_label.strip():
                            errors.append(f"{st_path}.label is not a usable string")
                            continue
                        strengths.append(
                            {
                                "strength": st_label,
                                "applicability": descriptor.get("applicability"),
                                "specification_type": descriptor.get(
                                    "specificationType"
                                ),
                                "instructions": descriptor.get("instructionsToUse"),
                                "text": descriptor.get("description"),
                            }
                        )
                criteria.append(
                    {
                        "rule_set_id": rule_set_id,
                        "criterion": label,
                        "applicability": item.get("applicability"),
                        "instructions": item.get("description"),
                        "strengths": strengths,
                        "criterion_id": item.get("@id"),
                    }
                )
        return criteria, errors

    def _resolve_cspec(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        from .cspec_runtime import resolve_cspec

        return resolve_cspec(
            self, arguments, _MTDNA_ONLY_SCOPE, _MTDNA_REFERENCE_GENOME_GENES
        )

    def _search_cspec(
        self, arguments: Dict[str, Any], _internal: bool = False
    ) -> Dict[str, Any]:
        """Find current Released ClinGen CSpec specifications for a gene.

        Two-step lookup against the CSpec registry (shapes confirmed live
        2026-09-09): the ``svis`` index lists every SequenceVariantInterpretation
        document with status/affiliation/rule sets/version, and each document's
        detail endpoint adds the per-criterion strength specifications and the
        assertion method reference.

        ``_internal`` is for the resolver only: it adds ``_scope_prefilter``,
        the pinned rule sets this search removed, so the resolver can traverse
        their version-bound scope and account for them in its receipt. The
        public search output never carries it.

        Outcome discipline:
          * index lookup fails -> ``status: error``; an error is never a
            statement that the gene has no specification;
          * no Released specification covers the gene -> ``status: success``
            with empty ``data`` and a note directing generic ACMG/SVI rules;
          * a detail fetch fails for one specification -> the entry is kept,
            marked ``detail_fetch_failed`` with the failure repeated in
            ``partial_failures``, and its ``missing_materials`` names what
            could not be retrieved;
          * the one index-verified mtDNA-only unbound candidate (GN015
            version 1.0, rule set 135641398, limited by its official page
            to the genes of the mitochondrial reference genome) is
            scope-filtered BEFORE candidates are generated, by exact local
            membership in the 37 rCRS HGNC gene symbols: a query symbol
            on that list still discovers GN015 as a candidate for
            official-material adjudication, while a symbol outside it --
            including nuclear-encoded mitochondrial-disease genes such as
            POLG -- never sees GN015 in results, candidates or notes. New
            versions, other unverified rule sets and every other unbound
            record keep the candidate-verification flow; no registry
            request is made at search time.

        The API JSON is a structured summary, not the full specification
        prose: every success carries a note directing the caller to read the
        official page (``url``, via ``get_webpage_text_from_url``) before
        using a specification for classification.
        """
        gene = str(arguments.get("gene") or "").strip().upper()
        if not gene:
            return {
                "status": "error",
                "error": "Missing required parameter: gene",
            }
        index_url = f"{CSPEC_API_BASE_URL}/svis"
        try:
            response = requests.get(index_url, timeout=self.timeout)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(
                payload.get("data"), list
            ):
                return {
                    "status": "error",
                    "error": (
                        "Unexpected CSpec index response shape (expected an "
                        "object with a 'data' list); this is a lookup "
                        "failure, not a statement that no specification "
                        f"exists for {gene}."
                    ),
                }
            records = payload["data"]

            # Applicability is decided FROM this index, so a record the
            # decision depends on must be structurally sound: a silently
            # skipped broken record would read as "no specification exists".
            structure_error = self._cspec_index_structure_error(records, gene)
            if structure_error is not None:
                return {
                    "status": "error",
                    "error": (
                        f"CSpec index contains a damaged record: "
                        f"{structure_error}. The applicability of "
                        f"specifications to {gene} cannot be decided from "
                        "this response; this is a data-structure failure, "
                        "not a statement that no specification exists for "
                        f"{gene}."
                    ),
                }

            matches: List[Dict[str, Any]] = []
            unresolved_candidates: List[Dict[str, Any]] = []
            partial_failures: Dict[str, str] = {}
            scope_prefilter: List[Dict[str, Any]] = []
            for record in records:
                if not self._released_cspec(record):
                    continue
                rule_sets, unresolved_ids, match_error = self._cspec_matching_rule_sets(
                    record, gene
                )
                if match_error is not None:
                    return {
                        "status": "error",
                        "error": (
                            f"CSpec index record matched {gene} but is "
                            f"damaged: {match_error}. This is a "
                            "data-structure failure, not a statement that no "
                            f"specification exists for {gene}."
                        ),
                    }
                specification_id = self._cspec_id(record.get("@id"))
                if not specification_id:
                    return {
                        "status": "error",
                        "error": (
                            "CSpec index record relevant to "
                            f"{gene} has a @id that normalizes to an empty "
                            "identifier; its specifications cannot be "
                            "addressed. This is a data-structure failure, "
                            "not a statement that no specification exists "
                            f"for {gene}."
                        ),
                    }
                # A Released record whose gene scope cannot be decided from
                # the index (rule sets without gene lists, or no rule sets
                # at all) is preserved as a candidate -- the index not
                # listing genes says nothing about applicability. The one
                # exception is decided here, BEFORE the candidate exists:
                # the pre-verified mtDNA-only rule set, whose official
                # scope is the 37 genes of the mitochondrial reference
                # genome, cannot cover a query symbol outside that set, so
                # it is removed from the candidate's rule sets entirely
                # (and the candidate disappears when nothing else remains).
                if unresolved_ids or record.get("ruleSets") == []:
                    remaining_ids = unresolved_ids
                    if self._cspec_pinned_mtdna_rule_set_inapplicable(
                        specification_id,
                        # The pin is the index's explicit version field,
                        # RAW: `_cspec_version`'s label fallback and str()
                        # coercion are thinner evidence than the verified
                        # index fact (a JSON number 1.0 must not pass as
                        # the string "1.0").
                        record.get("version"),
                        gene,
                    ):
                        pinned_rule_set_id = _MTDNA_ONLY_SCOPE["rule_set_id"]
                        remaining_ids = [
                            rs_id
                            for rs_id in unresolved_ids
                            if rs_id != pinned_rule_set_id
                        ]
                        if _internal and len(remaining_ids) != len(unresolved_ids):
                            # Handed to the resolver, which binds the pin to
                            # the version-bound official page before relying
                            # on it; the public output stays as it was.
                            scope_prefilter.append(
                                {
                                    "specification_id": specification_id,
                                    "version": record.get("version"),
                                    "rule_set_id": pinned_rule_set_id,
                                    "url": str(
                                        record.get("url")
                                        or f"{CSPEC_UI_DOC_URL}/{specification_id}"
                                    ),
                                    "basis": "pinned_index_identity",
                                }
                            )
                    if remaining_ids or record.get("ruleSets") == []:
                        unresolved_candidates.append(
                            {
                                "specification_id": specification_id,
                                "version": self._cspec_version(record) or None,
                                "vcep": self._cspec_organization(record) or None,
                                "url": str(
                                    record.get("url")
                                    or f"{CSPEC_UI_DOC_URL}/{specification_id}"
                                ),
                                "api_url": (
                                    f"{CSPEC_API_BASE_URL}/"
                                    f"SequenceVariantInterpretation/id/"
                                    f"{specification_id}"
                                ),
                                "rule_set_ids": remaining_ids,
                                "scope_reason": "gene_binding_unavailable",
                            }
                        )
                if not rule_sets:
                    continue
                detail_url = (
                    f"{CSPEC_API_BASE_URL}/SequenceVariantInterpretation/id/"
                    f"{specification_id}"
                )
                entry: Dict[str, Any] = {
                    "specification_id": specification_id,
                    "gene": gene,
                    "vcep": self._cspec_organization(record),
                    "version": self._cspec_version(record),
                    "status": "Released",
                    "url": str(
                        record.get("url") or f"{CSPEC_UI_DOC_URL}/{specification_id}"
                    ),
                    "api_url": detail_url,
                    "rule_sets": rule_sets,
                    "diseases": [
                        disease
                        for rule_set in rule_sets
                        for gene_entry in rule_set["genes"]
                        for disease in gene_entry["diseases"]
                    ],
                    "missing_materials": [],
                }
                try:
                    detail_response = requests.get(detail_url, timeout=self.timeout)
                    detail_response.raise_for_status()
                    detail = detail_response.json()
                    # A structurally damaged detail keeps the candidate
                    # specification but is distinguished from a legitimate
                    # response that merely lacks optional material: neither
                    # state may be read as "specification fully read".
                    detail_structures: List[str] = []
                    if not isinstance(detail, dict):
                        detail_structures.append("detail response is not an object")
                        detail = {}
                    # F03 (2026-10-13): the merged entry must not present
                    # detail material under index identity when the detail's
                    # own @id, version or cspecStatus contradicts the index
                    # record it was fetched for. Absent optional metadata is
                    # NOT a failure; a present contradiction is disclosed
                    # through the existing partial-failure channels with the
                    # field and both values, while the usable rules are
                    # kept. Version comparison is exact after whitespace
                    # stripping (no equivalence inference); status
                    # comparison ignores case.
                    #
                    # Follow-up 2026-10-14: TYPE is checked before any
                    # comparison. A missing key, null or blank value is
                    # optional information absent (compatible, exactly as
                    # before); a present non-string value, or a non-empty
                    # @id that cannot be normalized (e.g. "///"), is DAMAGE
                    # disclosed with the field name and actual value. The
                    # damage strings join the same detail_structures
                    # channel, so partial_failures / missing_materials /
                    # detail_structure_failed all pick them up. Crucially, a
                    # non-string version is NOT stringified and NOT rescued
                    # by the label/title fallback: a float 2.1 used to
                    # coerce to "2.1", match the index and hide the damage
                    # completely.
                    if "@id" in detail:
                        raw_detail_id = detail["@id"]
                        if raw_detail_id is not None:
                            if not isinstance(raw_detail_id, str):
                                detail_structures.append(
                                    "detail @id is malformed: expected a "
                                    "string, got "
                                    f"{type(raw_detail_id).__name__} "
                                    f"({raw_detail_id!r})"
                                )
                            elif raw_detail_id.strip() and (
                                not self._cspec_id(raw_detail_id)
                            ):
                                detail_structures.append(
                                    "detail @id is malformed: "
                                    f"{raw_detail_id!r} cannot be normalized "
                                    "to a CSpec id"
                                )
                    if "version" in detail:
                        raw_detail_version = detail["version"]
                        if raw_detail_version is not None and (
                            not isinstance(raw_detail_version, str)
                        ):
                            detail_structures.append(
                                "detail version is malformed: expected a "
                                "string, got "
                                f"{type(raw_detail_version).__name__} "
                                f"({raw_detail_version!r})"
                            )
                    if "cspecStatus" in detail:
                        raw_detail_status = detail["cspecStatus"]
                        if raw_detail_status is not None and (
                            not isinstance(raw_detail_status, str)
                        ):
                            detail_structures.append(
                                "detail cspecStatus is malformed: expected "
                                "a string, got "
                                f"{type(raw_detail_status).__name__} "
                                f"({raw_detail_status!r})"
                            )
                    detail_id = self._cspec_id(detail.get("@id"))
                    if detail_id and detail_id != specification_id:
                        detail_structures.append(
                            f"detail @id {detail_id} does not match index "
                            f"@id {specification_id}"
                        )
                    index_version = entry["version"] or ""
                    detail_version = self._cspec_version(detail)
                    if (
                        index_version
                        and detail_version
                        and (detail_version != index_version)
                    ):
                        detail_structures.append(
                            f"detail version {detail_version!r} does not "
                            f"match index version {index_version!r}"
                        )
                    detail_status = detail.get("cspecStatus")
                    if isinstance(detail_status, str) and detail_status.strip():
                        index_status = str(record.get("status") or "").strip()
                        if index_status and (
                            detail_status.strip().casefold() != index_status.casefold()
                        ):
                            detail_structures.append(
                                f"detail cspecStatus "
                                f"{detail_status.strip()!r} does not match "
                                f"index status {index_status!r}"
                            )
                    rule_set_ids = [rs["rule_set_id"] for rs in rule_sets]
                    criteria, criteria_errors = self._cspec_criteria_for_rule_sets(
                        detail, rule_set_ids
                    )
                    entry["criterion_modifications"] = criteria
                    # Per-rule-set coverage: a matched rule set whose
                    # criteria are absent from the detail is a named
                    # material gap even when other rule sets parsed fine --
                    # a non-empty overall list must not hide it.
                    covered_ids = {item["rule_set_id"] for item in criteria}
                    for rule_set_id in rule_set_ids:
                        if rule_set_id not in covered_ids:
                            entry["missing_materials"].append(
                                f"criterion_specifications (rule_set_id={rule_set_id})"
                            )
                    detail_structures.extend(criteria_errors)
                    entry["version"] = entry["version"] or self._cspec_version(detail)
                    entry["last_updated"] = detail.get("lastUpdated")
                    assertion_method = detail.get("assertionMethod")
                    entry["assertion_method_url"] = (
                        str(assertion_method.get("url") or "")
                        if isinstance(assertion_method, dict)
                        else None
                    )
                    entry["specification"] = detail
                    if detail_structures:
                        entry["detail_structure_failed"] = True
                        entry["missing_materials"].append(
                            "full_specification (detail structure damaged: "
                            + "; ".join(detail_structures)
                            + ")"
                        )
                        for structure_error in criteria_errors:
                            entry["missing_materials"].append(
                                "criterion_specifications (structure error: "
                                + structure_error
                                + ")"
                            )
                        partial_failures[specification_id] = (
                            "detail structure damaged: " + "; ".join(detail_structures)
                        )
                    if not entry["assertion_method_url"]:
                        entry["missing_materials"].append("assertion_method")
                    if not criteria and not criteria_errors:
                        entry["missing_materials"].append("criterion_specifications")
                except Exception as exc:  # noqa: BLE001 - one bad detail must not sink the search
                    partial_failures[specification_id] = f"{type(exc).__name__}: {exc}"
                    entry["detail_fetch_failed"] = True
                    entry["missing_materials"].append(
                        "full_specification (detail fetch failed; retry or "
                        "read the official page directly)"
                    )
                matches.append(entry)

            result: Dict[str, Any] = {
                "status": "success",
                "gene": gene,
                "data": matches,
                "total": len(matches),
                "unresolved_scope_specs": unresolved_candidates,
                "provider": "ClinGen CSpec Registry",
                "request_url": response.url,
                "index_provenance": {
                    "request_url": response.url,
                    "etag": getattr(response, "headers", {}).get("ETag"),
                    "last_modified": getattr(response, "headers", {}).get(
                        "Last-Modified"
                    ),
                },
                "note": (
                    "The API JSON is a structured summary, not the full "
                    "specification prose. Before classifying under a "
                    "returned specification, read its official page (the "
                    "`url` field) with get_webpage_text_from_url, including "
                    "any attachments and the assertion method it references."
                ),
            }
            if not matches and unresolved_candidates:
                result["note"] = (
                    f"No explicit gene match for {gene} in the CSpec index, "
                    f"but {len(unresolved_candidates)} Released "
                    "specification(s) whose gene scope the index does not "
                    "resolve remain listed in `unresolved_scope_specs`. "
                    "Resolve their scope against the official materials "
                    "before concluding whether a specification applies; do "
                    "not default to generic rules while candidates are "
                    "unresolved."
                )
            elif not matches:
                result["note"] = (
                    f"No Released ClinGen CSpec specification covers gene "
                    f"{gene} in the CSpec registry. That is a valid empty "
                    "result, not a lookup failure: classify under the "
                    "generic ACMG/AMP 2015 + ClinGen SVI rules. Do not infer "
                    "from this that VCEP guidance cannot exist elsewhere."
                )
            elif unresolved_candidates:
                result["note"] += (
                    f" Additionally, {len(unresolved_candidates)} Released "
                    "specification(s) with unresolved gene scope are listed "
                    "in `unresolved_scope_specs` and may also apply to "
                    f"{gene}."
                )
            if partial_failures:
                result["partial_failures"] = partial_failures
            if _internal:
                result["_scope_prefilter"] = scope_prefilter
            return result
        except requests.exceptions.Timeout:
            return {"status": "error", "error": f"Timeout after {self.timeout}s"}
        except requests.exceptions.HTTPError as e:
            return {
                "status": "error",
                "error": (
                    f"CSpec index request failed (HTTP "
                    f"{e.response.status_code if e.response is not None else '?'}): "
                    "this is a lookup failure, not a statement that no "
                    f"specification exists for {gene}."
                ),
            }
        except requests.RequestException as exc:
            return {
                "status": "error",
                "error": (
                    f"ClinGen CSpec request failed: {exc}. This is a lookup "
                    f"failure, not a statement that no specification exists "
                    f"for {gene}."
                ),
            }
        except ValueError as exc:
            return {
                "status": "error",
                "error": (
                    f"CSpec index response was not valid JSON: {exc}. This "
                    "is a lookup failure, not a statement that no "
                    f"specification exists for {gene}."
                ),
            }

    def _parse_csv(self, csv_text: str) -> List[Dict[str, Any]]:
        """Parse CSV text into list of dictionaries.

        Handles ClinGen's special CSV format which has metadata headers
        before the actual data rows.
        """
        result = []
        try:
            lines = csv_text.strip().split("\n")

            # Find the header row (contains "GENE SYMBOL" or similar)
            header_idx = None
            for i, line in enumerate(lines):
                if "GENE SYMBOL" in line.upper():
                    header_idx = i
                    break

            if header_idx is None:
                # Fallback - try standard CSV parsing
                reader = csv.DictReader(io.StringIO(csv_text))
                for row in reader:
                    cleaned = {k: v for k, v in row.items() if v and k}
                    if cleaned:
                        result.append(cleaned)
                return result

            # Find where actual data starts (skip separator row after header)
            data_start = header_idx + 1
            if data_start < len(lines) and "+++++" in lines[data_start]:
                data_start += 1

            # Build new CSV content: header + data rows
            header_line = lines[header_idx]
            data_lines = [line for line in lines[data_start:] if "+++++" not in line]
            csv_content = header_line + "\n" + "\n".join(data_lines)

            # Use StringIO to read CSV from string
            reader = csv.DictReader(io.StringIO(csv_content))
            for row in reader:
                # Clean up the row - remove empty values
                cleaned = {}
                for k, v in row.items():
                    if v and k:
                        # Strip whitespace
                        k = k.strip()
                        v = v.strip()
                        if v:
                            cleaned[k] = v
                if cleaned and len(cleaned) > 2:  # Must have meaningful data
                    result.append(cleaned)
        except Exception:
            # Log but don't fail
            pass
        return result
