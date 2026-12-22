"""Independent preflight of an ACMG gene-disease-inheritance scene.

``ACMG_check_gene_disease_scene`` answers one narrow question before any
variant rule is applied: do the curated gene-disease validity sources agree
with the exact gene, exact MONDO disease and inheritance that is about to be
classified? A scene can pair a variant's gene with a disease that belongs to a
different gene (for example another gene-defined subtype of a disease family),
and the Released-specification lookup says nothing about that: a gene with no
specification resolves to ``no_applicable_spec`` and the classification goes on
under generic rules against the wrong disease.

Three statuses are returned, and only two explicit, adopted rules can produce
``conflict``:

``scene_refuted``
    A curated validity record for the exact gene, the exact MONDO disease and
    the requested inheritance carries an explicit Refuted verdict (GenCC
    ``Refuted Evidence``, ClinGen ``Refuted``). "No Known Disease
    Relationship" states that no relationship is established: it is
    insufficient evidence, not a refutation, and never yields a conflict.
``curated_subtype_gene_mismatch``
    The exact MONDO disease is an entry of the bundled curated subtype map and
    the requested gene is not the gene that entry names.

Nothing else yields ``conflict``: not the absence of any record, not a similar
disease name, not a record for the same disease under another gene, not a
parent or child term of the disease, not a record whose inheritance is unknown,
not a "No Known Disease Relationship" record, and not a provider that could not
be read. Each of those leaves the scene ``unverified`` with a structured
reason. Contradictory evidence that no adopted rule settles is ``unverified``
with ``source_disagreement``.

``consistent`` needs a Definitive, Strong or Moderate validity record for the
exact gene, exact MONDO disease and requested inheritance, with every
configured source read and no contested record left behind. A Limited
classification, or one submitter's mode of inheritance, does not establish a
scene. The curated subtype map drives only the ``curated_subtype_gene_mismatch``
rule and the disclosures; it never establishes a scene by itself.

Every list in a receipt is capped and every sentence names at most a few
records, so a routine receipt stays far below the compact-mode size limit and
no result arrives as a truncated preview. Totals are always reported beside a
capped list, and a record's details appear once, in ``exact_scene_records``.

The check is independent of the CSpec resolver, whose statuses stay about
Released specifications, and it changes no calculator input.

How long a read may take
------------------------
Both sources are read at the same time, each on its own thread and on its own
deadline (GenCC 20 s, ClinGen 15 s; ``TOOLUNIVERSE_SCENE_PROVIDER_DEADLINE_SECONDS``
sets both). The check returns when both have answered or their deadlines have
passed, whichever is first, so it costs at most the longer deadline — the same
bound through the SDK, ``tu run`` and MCP, none of which bounds a tool call by
itself. A read that misses its deadline is reported as unread
(``error_code: deadline_exceeded``, retryable) and is not killed: what it
fetches late still fills the caches a later call reads. Every entry under
``sources`` states its own ``elapsed_seconds`` and ``deadline_seconds``, and a
failure also its ``error_code`` and, when known, whether and when to retry.
"""

import hashlib
import json
import math
import os
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .clingen_tool import CLINGEN_BASE_URL, ClinGenTool, _not_a_gene_symbol
from .cspec_runtime import _inheritance, _mondo
from .gencc_tool import GENCC_TSV_URL, GenCCExportError, _load_gencc_export

TOOL_NAME = "ACMG_check_gene_disease_scene"
SUBTYPE_MAP_FILE = (
    Path(__file__).with_name("data") / "acmg_gene_disease_subtype_map.json"
)
CLINGEN_GENE_VALIDITY_URL = f"{CLINGEN_BASE_URL}/kb/gene-validity/download"
CLINGEN_GENE_VALIDITY_PAGE = f"{CLINGEN_BASE_URL}/kb/gene-validity"

_ARGUMENTS = ("gene", "mondo_id", "inheritance_id")
# Names of neighbouring tools that a caller may reach for by habit. They are
# refused with a pointer to this tool's own name, never accepted as aliases.
_MISFILED_ARGUMENTS = {
    "disease": "mondo_id (an exact MONDO id, as ClinGen_resolve_cspec returns it)",
    "disease_id": "mondo_id (an exact MONDO id, as ClinGen_resolve_cspec returns it)",
    "inheritance": "inheritance_id",
    "inheritance_mode": "inheritance_id",
    "variant_context": "gene, mondo_id and inheritance_id, one field each",
    "tool_name": "the compact-mode execute_tool argument, not a field of this tool",
    "tool_names": "the compact-mode get_tool_info argument, not a field of this tool",
}
_MONDO_ID = re.compile(r"MONDO:[0-9]{7}")
_HP_ID = re.compile(r"HP:[0-9]{7}")
_ADAPTER_CACHE_TTL = 3600  # the GenCC export's own cache lifetime

# How long the check waits for each source before reporting it unread. They
# are generous for a healthy read of either file (seconds) and together stay
# well inside a typical MCP client's request timeout; both can be set at once
# with TOOLUNIVERSE_SCENE_PROVIDER_DEADLINE_SECONDS, for a client that allows
# less, or more, than this.
GENCC_DEADLINE_SECONDS = 20.0
CLINGEN_DEADLINE_SECONDS = 15.0
SCENE_DEADLINE_ENV = "TOOLUNIVERSE_SCENE_PROVIDER_DEADLINE_SECONDS"
SCENE_DEADLINE_MIN_SECONDS = 0.05
SCENE_DEADLINE_MAX_SECONDS = 300.0

# How this module names a failure of its own, beside the codes gencc_tool
# gives its transport failures. ``provider_error`` is the provider's own error
# report, whose retryability it does not state.
DEADLINE_EXCEEDED = "deadline_exceeded"
INVALID_RESPONSE = "invalid_response"
PROVIDER_ERROR = "provider_error"
_TIMEOUT_REPORT = "Timeout after "  # how ClinGenTool words a request timeout
_OTHER_GENE_LIMIT = 10

# Inheritance is matched through one equivalence class per mode. The HP ids and
# labels were read from the public HP ontology (EBI OLS4, 2026-12-07). The short
# codes are the ClinGen gene-validity file's whole MOI vocabulary (AD, AR, XL,
# SD, MT, UD; measured over its 3,746 rows of FILE CREATED 2026-12-07). An
# unspecified X-linked record never matches a dominant or recessive one: the
# classes are kept apart on purpose.
_INHERITANCE_CLASSES: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "autosomal_dominant",
        "HP:0000006",
        "Autosomal dominant inheritance",
        ("ad", "autosomal dominant", "autosomal dominant inheritance"),
    ),
    (
        "autosomal_recessive",
        "HP:0000007",
        "Autosomal recessive inheritance",
        ("ar", "autosomal recessive", "autosomal recessive inheritance"),
    ),
    (
        "x_linked",
        "HP:0001417",
        "X-linked inheritance",
        ("xl", "x-linked", "x-linked inheritance", "x-linked inherited"),
    ),
    (
        "x_linked_dominant",
        "HP:0001423",
        "X-linked dominant inheritance",
        ("xld", "x-linked dominant", "x-linked dominant inheritance"),
    ),
    (
        "x_linked_recessive",
        "HP:0001419",
        "X-linked recessive inheritance",
        ("xlr", "x-linked recessive", "x-linked recessive inheritance"),
    ),
    (
        "mitochondrial",
        "HP:0001427",
        "Mitochondrial inheritance",
        ("mt", "mitochondrial", "mitochondrial inheritance"),
    ),
    (
        "y_linked",
        "HP:0001450",
        "Y-linked inheritance",
        ("yl", "y-linked", "y-linked inheritance"),
    ),
    (
        "semidominant",
        "HP:0032113",
        "Semidominant inheritance",
        ("sd", "semidominant", "semidominant inheritance"),
    ),
)
# HP:0000005 is the root "Mode of inheritance" term: GenCC uses it, titled
# "Unknown", for submissions that state no mode. ClinGen writes "UD".
_UNSTATED_INHERITANCE = frozenset(
    {
        "hp:0000005",
        "unknown",
        "ud",
        "unreported",
        "not reported",
        "not applicable",
        "none",
        "unspecified",
        "other",
    }
)

# Stances were read from the sources, not assigned by intuition. GenCC titles
# carry the word "Evidence" (eight classification curies over the 31,868-row
# export of 2026-12-06); the ClinGen file drops it. "Supportive" is Orphanet's
# own category inside GenCC: it is disclosed, but it is not a ClinGen-framework
# validity strength, so it never establishes a scene. Disputed and Animal Model
# Only are contested rather than refuted.
#
# "No Known Disease Relationship" is not a refutation (coordinator decision,
# 2026-12-07). It states that no relationship is established, which is
# insufficient evidence, not a negative: absence of a relationship must never
# be consumed as refutation of one. The only live negative is an explicit
# "Refuted Evidence" / "Refuted" verdict, and only for the exact gene, the
# exact disease and the requested inheritance.
_STANCE_BY_CURIE = {
    "GENCC:100001": "supports",
    "GENCC:100002": "supports",
    "GENCC:100003": "supports",
    "GENCC:100004": "weak",
    "GENCC:100005": "disputed",
    "GENCC:100006": "refutes",
    "GENCC:100008": "no_relationship",
    "GENCC:100009": "unclassified",
}
_STANCE_BY_TITLE = {
    "definitive": "supports",
    "strong": "supports",
    "moderate": "supports",
    "limited": "weak",
    "disputed": "disputed",
    "disputed evidence": "disputed",
    "animal model only": "disputed",
    "refuted": "refutes",
    "refuted evidence": "refutes",
    "no known disease relationship": "no_relationship",
    "supportive": "unclassified",
}
_STANCE_RANK = {
    "supports": 0,
    "weak": 1,
    "unclassified": 2,
    "disputed": 3,
    "no_relationship": 4,
    "refutes": 5,
}
_TITLE_RANK = {"Definitive": 0, "Strong": 1, "Moderate": 2}

# A receipt carries at most this many records of the exact scene and names at
# most this many in any sentence. The totals are always reported, so a capped
# list is disclosed as capped and never read as the whole picture.
_EXACT_RECORD_LIMIT = 25
_LISTING_LIMIT = 5

_SOURCE_LABEL = {
    "gencc": "GenCC",
    "clingen_gene_validity": "ClinGen gene-disease validity",
}
_GENE_RELATIONSHIPS = frozenset(
    {"gene_defined_subtype", "directly_associated_gene", "associated_gene"}
)
_CITATION_RELATIONSHIPS = _GENE_RELATIONSHIPS | {
    "validity_submission",
    "identifier_cross_reference",
}


class _InvalidInput(ValueError):
    """A malformed request; the dispatcher reports it verbatim as an error."""


class ProviderUnavailable(RuntimeError):
    """A configured source could not be read; that is never evidence.

    Besides the provider's name and what it said, a failure carries what is
    known about trying again: ``error_code`` (how it failed), ``retryable``,
    and for a rate limit ``retry_after_seconds``, ``next_allowed_time`` and
    ``status_code``. What is not known is left None and not reported.
    """

    def __init__(
        self,
        provider: str,
        error: str,
        *,
        error_code: str | None = None,
        retryable: bool | None = None,
        retry_after_seconds: float | None = None,
        next_allowed_time: str | None = None,
        status_code: int | None = None,
    ):
        super().__init__(f"{provider}: {error}")
        self.provider = provider
        self.error_code = error_code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        self.next_allowed_time = next_allowed_time
        self.status_code = status_code

    def diagnostics(self) -> dict[str, Any]:
        """What the source's entry under ``sources`` says about this failure."""
        report: dict[str, Any] = {}
        for key in (
            "error_code",
            "retryable",
            "retry_after_seconds",
            "next_allowed_time",
            "status_code",
        ):
            value = getattr(self, key)
            if value is not None:
                report[key] = value
        return report


def _error(message: str) -> _InvalidInput:
    return _InvalidInput(f"{TOOL_NAME}: {message}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _exact_mondo_id(value: Any) -> str | None:
    """An exact MONDO curie, accepting the forms the resolver normalizes."""
    if value is None:
        return None
    normalized = _mondo(value)
    return normalized if normalized and _MONDO_ID.fullmatch(normalized) else None


def _normalize_inheritance(value: Any) -> dict[str, str] | None:
    """One inheritance equivalence class, or None when no mode is stated."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    folded = text.casefold()
    if folded in _UNSTATED_INHERITANCE:
        return None
    for key, hp_id, label, aliases in _INHERITANCE_CLASSES:
        if folded == hp_id.casefold() or folded in aliases:
            return {"key": key, "id": hp_id, "label": label}
    upper = text.upper()
    if _HP_ID.fullmatch(upper):
        return {"key": upper, "id": upper, "label": upper}
    return None


def _stance(curie: Any, title: Any) -> str:
    stance = _STANCE_BY_CURIE.get(str(curie or "").strip().upper())
    if stance:
        return stance
    return _STANCE_BY_TITLE.get(str(title or "").strip().casefold(), "unclassified")


def _rank(record: dict[str, Any]) -> tuple[int, int, str, str]:
    return (
        _STANCE_RANK[record["stance"]],
        _TITLE_RANK.get(record["classification"], 3),
        record["gene"],
        str(
            record["citation"].get("submitter") or record["citation"].get("gcep") or ""
        ),
    )


# --------------------------------------------------------------------------- #
# The curated subtype map
# --------------------------------------------------------------------------- #
def _map_object(value: Any, where: str) -> dict[str, Any]:
    """The object the bundled map must hold at `where`; anything else is a defect."""
    if isinstance(value, dict):
        return value
    raise ValueError(f"{where} is not an object")


def _validate_subtype_map(data: Any) -> dict[str, Any]:
    """Check the bundled map and normalize it, or raise: a broken map is a defect."""
    if (
        not isinstance(data, dict)
        or data.get("schema") != "acmg_gene_disease_subtype_map_v1"
    ):
        raise ValueError("curated subtype map has an unknown schema")
    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("curated subtype map has no entries")
    normalized: list[dict[str, Any]] = []
    seen = set()
    for position, item in enumerate(entries):
        entry = _map_object(item, f"curated subtype map entry [{position}]")
        where = f"curated subtype map entry {entry.get('mondo_id')!r}"
        mondo_id = _exact_mondo_id(entry.get("mondo_id"))
        gene = str(entry.get("gene_symbol") or "").strip().upper()
        if not mondo_id or not gene or entry.get("subtype_kind") != "gene_defined":
            raise ValueError(f"{where} is not an exact gene_defined mapping")
        if mondo_id in seen:
            raise ValueError(f"{where} is mapped by more than one entry")
        seen.add(mondo_id)
        citations = entry.get("citations")
        if not isinstance(citations, list) or not citations:
            raise ValueError(f"{where} has no citations")
        names_gene = False
        for index, raw in enumerate(citations):
            citation = _map_object(raw, f"{where} citation [{index}]")
            for key in (
                "source",
                "title",
                "url",
                "retrieved_on",
                "relationship",
                "states",
            ):
                if not isinstance(citation.get(key), str) or not citation[key].strip():
                    raise ValueError(f"{where} citation is missing {key}")
            relationship = citation["relationship"]
            if relationship not in _CITATION_RELATIONSHIPS:
                raise ValueError(f"{where} citation has an unknown relationship")
            if citation.get(
                "inheritance_id"
            ) is not None and not _normalize_inheritance(citation["inheritance_id"]):
                raise ValueError(f"{where} citation states an unrecognized inheritance")
            if relationship in _GENE_RELATIONSHIPS:
                if gene not in citation["states"].upper():
                    raise ValueError(
                        f"{where}: the {relationship} citation does not name {gene}"
                    )
                names_gene = True
        if not names_gene:
            raise ValueError(f"{where} has no citation that names its gene")
        normalized.append(dict(entry, mondo_id=mondo_id, gene_symbol=gene))
    provenance = {
        "status": "ok",
        "source": "curated gene-defined subtype map bundled with ToolUniverse",
        "file": "src/tooluniverse/data/acmg_gene_disease_subtype_map.json",
        "schema": data["schema"],
        "retrieved_on": data.get("retrieved_on"),
        "entry_count": len(normalized),
    }
    return {"provenance": provenance, "entries": normalized}


_SUBTYPE_MAP: dict[str, Any] | None = None


def _subtype_map() -> dict[str, Any]:
    global _SUBTYPE_MAP
    if _SUBTYPE_MAP is None:
        raw = SUBTYPE_MAP_FILE.read_bytes()
        try:
            loaded = _validate_subtype_map(json.loads(raw.decode("utf-8")))
        except (ValueError, UnicodeDecodeError) as exc:
            raise _error(f"bundled curated subtype map is invalid: {exc}") from exc
        loaded["provenance"] = dict(
            loaded["provenance"], sha256=hashlib.sha256(raw).hexdigest()
        )
        _SUBTYPE_MAP = loaded
    return _SUBTYPE_MAP


def _citation(citation: dict[str, Any]) -> dict[str, Any]:
    public = {
        key: citation.get(key)
        for key in (
            "source",
            "title",
            "url",
            "retrieved_on",
            "relationship",
            "states",
            "inheritance_id",
            "inheritance_statement",
        )
    }
    for key in (
        "submitter",
        "accession",
        "classification",
        "classification_curie",
        "inheritance_label",
        "evaluated_on",
        "submitted_on",
        "pmids",
        "public_report_url",
    ):
        if key in citation:
            public[key] = citation[key]
    return public


def _entry_public(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "mondo_id": entry["mondo_id"],
        "mondo_label": entry.get("mondo_label"),
        "abbreviation": entry.get("abbreviation"),
        "omim_id": entry.get("omim_id"),
        "gene_symbol": entry["gene_symbol"],
        "hgnc_id": entry.get("hgnc_id"),
        "subtype_kind": entry["subtype_kind"],
        "inheritance_stated_by_citations": sorted(
            {
                citation["inheritance_id"]
                for citation in entry["citations"]
                if citation.get("inheritance_id")
            }
        ),
        "citations": [_citation(item) for item in entry["citations"]],
    }


# --------------------------------------------------------------------------- #
# Source adapters
# --------------------------------------------------------------------------- #
def _gencc_record(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ProviderUnavailable(
            "gencc", "the export contains a row that is not an object"
        )
    gene = str(row.get("gene_symbol") or "").strip().upper()
    submitted = str(row.get("submitted_as_hgnc_symbol") or "").strip().upper()
    classification = str(row.get("classification_title") or "").strip()
    return {
        "source": "gencc",
        "genes": {gene, submitted} - {""},
        "gene": gene or submitted,
        "mondo_id": _exact_mondo_id(row.get("disease_curie")),
        "inheritance": _normalize_inheritance(row.get("moi_curie"))
        or _normalize_inheritance(row.get("moi_title")),
        "inheritance_as_stated": (
            " ".join(
                item for item in (row.get("moi_curie"), row.get("moi_title")) if item
            )
            or None
        ),
        "classification": classification,
        "stance": _stance(row.get("classification_curie"), classification),
        "citation": {
            "submitter": row.get("submitter_title") or None,
            "uuid": row.get("uuid") or None,
            "submission_id": row.get("submitted_as_submission_id") or None,
            "submitted": row.get("submitted_as_date") or None,
            "run_date": row.get("submitted_run_date") or None,
            "hgnc_id": row.get("gene_curie") or None,
            "submitted_disease_id": row.get("disease_original_curie") or None,
            "pmids": [
                item.strip()
                for item in str(row.get("submitted_as_pmids") or "").split(",")
                if item.strip()
            ],
            "public_report_url": row.get("submitted_as_public_report_url") or None,
            "url": GENCC_TSV_URL,
        },
    }


def _clingen_record(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ProviderUnavailable(
            "clingen_gene_validity", "the file contains a row that is not an object"
        )
    gene = str(row.get("GENE SYMBOL") or "").strip().upper()
    classification = str(row.get("CLASSIFICATION") or "").strip()
    return {
        "source": "clingen_gene_validity",
        "genes": {gene} - {""},
        "gene": gene,
        "mondo_id": _exact_mondo_id(row.get("DISEASE ID (MONDO)")),
        "inheritance": _normalize_inheritance(row.get("MOI")),
        "inheritance_as_stated": row.get("MOI") or None,
        "classification": classification,
        "stance": _stance("", classification),
        "citation": {
            "gcep": row.get("GCEP") or None,
            "sop": row.get("SOP") or None,
            "hgnc_id": row.get("GENE ID (HGNC)") or None,
            "disease_label": row.get("DISEASE LABEL") or None,
            "classified_on": row.get("CLASSIFICATION DATE") or None,
            "url": row.get("ONLINE REPORT") or None,
        },
    }


def _default_gencc() -> dict[str, Any]:
    try:
        loaded = _load_gencc_export()
    except GenCCExportError as exc:
        # How the export could not be read, and whether to try again, travel
        # with the failure instead of being flattened into its message.
        raise ProviderUnavailable("gencc", str(exc), **exc.diagnostics()) from exc
    # Any failure here is an unreadable source, never a partial read.
    except Exception as exc:
        raise ProviderUnavailable("gencc", f"{type(exc).__name__}: {exc}") from exc
    rows = loaded["records"]
    if not rows or not {"gene_symbol", "disease_curie", "classification_title"} <= set(
        rows[0]
    ):
        raise ProviderUnavailable(
            "gencc",
            "the export has no usable submission rows",
            error_code=INVALID_RESPONSE,
            retryable=True,
        )
    provenance = dict(loaded["provenance"] or {})
    provenance["cached"] = loaded["cached"]
    # Where the export came from (a download, this process, the shared file);
    # a shared copy that could not be written; and a download that was not
    # offered to the shared cache at all. Said here, never raised.
    provenance["cache"] = loaded.get("cache")
    if loaded.get("cache_error"):
        provenance["cache_error"] = loaded["cache_error"]
    if loaded.get("cache_note"):
        provenance["cache_note"] = loaded["cache_note"]
    return {"rows": rows, "provenance": provenance}


_CLINGEN_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _default_clingen_gene_validity(gene: str) -> dict[str, Any]:
    """The ClinGen gene-validity adapter, read once per gene per hour.

    Only a successful read is cached: a failed download is retried on the next
    call instead of being replayed as an outage.
    """
    hit = _CLINGEN_CACHE.get(gene)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    tool = ClinGenTool(
        {
            "name": "ClinGen_search_gene_validity",
            "fields": {"operation": "search_gene_validity", "timeout": 60},
        }
    )
    response = tool.run({"gene": gene})
    if (
        not isinstance(response, dict)
        or response.get("status") != "success"
        or not isinstance(response.get("data"), list)
    ):
        detail = (
            response.get("error", "lookup failed")
            if isinstance(response, dict)
            else "lookup failed"
        )
        # ClinGenTool reports its failures in words. A timeout is the one it
        # names that is known to be worth another attempt; anything else is
        # its own error, and no retryability is claimed for it.
        timed_out = str(detail).startswith(_TIMEOUT_REPORT)
        raise ProviderUnavailable(
            "clingen_gene_validity",
            str(detail),
            error_code="timeout" if timed_out else PROVIDER_ERROR,
            retryable=True if timed_out else None,
        )
    curated_genes = response.get("curated_genes_in_file")
    if (
        isinstance(curated_genes, bool)
        or not isinstance(curated_genes, int)
        or curated_genes <= 0
    ):
        raise ProviderUnavailable(
            "clingen_gene_validity",
            "the validity file has no positive curated-gene total; the read is not usable",
            error_code=INVALID_RESPONSE,
            retryable=True,
        )
    expected_fields = {
        "GENE SYMBOL",
        "DISEASE ID (MONDO)",
        "MOI",
        "CLASSIFICATION",
    }
    if any(
        not isinstance(row, dict) or not expected_fields <= set(row)
        for row in response["data"]
    ):
        raise ProviderUnavailable(
            "clingen_gene_validity",
            "the validity rows lack expected fields",
            error_code=INVALID_RESPONSE,
            retryable=True,
        )
    result = {
        "rows": response["data"],
        "provenance": {
            "source": "ClinGen Gene-Disease Validity",
            "url": CLINGEN_GENE_VALIDITY_URL,
            "webpage": CLINGEN_GENE_VALIDITY_PAGE,
            "retrieved_at": _now(),
            "rows_returned": response.get("total"),
            "curated_genes_in_file": response.get("curated_genes_in_file"),
            "cached": False,
        },
    }
    if len(_CLINGEN_CACHE) >= 64:
        _CLINGEN_CACHE.clear()
    _CLINGEN_CACHE[gene] = (
        time.monotonic() + _ADAPTER_CACHE_TTL,
        dict(result, provenance=dict(result["provenance"], cached=True)),
    )
    return result


# --------------------------------------------------------------------------- #
# Request parsing
# --------------------------------------------------------------------------- #
def _mondo_format_message(text: str) -> str:
    accepted = (
        "Accepted exact forms: 'MONDO:0013946', 'MONDO_0013946', '0013946' or the "
        "purl.obolibrary.org/obo/MONDO_0013946 URI, exactly as ClinGen_resolve_cspec "
        "returns them in data.scene.mondo_id."
    )
    compact = re.sub(r"\s+", "", text).upper()
    if _MONDO_ID.search(compact) and not _MONDO_ID.fullmatch(compact):
        kind = "a composite display string that carries a MONDO id with other text"
    elif re.fullmatch(r"OMIM[:_ ]?[0-9]+", text.strip(), re.IGNORECASE):
        kind = (
            "an OMIM phenotype identifier. Resolve it to the exact MONDO id first "
            "(OLS_get_term_xrefs or Mondo_search_disease); this check does not map "
            "between ontologies"
        )
    elif any(character.isspace() for character in text.strip()):
        kind = "free text, not an identifier"
    else:
        kind = "not a MONDO identifier"
    return (
        f"mondo_id {text!r} is {kind}. This check matches exact MONDO identifiers "
        "only: it never matches a disease name, an abbreviation or a neighbouring "
        "term, and it does not extract an identifier from surrounding text. "
        f"{accepted}"
    )


def _scene(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise _error("arguments must be an object")
    unexpected = sorted(set(arguments) - set(_ARGUMENTS))
    if unexpected:
        hints = [
            f"'{name}' here is {_MISFILED_ARGUMENTS[name]}"
            for name in unexpected
            if name in _MISFILED_ARGUMENTS
        ]
        raise _error(
            "unexpected field(s): "
            + ", ".join(unexpected)
            + ". Only "
            + ", ".join(_ARGUMENTS)
            + " are accepted."
            + (" Names in this workflow: " + "; ".join(hints) + "." if hints else "")
        )
    gene = arguments.get("gene")
    if not isinstance(gene, str) or not gene.strip():
        raise _error("Missing required parameter: gene (an HGNC gene symbol)")
    gene = gene.strip().upper()
    refusal = _not_a_gene_symbol(gene)
    if refusal is not None:
        raise _error(refusal["error"])

    raw_mondo = arguments.get("mondo_id")
    if raw_mondo is None or (isinstance(raw_mondo, str) and not raw_mondo.strip()):
        raise _error(
            "Missing required parameter: mondo_id (the exact MONDO identifier of the disease)"
        )
    if not isinstance(raw_mondo, str):
        raise _error(f"mondo_id must be a string, got {raw_mondo!r}")
    mondo_id = _exact_mondo_id(raw_mondo)
    if mondo_id is None:
        raise _error(_mondo_format_message(raw_mondo.strip()))

    raw_inheritance = arguments.get("inheritance_id")
    if raw_inheritance is not None and not isinstance(raw_inheritance, str):
        raise _error(
            f"inheritance_id must be a string or null, got {raw_inheritance!r}"
        )
    inheritance = _normalize_inheritance(raw_inheritance)
    problem = None
    if inheritance is None:
        if raw_inheritance is not None and raw_inheritance.strip():
            if raw_inheritance.strip().casefold() in _UNSTATED_INHERITANCE:
                problem = "the request states the inheritance as unknown"
            else:
                problem = (
                    f"{raw_inheritance!r} is not a recognized inheritance form. Accepted: "
                    "an HP id (HP:0000006, HP:0000007, HP:0001417, HP:0001419, HP:0001423, "
                    "HP:0001427, HP:0001450, HP:0032113), AD/AR, or the mode's label such "
                    "as 'Autosomal dominant inheritance'"
                )
        else:
            problem = "the request supplies no inheritance"
    # The echoed id uses the resolver's own representation, so a receipt can be
    # compared field by field with data.scene of ClinGen_resolve_cspec.
    return {
        "gene": gene,
        "mondo_id": mondo_id,
        "inheritance_id": (_inheritance(raw_inheritance) if inheritance else None),
        "inheritance": inheritance,
        "inheritance_problem": problem,
    }


# --------------------------------------------------------------------------- #
# Decision
# --------------------------------------------------------------------------- #
def _public_record(
    record: dict[str, Any], inheritance: dict[str, str] | None
) -> dict[str, Any]:
    matches = None
    if inheritance is not None and record["inheritance"] is not None:
        matches = record["inheritance"]["key"] == inheritance["key"]
    return {
        "source": record["source"],
        "gene": record["gene"],
        "mondo_id": record["mondo_id"],
        "inheritance_id": (
            record["inheritance"]["id"] if record["inheritance"] is not None else None
        ),
        "inheritance_as_stated": record["inheritance_as_stated"],
        "inheritance_matches_request": matches,
        "classification": record["classification"],
        "stance": record["stance"],
        "citation": record["citation"],
    }


def _prioritize_exact_records(
    exact: list[dict[str, Any]], *groups: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Keep every decisive stance represented before filling the bounded receipt."""
    prioritized = [record for group in groups for record in group[:1]]
    prioritized.extend(record for group in groups for record in group[1:])
    selected = {id(record) for record in prioritized}
    prioritized.extend(record for record in exact if id(record) not in selected)
    return prioritized


def _short(record: dict[str, Any]) -> str:
    citation = record["citation"]
    who = (
        f"GenCC submission by {citation.get('submitter') or 'an unnamed submitter'}"
        if record["source"] == "gencc"
        else f"ClinGen {citation.get('gcep') or 'Gene Curation Expert Panel'} curation"
    )
    mode = (
        f"inheritance {record['inheritance']['label']} ({record['inheritance']['id']})"
        if record["inheritance"] is not None
        else "no inheritance stated"
    )
    return f"{who}: {record['classification'] or 'unclassified'}, {mode}"


def _listing(records: list[dict[str, Any]]) -> str:
    """Name a few records in one sentence and say how many are left unnamed."""
    shown = "; ".join(map(_short, records[:_LISTING_LIMIT]))
    rest = len(records) - _LISTING_LIMIT
    if rest > 0:
        shown += f"; and {rest} more record(s) not named here"
    return shown + "."


def _refutation_message(records: list[dict[str, Any]], scene: dict[str, Any]) -> str:
    return (
        f"A curated source explicitly refutes this exact scene ({scene['gene']}, "
        f"{scene['mondo_id']}, {scene['inheritance']['label']}): "
        + _listing(records)
        + " An explicit Refuted verdict on the exact gene, exact disease and requested "
        "inheritance is the adopted scene_refuted rule; do not classify on this scene "
        "until a reviewer has resolved it."
    )


def _no_relationship_reason(records: list[dict[str, Any]]) -> dict[str, str]:
    return _reason(
        "no_known_disease_relationship",
        "A record for the exact gene and exact disease is classified 'No Known "
        "Disease Relationship': "
        + _listing(records)
        + " That states no relationship is established. It is not a refutation, no "
        "adopted rule turns it into a conflict, and it does not confirm the scene.",
    )


def _unconfirmed_message(scene: dict[str, Any], reasons: list[dict[str, str]]) -> str:
    """The outcome and its reason codes; each reason is stated once, in `reasons`."""
    inheritance = (
        scene["inheritance"]["label"] if scene["inheritance"] else "inheritance unknown"
    )
    codes = "; ".join(reason["code"] for reason in reasons)
    return (
        f"The scene ({scene['gene']}, {scene['mondo_id']}, {inheritance}) is not "
        f"confirmed: {codes}. Each reason is stated in `reasons` and the records "
        "behind it are in `exact_scene_records`. An unverified scene is not in "
        "conflict."
    )


def _subtype_message(entry: dict[str, Any], scene: dict[str, Any]) -> str:
    names_gene = ", ".join(
        f"{item['source']} ({item['url']})"
        for item in entry["citations"]
        if item["relationship"] in _GENE_RELATIONSHIPS
    )
    name = entry["mondo_label"] + (
        f", {entry['abbreviation']}" if entry.get("abbreviation") else ""
    )
    return (
        f"The exact disease {entry['mondo_id']} ({name}) is a curated gene-defined "
        f"subtype whose gene is {entry['gene_symbol']} (HGNC id {entry.get('hgnc_id')}), "
        f"named by {names_gene}. The requested gene {scene['gene']} is not that gene. "
        "This statement is about this one exact MONDO term: it does not say that other "
        "terms of the disease family exclude the requested gene, it states no "
        "inheritance, and it is not a statement about ClinGen specifications. Genes are "
        "compared as exact current HGNC symbols: if the requested symbol is a former "
        "symbol or alias of the mapped gene, re-issue with the current symbol; otherwise "
        "confirm the intended gene or the intended MONDO disease and re-run this check."
    )


def _reason(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def _retry_advice(source: dict[str, Any]) -> str:
    """Whether, and when, a caller may ask for the same source again."""
    if source.get("retryable") is not True:
        return ""
    not_before = source.get("next_allowed_time")
    if not_before:
        return f" Retryable: ask again not before {not_before}."
    return " Retryable: asking again may succeed."


def _unavailable_reasons(
    sources: dict[str, Any], unavailable: list[str]
) -> list[dict[str, str]]:
    return [
        _reason(
            "provider_unavailable",
            f"{_SOURCE_LABEL[name]} could not be read "
            f"({sources[name].get('error')}). A provider failure is never evidence and "
            "never yields a conflict." + _retry_advice(sources[name]),
        )
        for name in unavailable
    ]


def _decide(
    scene: dict[str, Any],
    records: list[dict[str, Any]],
    sources: dict[str, Any],
    subtype_map: dict[str, Any],
) -> dict[str, Any]:
    gene, mondo_id = scene["gene"], scene["mondo_id"]
    inheritance = scene["inheritance"]

    exact = sorted(
        (
            record
            for record in records
            if gene in record["genes"] and record["mondo_id"] == mondo_id
        ),
        key=_rank,
    )

    def with_stance(stance: str, pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [record for record in pool if record["stance"] == stance]

    triple = [
        record
        for record in exact
        if inheritance is not None
        and record["inheritance"] is not None
        and record["inheritance"]["key"] == inheritance["key"]
    ]
    entry = next(
        (item for item in subtype_map["entries"] if item["mondo_id"] == mondo_id), None
    )
    subtype_mismatch = entry is not None and entry["gene_symbol"] != gene
    gene_entries = [
        item
        for item in subtype_map["entries"]
        if item["gene_symbol"] == gene and item["mondo_id"] != mondo_id
    ]
    other_gene = sorted(
        (
            record
            for record in records
            if record["source"] == "gencc"
            and record["mondo_id"] == mondo_id
            and gene not in record["genes"]
        ),
        key=_rank,
    )
    unavailable = sorted(
        name for name, detail in sources.items() if detail.get("status") != "ok"
    )

    receipt: dict[str, Any] = {
        "status": "unverified",
        "scene": {
            "gene": gene,
            "mondo_id": mondo_id,
            "inheritance_id": scene["inheritance_id"],
        },
        "rule": None,
        "reasons": [],
        "exact_scene_records": [
            _public_record(record, inheritance)
            for record in exact[:_EXACT_RECORD_LIMIT]
        ],
        "exact_scene_total": len(exact),
        "curated_subtype": (
            dict(_entry_public(entry), gene_matches_request=not subtype_mismatch)
            if entry is not None
            else None
        ),
        "requested_gene_entries": [_entry_public(item) for item in gene_entries],
        "other_gene": {
            "source": "gencc",
            "total": len(other_gene),
            "genes": sorted({record["gene"] for record in other_gene})[:25],
            "records": [
                _public_record(record, inheritance)
                for record in other_gene[:_OTHER_GENE_LIMIT]
            ],
            "note": (
                "Records of the same exact disease under other genes. They are disclosed "
                "for context and never decide the status by themselves."
            ),
        },
        "sources": sources,
        "notes": [],
    }

    # ---- The two adopted conflict rules --------------------------------- #
    if inheritance is not None:
        refuting = with_stance("refutes", triple)
        support = with_stance("supports", triple)
        if refuting:
            receipt.update(
                status="conflict",
                rule="scene_refuted",
                # Carried verbatim into blocking_issues by the workflow: it names
                # its source and rule so a reviewer can trace the pause.
                message=f"{TOOL_NAME} [scene_refuted]: "
                + _refutation_message(refuting, scene),
                reasons=[
                    _reason(
                        "scene_refuted",
                        "A record for the exact gene, exact MONDO disease and requested "
                        "inheritance carries an explicit Refuted verdict.",
                    )
                ],
            )
            receipt["exact_scene_records"] = [
                _public_record(record, inheritance)
                for record in _prioritize_exact_records(exact, refuting, support)[
                    :_EXACT_RECORD_LIMIT
                ]
            ]
            if support:
                receipt["notes"].append(
                    f"{len(support)} exact-scene record(s) support the scene and "
                    "disagree with the refutation. Both sides are listed in "
                    "exact_scene_records for the reviewer."
                )
            return receipt
        if subtype_mismatch:
            receipt.update(
                status="conflict",
                rule="curated_subtype_gene_mismatch",
                message=f"{TOOL_NAME} [curated_subtype_gene_mismatch]: "
                + _subtype_message(entry, scene),
                reasons=[
                    _reason(
                        "curated_subtype_gene_mismatch",
                        f"The exact MONDO disease is a curated gene-defined subtype that "
                        f"names {entry['gene_symbol']}; the requested gene is {gene}.",
                    )
                ],
            )
            if support:
                receipt["notes"].append(
                    f"{len(support)} validity record(s) for the requested scene support "
                    "it and disagree with the curated map. The conflict stands for "
                    "review; supporting records are in exact_scene_records and the "
                    "mapping and its citations are in curated_subtype."
                )
            return receipt

    reasons: list[dict[str, str]] = []
    if inheritance is None:
        # No inheritance, no rule: an unknown inheritance cannot conflict.
        reasons.append(
            _reason(
                "inheritance_unknown",
                (scene["inheritance_problem"] or "the request supplies no inheritance")
                + ". A scene with an unknown inheritance can be neither confirmed nor "
                "in conflict; no conflict rule is applied.",
            )
        )
        pending: list[dict[str, str]] = []
        if subtype_mismatch:
            pending.append(
                {
                    "rule": "curated_subtype_gene_mismatch",
                    "message": "Not a conflict on this call: the request states no "
                    "inheritance. With an inheritance stated, this rule would apply: "
                    + _subtype_message(entry, scene),
                }
            )
        unstated_refutations = with_stance("refutes", exact)
        if unstated_refutations:
            pending.append(
                {
                    "rule": "scene_refuted",
                    "message": "Not a conflict on this call: the request states no "
                    "inheritance. A record carries an explicit Refuted verdict for the "
                    "gene with the exact disease; the rule would apply only if an "
                    "inheritance is stated and the record states the same one: "
                    + _listing(unstated_refutations),
                }
            )
        receipt["pending_conflicts"] = pending
        receipt["notes"].append(
            "Re-run with data.scene.inheritance_id of the ClinGen_resolve_cspec receipt "
            "to apply the conflict rules."
        )
        receipt["reasons"] = reasons + _unavailable_reasons(sources, unavailable)
        receipt["message"] = _unconfirmed_message(scene, receipt["reasons"])
        return receipt

    support = with_stance("supports", triple)
    weak = with_stance("weak", triple)
    disputed = with_stance("disputed", triple)
    unclassified = with_stance("unclassified", triple)
    # Statements against the gene with the exact disease that no adopted rule
    # turns into a conflict. A dispute or refutation whose own inheritance is
    # unstated cannot be excluded from the requested triple. "No Known Disease
    # Relationship" is neither: it states no established relationship.
    unstated_contested = [
        record
        for record in exact
        if record["inheritance"] is None and record["stance"] in ("refutes", "disputed")
    ]
    contested = disputed + unstated_contested
    no_relationship = with_stance("no_relationship", exact)
    unsettled = bool(contested or no_relationship or unavailable)

    if support:
        # Supported by what was read: still unverified when a source is missing
        # or a record against the scene is left behind.
        if contested:
            reasons.append(
                _reason(
                    "source_disagreement",
                    "Evidence about the exact scene is contradictory and no adopted "
                    "conflict rule settles it: " + _listing(contested),
                )
            )
        if no_relationship:
            reasons.append(_no_relationship_reason(no_relationship))
        if not unsettled:
            receipt["status"] = "consistent"
        else:
            receipt["notes"].append(
                "Exact-scene records that support the scene: " + _listing(support)
            )
        if weak:
            receipt["notes"].append(
                "Weaker classifications of the same scene are also recorded: "
                + _listing(weak)
            )
        if unclassified:
            receipt["notes"].append(
                "Records whose classification is not a ClinGen-framework validity "
                "strength are disclosed and count neither for nor against the scene: "
                + _listing(unclassified)
            )
    elif not exact:
        reasons.append(
            _reason(
                "no_exact_scene_record",
                f"No gene-disease validity record names {gene} with the exact disease "
                f"{mondo_id} in the sources that were read. That is an absence of "
                "curation, not a conflict.",
            )
        )
        if other_gene:
            reasons.append(
                _reason(
                    "alternative_gene_only",
                    f"{len(other_gene)} GenCC record(s) name {mondo_id} under other "
                    "genes. A record under another gene never yields a conflict by "
                    "itself.",
                )
            )
        if entry is not None and not subtype_mismatch:
            receipt["notes"].append(
                "The curated subtype map names the requested gene for this exact disease "
                "(see curated_subtype); the map never establishes a scene."
            )
    else:
        best = exact[0]
        if contested:
            reasons.append(
                _reason(
                    "source_disagreement",
                    "Evidence about the exact scene is contradictory and no adopted "
                    "conflict rule settles it: " + _listing(contested),
                )
            )
        if no_relationship:
            reasons.append(_no_relationship_reason(no_relationship))
        if not triple:
            stated_records = [
                record for record in exact if record["inheritance"] is not None
            ]
            stated = sorted(
                {record["inheritance"]["label"] for record in stated_records}
            )
            unstated = len(exact) - len(stated_records)
            if stated:
                reasons.append(
                    _reason(
                        "inheritance_mismatch",
                        f"Records for {gene} with {mondo_id} state "
                        f"{', '.join(stated)}, not {inheritance['label']}"
                        + (
                            f"; {unstated} of them state no inheritance"
                            if unstated
                            else ""
                        )
                        + ". An inheritance that differs is not a conflict; confirm the "
                        "inheritance from the sources before classifying.",
                    )
                )
            else:
                reasons.append(
                    _reason(
                        "inheritance_not_stated",
                        f"Records for {gene} with {mondo_id} state no inheritance, so "
                        f"{inheritance['label']} is not established by them.",
                    )
                )
        else:
            # Disputed and no-relationship records are already named by their
            # own reasons; each record is named once.
            reasons.append(
                _reason(
                    "inheritance_not_established",
                    f"No Definitive, Strong or Moderate record confirms "
                    f"{inheritance['label']} for {gene} with {mondo_id}"
                    + (
                        ": " + _listing(weak + unclassified)
                        if weak or unclassified
                        else ""
                    )
                    + ".",
                )
            )
        # A supporting classification under another inheritance is already
        # explained by the inheritance reason; it is not a weak classification.
        if best["stance"] != "supports":
            reasons.append(
                _reason(
                    "limited_validity_classification"
                    if best["stance"] == "weak"
                    else "inconclusive_validity_classification",
                    f"The best validity classification of {gene} with {mondo_id} is "
                    f"'{best['classification']}'. Only Definitive, Strong or Moderate "
                    "establishes the pair.",
                )
            )
    receipt["reasons"] = reasons + _unavailable_reasons(sources, unavailable)
    if contested or no_relationship:
        receipt["exact_scene_records"] = [
            _public_record(record, inheritance)
            for record in _prioritize_exact_records(
                exact, contested, no_relationship, support
            )[:_EXACT_RECORD_LIMIT]
        ]
    if receipt["status"] == "consistent":
        receipt["message"] = (
            f"{len(support)} curated validity record(s) support the exact scene "
            f"({gene}, {mondo_id}, {inheritance['label']}) with no contested record: "
            + _listing(support)
            + " This is a gene-disease-inheritance check only: it is not a "
            "specification lookup and not a variant classification."
        )
    else:
        receipt["message"] = _unconfirmed_message(scene, receipt["reasons"])
    return receipt


def _provider_deadline(name: str) -> float:
    """Seconds the check waits for ``name`` before reporting it unread."""
    default = GENCC_DEADLINE_SECONDS if name == "gencc" else CLINGEN_DEADLINE_SECONDS
    raw = (os.environ.get(SCENE_DEADLINE_ENV) or "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
        if math.isfinite(value):
            return min(
                max(value, SCENE_DEADLINE_MIN_SECONDS), SCENE_DEADLINE_MAX_SECONDS
            )
    return default


class _ProviderRead:
    """One source's read, running on its own thread.

    The check waits for it only until its deadline. Python cannot stop a
    thread, so a read still running then is left to finish: what it fetches
    late still fills the caches a later call reads, and it never delays this
    one. Its duration is its own, measured where it runs, not the wall time of
    the whole check.
    """

    def __init__(self, name: str, fetch: Callable[[], Any], limit: float):
        self.name = name
        self.limit = limit
        self.started_at = time.monotonic()
        self.finished_at: float | None = None
        self._done = threading.Event()
        self._value: Any = None
        self._error: BaseException | None = None
        threading.Thread(
            target=self._run,
            args=(fetch,),
            name=f"acmg-scene-read-{name}",
            daemon=True,
        ).start()

    def _run(self, fetch: Callable[[], Any]) -> None:
        try:
            self._value = fetch()
        except BaseException as error:  # noqa: BLE001 - handed to the caller below
            self._error = error
        finally:
            self.finished_at = time.monotonic()
            self._done.set()

    def result(self) -> Any:
        """What the read returned; raises what it raised, or that it was too slow."""
        if not self._done.wait(
            max(0.0, self.limit - (time.monotonic() - self.started_at))
        ):
            raise ProviderUnavailable(
                self.name,
                f"no result within the {self.limit:g} s scene deadline; the read was "
                "abandoned and is still running in the background",
                error_code=DEADLINE_EXCEEDED,
                retryable=True,
            )
        if self._error is not None:
            raise self._error
        return self._value

    def elapsed_seconds(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        elapsed = round(max(0.0, end - self.started_at), 3)
        # A read that missed its deadline took at least that long.
        return max(elapsed, self.limit) if self.finished_at is None else elapsed


def check_gene_disease_scene(
    arguments: dict[str, Any],
    *,
    gencc: Callable[[], dict[str, Any]] | None = None,
    clingen_gene_validity: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check one gene / exact MONDO disease / inheritance scene.

    ``gencc`` and ``clingen_gene_validity`` replace the two live adapters for
    offline tests; each returns ``{"rows": [...], "provenance": {...}}`` or raises
    :class:`ProviderUnavailable`. A provider that fails is reported as unread and
    never supplies evidence. A provider still unread at its deadline is reported
    the same way, as ``deadline_exceeded``.
    """
    scene = _scene(arguments)
    subtype_map = _subtype_map()
    sources: dict[str, Any] = {
        "curated_subtype_mapping": dict(subtype_map["provenance"])
    }
    records: list[dict[str, Any]] = []
    # The names are looked up when the adapter runs, so a test can replace either
    # module-level default. The ClinGen adapter is gene-scoped and takes the gene.
    adapters = (
        ("gencc", lambda: (gencc or _default_gencc)(), _gencc_record),
        (
            "clingen_gene_validity",
            lambda: (clingen_gene_validity or _default_clingen_gene_validity)(
                scene["gene"]
            ),
            _clingen_record,
        ),
    )
    # Both reads start together, so neither waits for the other and a slow one
    # costs only its own deadline. They are collected in a fixed order so the
    # receipt does not depend on which answered first.
    reads = [
        (name, to_record, _ProviderRead(name, fetch, _provider_deadline(name)))
        for name, fetch, to_record in adapters
    ]
    for name, to_record, read in reads:
        try:
            loaded = read.result()
            rows = loaded["rows"]
            if not isinstance(rows, list):
                raise ProviderUnavailable(name, "the source returned no row list")
            # A row that cannot be read fails the whole source: records from a
            # half-read file are never mixed into the decision.
            relevant = [
                record
                for record in map(to_record, rows)
                if record["mondo_id"] is not None
                and (
                    scene["gene"] in record["genes"]
                    or record["mondo_id"] == scene["mondo_id"]
                )
            ]
            records.extend(relevant)
            sources[name] = dict(loaded.get("provenance") or {}, status="ok")
        except ProviderUnavailable as exc:
            sources[name] = {
                "status": "unavailable",
                "error": str(exc).split(": ", 1)[1],
                **exc.diagnostics(),
            }
        except Exception as exc:  # noqa: BLE001 - an unreadable source is not evidence
            sources[name] = {
                "status": "unavailable",
                "error": f"{type(exc).__name__}: {exc}",
            }
        # Each source states its own time and its own deadline, read or not.
        sources[name]["elapsed_seconds"] = read.elapsed_seconds()
        sources[name]["deadline_seconds"] = read.limit
    return _decide(scene, records, sources, subtype_map)
