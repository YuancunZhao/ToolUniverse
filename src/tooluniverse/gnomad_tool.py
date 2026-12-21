"""
gnomAD GraphQL API Tool

This tool provides access to the gnomAD (Genome Aggregation Database) for
population genetics data, variant frequencies, and gene constraint metrics
using GraphQL.
"""

import hashlib
import json
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from .base_tool import BaseTool
from .frequency_evidence import (
    generic_observation_problem,
    load_frequency_observation,
    store_frequency_observation,
)
from .lookup_reliability import (
    DEFAULT_BACKOFF_SCHEDULE,
    DEFAULT_RETRY_BUDGET_SECONDS,
    DEFAULT_SELF_TEST_TTL_SECONDS,
    LOOKUP_STATUS_FOUND,
    LOOKUP_STATUS_INVALID_QUERY,
    LOOKUP_STATUS_NOT_FOUND,
    LOOKUP_STATUS_RATE_LIMITED,
    LOOKUP_STATUS_SERVICE_ERROR,
    PositiveControlCache,
    execute_with_retry,
    parse_retry_after,
)
from .tool_registry import register_tool


# --- Dataset provenance ------------------------------------------------------
#
# Every gnomAD response echoes the dataset that actually answered and the
# assembly its coordinates are in, because neither was previously recoverable
# from the payload. Two facts make that dangerous rather than merely untidy:
#
# 1. The defaults in this family deliberately differ. `gnomad_get_variant`,
#    `gnomad_search_variants` and `gnomad_get_region` default to `gnomad_r3`,
#    while `gnomad_get_variant_populations` and `gnomad_get_constraint` default
#    to `gnomad_r4`. Sibling calls on the same variant therefore disagree by
#    design, and nothing in the response said which callset produced which
#    number.
# 2. gnomAD v3 is a genomes-only callset -- it has no exome component at all --
#    so under the r3 default `exome` is structurally null for *every* variant,
#    which is indistinguishable from "not observed in exomes". On GJB2 c.35delG
#    (13-20189546-AC-A) that silently hid the 10,423 exome allele observations
#    out of 1,461,600 alleles that `gnomad_r4` reports. ExAC is the mirror
#    image: exomes only, `genome` always null.
#
# Verified live against the API's own `variant.reference_genome` field and the
# per-dataset allele numbers for 13-20189546-AC-A (GRCh38) and
# 13-20763685-AC-A (GRCh37):
#   gnomad_r4, gnomad_r4_non_ukb       GRCh38  genome an=151882, exome an=1461600
#   gnomad_r3 + its five subsets       GRCh38  genome an=151764, exome null
#   gnomad_r2_1 + its four subsets     GRCh37  genome an=31334,  exome an=249362
#   exac                               GRCh37  genome null,      exome an=121352
# Structural-variant callsets follow the same version-to-assembly rule and have
# no exome/genome split at all, hence `None` rather than an empty tuple.
#
# Matched by prefix so subsets released later resolve without a code change.
_DATASET_FAMILIES = (
    # (dataset id prefix, reference assembly, callsets the dataset contains).
    # `None` means the callset has no exome/genome split at all (SV callsets).
    ("gnomad_sv_r2_1", "GRCh37", None),
    ("gnomad_sv_r4", "GRCh38", None),
    ("gnomad_r2_1", "GRCh37", ("genome", "exome")),
    ("gnomad_r3", "GRCh38", ("genome",)),
    ("gnomad_r4", "GRCh38", ("genome", "exome")),
    ("exac", "GRCh37", ("exome",)),
)

_DEFAULT_ASSEMBLY = "GRCh38"

# Where to send a caller for the callset the selected dataset does not carry.
_CALLSET_ALTERNATIVES = {
    "exome": "dataset='gnomad_r4' (GRCh38) or dataset='gnomad_r2_1' (GRCh37)",
    "genome": "dataset='gnomad_r4' or dataset='gnomad_r3' (GRCh38)",
}


def _known_family(
    dataset: Optional[str],
) -> Optional[Tuple[str, Optional[Tuple[str, ...]]]]:
    """Return (reference assembly, callsets carried) for a dataset in a known family.

    ``None`` when the id matches no family at all, which is the one case where
    nothing can be said about the dataset from this module's own knowledge.
    """
    key = (dataset or "").lower()
    for prefix, assembly, callsets in _DATASET_FAMILIES:
        if key.startswith(prefix):
            return assembly, callsets
    return None


def _dataset_family(dataset: Optional[str]) -> Tuple[str, Optional[Tuple[str, ...]]]:
    """Return (reference assembly, callsets carried) for a gnomAD dataset id."""
    return _known_family(dataset) or (_DEFAULT_ASSEMBLY, None)


def resolve_dataset_assembly(dataset: Optional[str]) -> str:
    """Map a gnomAD dataset id to the reference assembly it is built on."""
    return _dataset_family(dataset)[0]


# Every value of gnomAD's `DatasetId` enum as the API served it on 2026-12-07
# (schema introspection). It is the list the `gnomad_get_variant` catalog entry
# gives as allowed values, and the request-provenance tests hold the two
# together. A spelling absent from it -- a typo, another case, an id that
# belongs to a neighbouring family such as gnomad_sv_r4 -- is one gnomAD
# rejects, and nothing is said about it on the strength of its prefix.
GNOMAD_DATASET_IDS = frozenset(
    {
        "gnomad_r4",
        "gnomad_r4_non_ukb",
        "gnomad_r3",
        "gnomad_r3_controls_and_biobanks",
        "gnomad_r3_non_cancer",
        "gnomad_r3_non_neuro",
        "gnomad_r3_non_topmed",
        "gnomad_r3_non_v2",
        "gnomad_r2_1",
        "gnomad_r2_1_controls",
        "gnomad_r2_1_non_neuro",
        "gnomad_r2_1_non_cancer",
        "gnomad_r2_1_non_topmed",
        "exac",
    }
)


def request_bound_assembly(dataset: Optional[str]) -> Optional[str]:
    """The assembly a dataset id binds a request to, or None if that is unknown.

    Unlike :func:`resolve_dataset_assembly` this never falls back to the
    GRCh38 default and never infers from a family prefix: the id has to be one
    gnomAD is known to serve, exactly as spelled, or the answer is None. The
    result is a statement about the *request* -- the frame the dataset's ids
    are looked up in -- and not an assertion about any data, so a dataset this
    module does not know is reported as unknown rather than as GRCh38. It is
    never read off a coordinate.
    """
    if not isinstance(dataset, str) or dataset not in GNOMAD_DATASET_IDS:
        return None
    return _known_family(dataset)[0]


def _reports_null(payload: Any, key: str) -> bool:
    """True when the payload sets `key` to null, at the root or one node down.

    gnomAD nests the record under its query field (``{"variant": {...}}``), so a
    single extra level is all that is ever needed.
    """
    if not isinstance(payload, dict):
        return False
    nodes = [payload, *(v for v in payload.values() if isinstance(v, dict))]
    return any(key in node and node[key] is None for node in nodes)


def _missing_callset_note(dataset: Optional[str], payload: Any) -> Optional[str]:
    """Explain a null callset that is structural rather than an observation.

    Only the single-component callsets can reach a note: v3 carries genomes and
    ExAC carries exomes, while v2.1 and v4 carry both and so never have a
    structurally absent one.
    """
    callsets = _dataset_family(dataset)[1]
    if not callsets:
        return None
    absent = next((k for k in _CALLSET_ALTERNATIVES if k not in callsets), None)
    if absent is None or not _reports_null(payload, absent):
        return None
    return (
        f"Dataset '{dataset}' is a {callsets[0]}-only callset with no {absent} "
        f"component, so `{absent}` is null for every variant in it. That means "
        f"'not present in this callset', NOT 'not observed'. For {absent} allele "
        f"counts query {_CALLSET_ALTERNATIVES[absent]}."
    )


_CONSTRAINT_KEYS = (
    "gnomad_constraint",
    "exac_constraint",
    "mitochondrial_constraint",
)


def _note_absent_constraints(result: Dict[str, Any]) -> None:
    """Say plainly when gnomAD scored a gene under none of its constraint keys.

    gnomAD scores mtDNA genes under `mitochondrial_constraint`, never under
    `gnomad_constraint`/`exac_constraint`, which the query used to ask for
    alone. MT-ND4 came back `success` with both nuclear blocks null -- read as
    "unconstrained" when gnomAD in fact scores it at oe_lof_upper 0.022, among
    the most LoF-intolerant genes there are. Now that all three are requested,
    an all-null answer is a real absence, so name it as one rather than
    leaving nulls to be misread.
    """
    gene = (result.get("data") or {}).get("gene")
    if not isinstance(gene, dict):
        return
    if any(gene.get(key) for key in _CONSTRAINT_KEYS):
        return
    result["note"] = (
        f"gnomAD returned no constraint metrics for {result.get('gene_symbol')} "
        f"under any of {', '.join(_CONSTRAINT_KEYS)}. This means gnomAD has not "
        f"scored the gene, not that the gene is unconstrained."
    )


def describe_dataset(
    dataset: Optional[str], payload: Any = None, assembly: Optional[str] = None
) -> Dict[str, Any]:
    """Build the provenance block echoed on every dataset-backed response.

    Always reports `dataset` and `reference_genome` -- including when the caller
    omitted `dataset` and silently received the tool's default -- plus a
    `dataset_note` whenever the payload's null callset is a property of the
    callset rather than of the variant.

    `assembly` is the reference genome the query actually sent, for the queries
    that carry one of their own (gnomad_get_region does). It wins over the
    lookup table: reporting an inference in preference to the value that was
    transmitted is the very thing this disclosure exists to prevent. gnomAD
    rejects a mismatched pair with HTTP 500 (confirmed live: dataset=gnomad_r2_1
    with reference_genome=GRCh38, and gnomad_r3 with GRCh37, both 500 while the
    matching pairs succeed), so the two agree on every response that gets here.
    """
    block: Dict[str, Any] = {
        "dataset": dataset,
        "reference_genome": assembly or resolve_dataset_assembly(dataset),
    }
    note = _missing_callset_note(dataset, payload)
    if note:
        block["dataset_note"] = note
    return block


def payload_reference_genome(payload: Any) -> Optional[str]:
    """Return gnomAD's own `reference_genome`, if the payload carries one.

    The dataset-scoped queries infer the assembly from the callset id, but the
    feature queries have no dataset at all -- they take a `reference_genome`
    argument directly. For those, the assembly does not have to be inferred or
    hard-coded: the API states it itself. Introspecting the live schema
    (``{__type(name: "Gene"){fields{name}}}``) shows `reference_genome` as the
    first field of both `Gene` and `Transcript`, so the query asks for it and
    this reads it back. `GeneSearchResult` exposes only `ensembl_id`,
    `ensembl_version` and `symbol`, so a gene search has to fall back to the
    value the request transmitted -- still the value in play, not a guess.

    gnomAD nests each record under its query field (``{"gene": {...}}``), so one
    level down is all that is ever needed.
    """
    if not isinstance(payload, dict):
        return None
    for node in payload.values():
        if isinstance(node, dict) and isinstance(node.get("reference_genome"), str):
            return node["reference_genome"]
    return None


# --- Rate limits and transient failures ---------------------------------------
#
# gnomAD's browser API answers a burst of requests with HTTP 429, an HTML body
# and no Retry-After (observed live 2026-11-30; the same query returned 200 a
# moment later). Before this block existed every gnomAD tool made one attempt
# and reported "gnomAD API returned HTTP 429". That is a safe unknown, but it
# is also an unhelpful one: the caller cannot tell a transient rate limit from
# a rejected query, and nothing retried. The retry is bounded (five attempts for populations)
# and every outcome names what happened, so a rate limit can never be mistaken
# for "no variant" or "no data".
# Legacy retry constants kept at their previous values because
# `gnomad_regional_missense_constraint.py` imports them directly.
GNOMAD_MAX_ATTEMPTS = 3
GNOMAD_BACKOFF_SECONDS = 0.5
GNOMAD_MAX_RETRY_AFTER_SECONDS = 30.0

# New bounded 429 / transient retry policy for gnomAD GraphQL lookups:
# 2/4/8/16 s exponential backoff + jitter (5 attempts, >= 30 s wait without
# Retry-After) within a 90 s total retry budget.
GNOMAD_BACKOFF_SCHEDULE: Tuple[float, ...] = DEFAULT_BACKOFF_SCHEDULE
GNOMAD_GRAPHQL_MAX_ATTEMPTS = len(GNOMAD_BACKOFF_SCHEDULE) + 1
GNOMAD_RETRY_BUDGET_SECONDS = DEFAULT_RETRY_BUDGET_SECONDS
GNOMAD_RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_TRANSIENT_EXCEPTIONS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
)
_NOT_FOUND_MESSAGE = "Variant not found"

# Verified positive-control variants per reference assembly for first-use
# self-testing. A negative (`not_found`) is never reported unless the positive
# control for the active (endpoint, dataset, assembly) has passed within TTL.
GNOMAD_POSITIVE_CONTROLS: Dict[str, Dict[str, str]] = {
    "GRCh38": {
        "variant_id": "1-169549811-C-T",
        "rsid": "rs6025",
    },
    "GRCh37": {
        "variant_id": "1-169519049-T-C",
        "rsid": "rs6025",
    },
}

GNOMAD_SELF_TEST_CACHE = PositiveControlCache(ttl_seconds=DEFAULT_SELF_TEST_TTL_SECONDS)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _monotonic() -> float:
    return time.monotonic()


class gnomADGraphQLTool(BaseTool):
    """Base class for gnomAD GraphQL API tools."""

    def __init__(self, tool_config):
        super().__init__(tool_config)
        self.endpoint_url = "https://gnomad.broadinstitute.org/api"
        # Prefer JSON-driven query definitions. Support both legacy top-level
        # `query_schema` and `fields.query_schema`.
        fields_cfg = tool_config.get("fields", {})
        if not isinstance(fields_cfg, dict):  # pragma: no cover - defensive
            fields_cfg = {}
        self.query_schema = tool_config.get("query_schema") or fields_cfg.get(
            "query_schema", ""
        )
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "ToolUniverse/1.0",
            }
        )
        self.timeout = 30
        self.max_attempts = GNOMAD_MAX_ATTEMPTS
        self.retry_budget_seconds = GNOMAD_RETRY_BUDGET_SECONDS

    def _post(self, payload, use_retry=False):
        return self.session.post(self.endpoint_url, json=payload, timeout=self.timeout)

    def _send(self, payload, use_retry=False):
        """POST once, retrying rate limits and transient failures within a budget.

        Returns ``(response, retry)`` on any HTTP status. When the attempts or
        budget run out on a connection error or timeout the exception is
        returned in place of the response, so the caller reports a transport
        failure rather than an empty answer. ``use_retry`` is accepted for
        backwards compatibility: the bounded policy now applies to every call.
        """
        return execute_with_retry(
            lambda: self._post(payload, use_retry=use_retry),
            retry_statuses=GNOMAD_RETRY_STATUSES,
            transient_exceptions=_TRANSIENT_EXCEPTIONS,
            backoff_schedule=GNOMAD_BACKOFF_SCHEDULE,
            max_attempts=self.max_attempts,
            budget_seconds=self.retry_budget_seconds,
            sleep_fn=lambda seconds: time.sleep(seconds),
            monotonic_fn=lambda: _monotonic(),
            utcnow_fn=lambda: _utcnow(),
        )

    @staticmethod
    def _error(
        message,
        *,
        url,
        status_code,
        detail=None,
        error_code,
        retryable=False,
        retry=None,
    ):
        error: Dict[str, Any] = {
            "status": "error",
            "error": message,
            "url": url,
            "status_code": status_code,
            "detail": detail,
            "data": None,
            "error_code": error_code,
            "retryable": retryable,
        }
        if retry is not None:
            error["retry"] = retry
        return error

    def _parse(self, response, retry, retried):
        """Turn one HTTP response into the tool envelope, never an empty success."""
        status_code = getattr(response, "status_code", None)
        url = getattr(response, "url", self.endpoint_url)
        try:
            response.raise_for_status()
            result = response.json()
        except requests.exceptions.HTTPError as e:
            resp = getattr(e, "response", None)
            code = getattr(resp, "status_code", None)
            if code == 429:
                error_code = "rate_limited"
            elif code in GNOMAD_RETRY_STATUSES:
                error_code = "upstream_unavailable"
            else:
                error_code = "http_error"
            return self._error(
                f"gnomAD API returned HTTP {code}",
                url=getattr(resp, "url", self.endpoint_url),
                status_code=code,
                detail=(getattr(resp, "text", "") or "")[:500] or None,
                error_code=error_code,
                retryable=code in GNOMAD_RETRY_STATUSES,
                retry=retry if retried else None,
            )
        except (requests.exceptions.RequestException, ValueError) as e:
            # A non-JSON body (an HTML error page served with 200, a truncated
            # response) is not an empty answer; it is a response we could not
            # read, and is reported as such.
            return self._error(
                f"gnomAD GraphQL request failed: {str(e)}",
                url=url,
                status_code=status_code,
                error_code="invalid_response",
                retry=retry if retried else None,
            )

        # GraphQL errors are returned with HTTP 200; surface them to users.
        # Only an unambiguous single "Variant not found" with no variant data
        # qualifies as `not_found`; mixed GraphQL errors + partial data or
        # multiple errors are always `graphql_error`.
        errors = result.get("errors") if isinstance(result, dict) else None
        if errors:
            first = errors[0] if isinstance(errors, list) and errors else None
            msg = first.get("message") if isinstance(first, dict) else None
            msg = msg or "gnomAD GraphQL query returned errors"
            raw_data = result.get("data") if isinstance(result, dict) else None
            has_non_null_data = isinstance(raw_data, dict) and any(
                v is not None for v in raw_data.values()
            )
            is_explicit_not_found = (
                status_code == 200
                and isinstance(errors, list)
                and len(errors) == 1
                and msg == _NOT_FOUND_MESSAGE
                and not has_non_null_data
            )
            return self._error(
                msg,
                url=url,
                status_code=status_code,
                detail=errors[:3],
                error_code="not_found" if is_explicit_not_found else "graphql_error",
                retry=retry if retried else None,
            )

        data = result.get("data") if isinstance(result, dict) else None
        if not data or not isinstance(data, dict) or all(not v for v in data.values()):
            return self._error(
                "No data returned from gnomAD API",
                url=url,
                status_code=status_code,
                error_code="empty_response",
                retry=retry if retried else None,
            )

        success: Dict[str, Any] = {
            "status": "success",
            "data": data,
            "url": url,
        }
        if retried:
            success["retry"] = retry
        return success

    def run(
        self,
        arguments: Dict[str, Any],
        query_schema=None,
        use_retry=False,
    ) -> Dict[str, Any]:
        """Execute GraphQL query with given arguments."""
        payload = {"query": query_schema or self.query_schema, "variables": arguments}
        response, retry = self._send(payload, use_retry=use_retry)
        retried = retry["attempts"] > 1 or bool(retry.get("budget_exceeded"))

        if isinstance(response, BaseException):
            transient = isinstance(response, _TRANSIENT_EXCEPTIONS)
            return self._error(
                f"gnomAD GraphQL request failed: {str(response)}",
                url=self.endpoint_url,
                status_code=None,
                error_code="transport_error",
                retryable=transient,
                retry=retry if retried else None,
            )
        try:
            return self._parse(response, retry, retried)
        except Exception as e:  # noqa: BLE001 - the envelope is the contract
            return self._error(
                f"gnomAD GraphQL request failed: {str(e)}",
                url=self.endpoint_url,
                status_code=None,
                error_code="internal_error",
                retry=retry if retried else None,
            )


# --- Request provenance -------------------------------------------------------
#
# `gnomad_get_variant` answers a bare "Variant not found" whether the allele is
# absent from the dataset that was asked for or the id simply does not exist in
# that dataset's assembly, and its failure receipt used to name neither the
# dataset nor the assembly the lookup was evaluated in. Verified live
# 2026-12-07: 13-20189546-AC-A (a GRCh38 id) is found in gnomad_r4 and "not
# found" in gnomad_r2_1, and 13-20763685-AC-A (its GRCh37 id) is the mirror
# image. A miss read without its frame turns a cross-build lookup into a false
# "absent from gnomAD".
#
# A tool opts in through its catalog with
# ``fields.request_provenance = "variant_dataset"``. Every other tool on this
# class keeps its exact previous behaviour. For an opted-in tool, both the
# success and the failure receipt carry a top-level `query` block stating the
# request as it was normalised and sent:
#
#   variant_id      the id as sent (whitespace-stripped)
#   dataset         the dataset as sent, including when it is the tool default
#   reference_genome the assembly that dataset binds the request to -- a
#                   property of the REQUEST, never an assertion about the
#                   data, and null unless the dataset is one of the DatasetId
#                   values gnomAD is known to serve (GNOMAD_DATASET_IDS)
#   dataset_release always null. No exact release is asserted for a lookup:
#                   the browser API's `gnomad_r4` is a rolling dataset, and the
#                   "4.1" pin is established only for the official all-sites
#                   files. It is kept where it was already stated -- on the
#                   AF/FAF receipts below and on the allele-number receipts --
#                   and those are deliberately not changed here.
#
# The existing envelope and its upstream distinctions (not_found,
# empty_response, rate_limited, transport_error, ...) are unchanged. Four
# caller-side conditions are additionally named, because each was previously
# reported as something it is not:
#
#   invalid_variant_id  gnomAD's own "Invalid variant ID" was folded into the
#                       catch-all graphql_error, indistinguishable from a
#                       server-side fault
#   invalid_dataset     gnomAD answers an unknown DatasetId with HTTP 500, so a
#                       typo was reported as upstream_unavailable and retryable.
#                       An explicitly blank `dataset` is the same caller error,
#                       decided here because nothing there is to send; omitting
#                       `dataset` is not an error and means the tool default
#   variant_mismatch    a success whose record is not the variant asked for
#                       would otherwise be scored as if it were
#
# The assembly is never guessed from a coordinate: it comes from the dataset
# alone, and only from the dataset.

# gnomAD's own wording for an id it cannot parse, as opposed to "Variant not
# found" for one it can. Both arrive with HTTP 200 in `errors[0].message`.
_INVALID_VARIANT_ID_MESSAGE = "Invalid variant ID"

# graphql-js coercion failure for a value outside the DatasetId enum. gnomAD
# serves it with HTTP 500, which the bounded retry treats as transient; the
# retries are left as they are (the policy is shared), but the outcome is
# reported as the caller error it is. On an error status the body is kept as
# its raw JSON text, in which the quotes arrive escaped (`\"$dataset\"`), so
# each quote is optional here. Recorded live 2026-12-07:
#   {"errors":[{"message":"Variable \"$dataset\" got invalid value
#    \"gnomad_r9_future\"; Value \"gnomad_r9_future\" does not exist in
#    \"DatasetId\" enum. Did you mean the enum value ...?"}]}
_DATASET_ENUM_ERROR_RE = re.compile(r'Variable \\?"\$dataset\\?" got invalid value')

# An rsID is the most common mistake here; it is only mentioned, never refused
# locally, so that gnomAD stays the sole authority on what is a valid id.
_RSID_RE = re.compile(r"rs\d+", re.IGNORECASE)

# gnomAD's parser is lenient and this must never be the stricter of the two.
# Verified live 2026-12-07 against variant(variantId, dataset) in gnomad_r4:
# 'chr19-44908822-C-T', '19-44908822-c-t', '19_44908822_C_T',
# '019-44908822-C-T' and '19-044908822-C-T' all resolve to 19-44908822-C-T,
# while 'nope', '19-44908822-C', 'rs121912728', '2-128318254-G-T-C' and an id
# with leading or trailing whitespace answer "Invalid variant ID". The pattern
# is therefore used only to compare a successful answer with what was asked.
_LENIENT_VARIANT_ID_RE = re.compile(
    r"^(?:chr)?([0-9a-z.]+)[-_](\d+)[-_]([acgtn]+)[-_]([acgtn]+)$", re.IGNORECASE
)


def parse_variant_id_lenient(value: Any) -> Optional[Tuple[str, int, str, str]]:
    """Split a gnomAD variant id into normalised parts, or None if it will not parse.

    Accepts every form gnomAD was seen to accept: an optional ``chr`` prefix,
    ``-`` or ``_`` separators, either case, and leading zeros. The parts are
    normalised the way gnomAD's own `variant_id` is written, so
    ``chr19-44908822-c-t`` and ``19-44908822-C-T`` compare equal.

    This never rejects anything. gnomAD decides what is valid; a request that
    fails to parse here is simply one whose answer cannot be cross-checked.
    """
    match = _LENIENT_VARIANT_ID_RE.match(str(value).strip())
    if not match:
        return None
    return _normalised_locus(*match.groups())


def _normalised_locus(
    chrom: Any, pos: Any, ref: Any, alt: Any
) -> Optional[Tuple[str, int, str, str]]:
    """Bring (chrom, pos, ref, alt) to one spelling so two ids can be compared."""
    label = str(chrom).strip().upper().removeprefix("CHR")
    label = "M" if label == "MT" else label
    if label.isdigit():
        label = str(int(label))
    try:
        position = int(str(pos).strip())
    except (TypeError, ValueError):
        return None
    return label, position, str(ref).strip().upper(), str(alt).strip().upper()


def _answered_another_variant(
    variant: Any, requested: Any
) -> Optional[Tuple[str, int, str, str]]:
    """The record's locus when it is not the requested one, else None.

    Requires both sides to be complete: a record missing chrom, pos, ref or
    alt, or a request that did not parse, is "not verifiable" and never counts
    as a mismatch. A mismatch needs every component to be present and one to
    differ.
    """
    if not isinstance(variant, dict) or requested is None:
        return None
    if any(variant.get(key) is None for key in ("chrom", "pos", "ref", "alt")):
        return None
    answered = _normalised_locus(
        variant["chrom"], variant["pos"], variant["ref"], variant["alt"]
    )
    if answered is None or answered == requested:
        return None
    return answered


def _carries_message(detail: Any, message: str) -> bool:
    """True when a GraphQL `errors` list contains exactly `message`."""
    return isinstance(detail, list) and any(
        isinstance(item, dict) and item.get("message") == message for item in detail
    )


_VARIANT_ID_HINT = (
    "A variant id is chrom-pos-ref-alt written in the assembly of `dataset` "
    "(e.g. '19-44908822-C-T'); an id from another assembly is not translated."
)


def _locus(parts: Tuple[str, int, str, str]) -> Dict[str, Any]:
    """Name the parts of a normalised locus for a receipt."""
    return dict(zip(("chrom", "pos", "ref", "alt"), parts))


@register_tool("gnomADGraphQLQueryTool")
class gnomADGraphQLQueryTool(gnomADGraphQLTool):
    """
    Generic gnomAD GraphQL tool driven by JSON config.

    Config fields supported:

    - fields.query_schema: GraphQL query string
    - fields.variable_map: map tool argument names -> GraphQL variable names
    - fields.default_variables: default GraphQL variable values
    - fields.derived_variables: GraphQL variables computed from another
      variable via a lookup table, e.g.::

          {"svDataset": {"from": "reference_genome",
                         "map": {"GRCh37": "gnomad_sv_r2_1",
                                 "GRCh38": "gnomad_sv_r4"},
                         "default": "gnomad_sv_r4"}}

      When the source value is free-form rather than an enum, `patterns`
      matches it against regular expressions in order instead, e.g.::

          {"svDataset": {"from": "variant_id",
                         "patterns": [{"match": "^[A-Za-z]+_[0-9XY]+_[0-9]+$",
                                       "value": "gnomad_sv_r2_1"}],
                         "default": "gnomad_sv_r4"}}

      `map` is consulted first, then `patterns`, then `default`.
    - fields.request_provenance: opt a variant-id + dataset lookup into the
      request disclosure described above the class, as::

          {"request_provenance": "variant_dataset"}

      It requires the GraphQL variables `variantId` and `dataset` (the latter
      usually through `default_variables`). Unset, nothing changes.
    """

    REQUEST_PROVENANCE_VARIANT_DATASET = "variant_dataset"
    _REQUEST_KEYS = (
        "variant_id",
        "dataset",
        "reference_genome",
        "dataset_release",
    )

    def __init__(self, tool_config):
        super().__init__(tool_config)
        fields_cfg = tool_config.get("fields", {}) or {}
        self.variable_map = fields_cfg.get("variable_map", {}) or {}
        self.default_variables = fields_cfg.get("default_variables", {}) or {}
        self.derived_variables = fields_cfg.get("derived_variables", {}) or {}
        self.request_provenance = fields_cfg.get("request_provenance")

    @staticmethod
    def _match_patterns(patterns: Any, source_value: Any) -> Any:
        """Return the value of the first regex rule matching `source_value`."""
        if not isinstance(patterns, list) or not isinstance(source_value, str):
            return None
        for rule in patterns:
            if not isinstance(rule, dict):
                continue
            expression = rule.get("match")
            if expression and re.search(expression, source_value):
                return rule.get("value")
        return None

    def _apply_derived_variables(self, variables: Dict[str, Any]) -> None:
        """Fill in variables computed from another variable's value.

        A derived variable is only applied when the caller did not supply it
        explicitly, so an explicit value always wins over the lookup table.
        """
        for name, rule in self.derived_variables.items():
            if name in variables or not isinstance(rule, dict):
                continue
            source = rule.get("from")
            source_value = variables.get(self.variable_map.get(source, source))
            value = (rule.get("map") or {}).get(source_value)
            if value is None:
                value = self._match_patterns(rule.get("patterns"), source_value)
            if value is None:
                value = rule.get("default")
            if value is not None:
                variables[name] = value

    def run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        arguments = arguments or {}
        # Merge defaults + map argument names to GraphQL variables
        variables: Dict[str, Any] = dict(self.default_variables)
        for k, v in arguments.items():
            if v is None:
                continue
            variables[self.variable_map.get(k, k)] = v
        disclosed = self.request_provenance == self.REQUEST_PROVENANCE_VARIANT_DATASET
        request = None
        if disclosed:
            # Normalise before anything is derived or sent, so the block below
            # describes the request that actually leaves.
            request, error = self._normalise_variant_request(
                variables, self._dataset_was_supplied(arguments)
            )
            if error:
                return self._invalid_request(error, request)
        self._apply_derived_variables(variables)
        result = super().run(variables)
        # Disclose the callset that answered. `svDataset` is covered too because
        # the SV tools derive it rather than taking it from the caller, so it is
        # the least visible dataset choice in the family.
        dataset = variables.get("dataset") or variables.get("svDataset")
        data = result.get("data")
        if dataset and isinstance(data, dict) and disclosed:
            data.update(self._describe_answered_dataset(dataset, data))
        elif dataset and isinstance(data, dict):
            data.update(
                describe_dataset(dataset, data, variables.get("referenceGenome"))
            )
        elif isinstance(data, dict):
            # `gnomad_get_gene`, `gnomad_get_transcript` and `gnomad_search_genes`
            # are the family's only queries with no dataset, so the disclosure
            # above never reached them -- yet they return `chrom`/`start`/`stop`
            # and said nothing about the frame those are in. The gap is not
            # cosmetic: BRCA2 comes back as 13:32,315,086-32,400,268 under the
            # GRCh38 default and 13:32,889,611-32,973,805 under GRCh37, a 574 kb
            # shift, and a gene search returns ensembl_version 17 vs 10 for the
            # same accession. Reported here as `reference_genome`, the same key
            # and the same top-of-`data` placement the dataset-scoped siblings
            # use, so one reading habit works across the family.
            assembly = payload_reference_genome(data) or variables.get(
                "referenceGenome"
            )
            if assembly:
                data["reference_genome"] = assembly
        if disclosed:
            result = self._disclose_request(result, request)
        return result

    # -- request provenance (opt-in; see the block above this class) ----------

    def _dataset_was_supplied(self, arguments: Dict[str, Any]) -> bool:
        """True when the caller passed a `dataset` argument that was not null.

        A null argument is dropped before the variables are merged, exactly as
        an omitted one is, so it is an omission here too.
        """
        return any(
            self.variable_map.get(key, key) == "dataset" and value is not None
            for key, value in arguments.items()
        )

    def _normalise_variant_request(
        self, variables: Dict[str, Any], dataset_supplied: bool
    ) -> Tuple[Dict[str, Any], Optional[Tuple[str, str]]]:
        """Normalise `variantId` and `dataset` in place; return the request and any error.

        Whitespace is stripped from both. A `dataset` the caller did not
        supply, or supplied as null, is the tool's own default and stands. A
        `dataset` supplied as an empty or whitespace-only string is refused
        rather than quietly replaced by that default: a caller who wrote
        `dataset=""` did not ask for the default, and sending the empty string
        would only move the error to gnomAD. Nothing else is rewritten: the id
        is not canonicalised and the dataset's case is left alone, because
        both are looked up verbatim upstream and this describes what was sent.

        The second value is ``(error_code, message)`` for a request refused
        here, which is decided now rather than by a round trip, else None.
        """
        variant_id = variables.get("variantId")
        if variant_id is not None:
            variant_id = str(variant_id).strip()
            variables["variantId"] = variant_id
        dataset = variables.get("dataset")
        if dataset is not None and not isinstance(dataset, str):
            dataset = variables["dataset"] = str(dataset)
        if isinstance(dataset, str):
            dataset = variables["dataset"] = dataset.strip()
        request: Dict[str, Any] = {
            "variant_id": variant_id or None,
            "dataset": dataset,
            # Request-bound: the frame this dataset is looked up in, not a
            # statement about any record. Unknown for any dataset that is not
            # a DatasetId gnomAD is known to serve.
            "reference_genome": request_bound_assembly(dataset),
            # No exact release is asserted for a lookup; the block above the
            # class says where the 4.1 pin is kept instead.
            "dataset_release": None,
            "requested_locus": parse_variant_id_lenient(variant_id),
        }
        if not variant_id:
            return request, (
                "invalid_variant_id",
                f"`variant_id` is required. {_VARIANT_ID_HINT}",
            )
        if dataset_supplied and not dataset:
            default = self.default_variables.get("dataset")
            use_default = (
                f"Omit it to use this tool's default ('{default}'), or pass "
                if default
                else "Omit it to use the default, or pass "
            )
            return request, (
                "invalid_dataset",
                "`dataset` was given as an empty string, which is not a dataset. "
                f"{use_default}a gnomAD dataset id such as 'gnomad_r4' or "
                "'gnomad_r2_1'.",
            )
        return request, None

    def _invalid_request(
        self, error: Tuple[str, str], request: Dict[str, Any]
    ) -> Dict[str, Any]:
        """The legacy error envelope for a request that is refused before it is sent."""
        code, message = error
        envelope = self._error(
            message,
            url=self.endpoint_url,
            status_code=None,
            error_code=code,
        )
        envelope["query"] = self._query_block(request)
        return envelope

    @staticmethod
    def _describe_answered_dataset(
        dataset: str, data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Name the dataset that answered, without an assembly nobody stated.

        :func:`describe_dataset` infers the assembly from the dataset id and,
        for an id it does not recognise, falls back to GRCh38. For a tool that
        discloses its request that fallback would be a guess written beside
        the record, so here the assembly is the one gnomAD put in the payload,
        else the one bound to a dataset id gnomAD is known to serve, else null.
        The callset note needs the same knowledge and is left out without it.
        """
        assembly = payload_reference_genome(data) or request_bound_assembly(dataset)
        block: Dict[str, Any] = {"dataset": dataset, "reference_genome": assembly}
        if assembly is not None:
            note = _missing_callset_note(dataset, data)
            if note:
                block["dataset_note"] = note
        return block

    @classmethod
    def _query_block(cls, request: Dict[str, Any]) -> Dict[str, Any]:
        """The four documented keys of the `query` block, in a stable order."""
        return {key: request.get(key) for key in cls._REQUEST_KEYS}

    def _disclose_request(
        self, result: Dict[str, Any], request: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Add the `query` block to a receipt; name a caller error when there is one.

        Legacy keys keep their values. A success whose record is verifiably not
        the requested variant is turned into an error, since its numbers would
        otherwise be read as the requested variant's.
        """
        if not isinstance(result, dict):
            return result  # pragma: no cover - the base class always returns one
        if result.get("status") == "success":
            data = result.get("data")
            variant = data.get("variant") if isinstance(data, dict) else None
            answered = _answered_another_variant(variant, request["requested_locus"])
            if answered is not None:
                result = self._another_variant_error(result, request, answered)
        else:
            result = self._name_caller_error(result, request)
        result["query"] = self._query_block(request)
        return result

    def _name_caller_error(
        self, result: Dict[str, Any], request: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Retype an upstream error that is really about the request; else leave it.

        Both decisions read gnomAD's own wording, so they degrade to the legacy
        code rather than misfire if that wording changes. Every other key of
        the envelope, including a `retry` block, is kept as it was.
        """
        code = result.get("error_code")
        detail = result.get("detail")
        if code == "graphql_error" and _carries_message(
            detail, _INVALID_VARIANT_ID_MESSAGE
        ):
            variant_id = request["variant_id"] or ""
            message = f"gnomAD rejected variant_id '{variant_id}': invalid. "
            if _RSID_RE.fullmatch(variant_id):
                message += (
                    "That is an rsID, which this lookup does not take; use "
                    "gnomad_search_variants to discover its variant_id. "
                )
            result.update(error=message + _VARIANT_ID_HINT, retryable=False)
            result["error_code"] = "invalid_variant_id"
        elif code in {"upstream_unavailable", "http_error"} and (
            _DATASET_ENUM_ERROR_RE.search(detail if isinstance(detail, str) else "")
        ):
            result.update(
                error=(
                    f"gnomAD rejected dataset '{request['dataset']}': it is not a "
                    "gnomAD dataset id (ids are case-sensitive, e.g. 'gnomad_r4', "
                    "'gnomad_r2_1'). This is a caller error, not an outage: correct "
                    "`dataset` rather than retrying."
                ),
                retryable=False,
                error_code="invalid_dataset",
            )
            # gnomAD has just said the dataset does not exist, so whatever
            # assembly this module believed it bound the request to is
            # withdrawn: there is no frame for a lookup that has no dataset.
            request["reference_genome"] = None
        return result

    def _another_variant_error(
        self,
        result: Dict[str, Any],
        request: Dict[str, Any],
        answered: Tuple[str, int, str, str],
    ) -> Dict[str, Any]:
        """Turn a success about another variant into an error that keeps both identities."""
        variant = (result.get("data") or {}).get("variant") or {}
        error = self._error(
            "gnomAD answered about a different variant than the one requested, "
            "so its numbers are not reported",
            url=result.get("url", self.endpoint_url),
            status_code=200,
            detail={
                "requested_variant_id": request["variant_id"],
                "requested": _locus(request["requested_locus"]),
                "returned_variant_id": variant.get("variant_id"),
                "returned": _locus(answered),
            },
            error_code="variant_mismatch",
            retryable=False,
        )
        if "retry" in result:
            error["retry"] = result["retry"]
        return error


# --- Reusing a stored observation, and refreshing it explicitly ----------------
#
# `include_frequency_evidence` stores every observation under a content id. A
# caller that already holds one -- an assessor re-verifying evidence, a
# classification being recalculated -- can hand it back with `observation_id`
# and get the same answer without asking gnomAD again, which matters most when
# gnomAD is rate limiting. Three rules keep that from becoming a way to quote
# stale or foreign numbers:
#
#   exact tuple   The stored observation is used only if its variant, dataset,
#                 release, assembly and callset are exactly the ones requested.
#                 Anything else is refused by name and never substituted.
#   pinned        Only a dataset whose release this module pins can be reused,
#                 because the release is what makes freshness checkable. Today
#                 that is gnomad_r4 = "4.1", the same pin the receipts carry.
#   explicit      A refresh is asked for, never assumed. `refresh=true` calls
#                 gnomAD whatever the store or the result cache holds.
#
# A refresh that fails on 429 says so and returns the prior observation
# unchanged: a rate limit is a fact about the connection, not about the allele,
# and it must neither replace existing evidence nor retire it. Such an answer
# stays an error envelope, because the engine's result cache keeps successes
# with no expiry and would otherwise replay the rate-limited call forever.
#
# A verified miss is not an absence. The variant API having no record says
# nothing about AC=0 or about whether the site was callable, and for an indel
# the site allele number cannot show that either. So a miss is reported with
# the allele-number module's own `detectability`, and `covered` is left to the
# one tool that can earn it (`gnomad_get_site_allele_number`).
#
# A verified miss is still a fact worth a receipt, and a caller who asked for
# observations gets one per applicable callset: a typed `not_found`
# observation, stored like any other under its content id, with `ac`, `an`
# and `af` null so that nothing downstream can read it as a zero. It is
# written only for the one outcome that earns it -- the positive control
# passed, and gnomAD's own answer to the business query was exactly "Variant
# not found" (an explicit miss). A 429, a transport or service failure, a
# query gnomAD refused, a failed control or an unreadable answer establishes
# nothing about the allele and writes nothing. The envelope stays an error:
# a miss is time-sensitive and must never be replayed from the result cache.

FREQUENCY_CALLSETS = ("joint", "genome", "exome")

# The release each dataset's browser-API numbers are pinned to. A dataset
# absent here has no pinned release, so an observation from it cannot be
# checked for freshness and is not reused.
PINNED_DATASET_RELEASES = {"gnomad_r4": "4.1"}

# A refresh result is stored under a key that is unique to its own call, so
# nothing will ever read it back. A short TTL lets the cache purge the entry.
_REFRESH_RESULT_TTL_SECONDS = 60

# The control record's identity belongs under `diagnostics`: at the top level
# of an answer, `returned_variant_id` and `returned_rsid` read as the allele
# that was asked for, and they name the control.
_CONTROL_IDENTITY_KEYS = frozenset(
    {
        "dataset",
        "reference_genome",
        "control_variant_id",
        "control_rsid",
        "returned_variant_id",
        "returned_rsid",
    }
)

_ABSENCE_SNV_NOTE = (
    "gnomAD has no record of this allele in dataset '{dataset}'. That is a "
    "lookup miss: it is not AC=0, not a zero frequency, and not a statement "
    "that the site was callable. A single-nucleotide miss becomes a verified "
    "absence only through the per-callset site allele number from "
    "gnomad_get_site_allele_number, and only where that tool reports "
    "`covered_no_alternate`."
)
_ABSENCE_INDEL_NOTE = (
    "gnomAD has no record of this allele in dataset '{dataset}'. That is a "
    "lookup miss: it is not AC=0 and not a zero frequency. For an indel or a "
    "multi-base allele the site allele number cannot show that the allele was "
    "callable at all, so its absence stays uncertain and is never verified."
)

_REUSE_NOTE = (
    "gnomAD was not called: this answer is served from stored observation "
    "{observation_id}. The observation covers the {callset} callset only, so "
    "the {missing} summaries were not fetched and are null here. That is a "
    "property of this reuse, not a statement about the variant. Omit "
    "`observation_id`, or pass `refresh=true`, to fetch them from gnomAD."
)


def _requested_detectability(requested_locus: Any) -> Dict[str, Any]:
    """The allele-number module's own assessment of the requested allele.

    Shared by the `absence` block and the stored miss receipts, so the answer
    and the observations it stores describe the allele the same way.
    """
    # Imported here because that module imports this one at its top.
    from .gnomad_allele_number import detectability

    ref, alt = requested_locus[2:] if requested_locus else (None, None)
    return detectability(ref, alt)


def _absence_block(dataset: Optional[str], requested_locus: Any) -> Dict[str, Any]:
    """What a verified lookup miss does and does not say about this allele.

    `detectability` is the allele-number module's own assessment, so this
    tool and `gnomad_get_site_allele_number` describe the same allele the same
    way. The status is never `covered` here: coverage is a fact that only the
    site allele number can establish.
    """
    detect = _requested_detectability(requested_locus)
    if detect.get("status") == "snv_site":
        status, reason, note = (
            "not_verified",
            "lookup_miss_is_not_a_verified_absence",
            _ABSENCE_SNV_NOTE,
        )
    else:
        status, reason, note = (
            "uncertain",
            "allele_detectability_uncertain",
            _ABSENCE_INDEL_NOTE,
        )
    return {
        "status": status,
        "reason": reason,
        "detectability": detect,
        "note": note.format(dataset=dataset),
    }


def _miss_callsets(dataset: Optional[str]) -> Tuple[str, ...]:
    """The callsets a miss receipt is written for when the caller named none.

    `joint` plus every exome/genome callset the dataset carries, in the order
    a found answer reports them. A dataset without an exome or genome
    component (v3 has no exomes, ExAC has no genomes) gets no receipt for it:
    there the block is null for every variant, which is "not present in this
    callset", not "not observed" (see `_missing_callset_note`). A dataset
    whose family is not known says nothing about what it carries, so nothing
    is written for it.
    """
    carried = _dataset_family(dataset)[1]
    if not carried:
        return ()
    return tuple(c for c in FREQUENCY_CALLSETS if c == "joint" or c in carried)


def _stored_observation_time(observation_id: str) -> Optional[datetime]:
    """When a stored observation was written, as UTC, or None if unknown.

    The store never rewrites a record, so its file's modification time is when
    this store first received that content. The observation itself cannot say:
    its id is the hash of its content, so a timestamp inside it would give the
    same observation a different id on every lookup. The time is read rather
    than estimated, and a store that cannot be read answers None.
    """
    try:
        from . import frequency_evidence

        path = frequency_evidence._observation_dir() / f"{observation_id}.json"
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except (AttributeError, OSError, TypeError, ValueError):
        return None


def _iso(moment: Optional[datetime]) -> Optional[str]:
    return moment.isoformat() if moment is not None else None


@register_tool("gnomADGetVariantPopulations")
class gnomADGetVariantPopulations(gnomADGraphQLQueryTool):
    """
    Get per-ancestry (population-stratified) allele frequencies for a variant.

    The gnomAD API returns per-population `ac` and `an` only; this tool computes
    `af = ac / an` (guarding `an == 0` -> `af = None`) and separates the rows by
    genome vs exome callset.

    With `include_frequency_evidence`, `callset` or `observation_id` the
    response also carries content-addressed observations. A prior one can be
    handed back by `observation_id` to be served again without a network call,
    and `refresh` asks for gnomAD to be asked regardless; see the block above
    this class.

    A verified miss (`lookup_status` `not_found`) with observations asked for
    carries them at the top level of the envelope, beside `absence`, since
    its `data` is null like every error's: one typed `not_found` observation
    per applicable callset, stored under its content id, with `ac`, `an` and
    `af` null. Such an observation is a receipt of the lookup, never a
    frequency; it is not served back by `observation_id`, and PM2 accepts it
    only beside a site allele-number receipt of the same callset.
    """

    _SELF_TEST_QUERY = (
        "query($variantId: String!, $dataset: DatasetId!) { "
        "variant(variantId: $variantId, dataset: $dataset) { "
        "variant_id reference_genome chrom pos ref alt rsid } }"
    )
    # Where the shape of every stored observation, found or missed, is defined.
    _SCHEMA_URL = (
        "https://github.com/broadinstitute/gnomad-browser/blob/main/"
        "graphql-api/src/graphql/types/variant.graphql"
    )

    def __init__(self, tool_config):
        super().__init__(tool_config)
        self.max_attempts = GNOMAD_GRAPHQL_MAX_ATTEMPTS
        self.default_variables.setdefault("dataset", "gnomad_r4")
        if not self.query_schema:
            self.query_schema = (
                "query($variantId: String!, $dataset: DatasetId!) { "
                "variant(variantId: $variantId, dataset: $dataset) { "
                "variant_id chrom pos ref alt rsid "
                "genome { ac an populations { id ac an } } "
                "exome { ac an populations { id ac an } } } }"
            )

    # -- the engine's result cache ------------------------------------------
    #
    # The cache is keyed by the arguments of a call and keeps a success for as
    # long as nothing evicts it. Keyed that way, a second `refresh=true` with
    # the same arguments would be answered from the first one's result, which
    # is the opposite of a refresh. A refresh therefore gets a key of its own
    # for each call. Failures never enter the cache (`_is_error_result`), which
    # is also why an answer that only retains a prior observation after a 429
    # must stay an error envelope.

    def get_cache_key(self, arguments: Dict[str, Any]) -> str:
        """The standard key, made unique for a call that asks for a refresh."""
        arguments = arguments or {}
        key = super().get_cache_key(arguments)
        if isinstance(arguments, dict) and arguments.get("refresh") is True:
            return f"{key}:refresh:{uuid.uuid4().hex}"
        return key

    def get_cache_ttl(self, result: Any = None) -> Optional[int]:
        """The tool's TTL, or a short one for a result stored under a refresh key.

        Nothing reads a refresh key twice, so its entry is only ever storage
        waiting to be reclaimed.
        """
        ttl = super().get_cache_ttl(result)
        diagnostics = result.get("diagnostics") if isinstance(result, dict) else None
        if (
            ttl is None
            and isinstance(diagnostics, dict)
            and diagnostics.get("refresh") is True
        ):
            return _REFRESH_RESULT_TTL_SECONDS
        return ttl

    @staticmethod
    def _classify_lookup_status(
        result: Dict[str, Any],
        *,
        self_test_passed: bool = True,
    ) -> str:
        """Map a gnomAD populations envelope to the standardized `lookup_status`."""
        if result.get("status") == "success":
            return LOOKUP_STATUS_FOUND
        code = result.get("error_code")
        if code in {"invalid_variant_id", "invalid_dataset"}:
            return LOOKUP_STATUS_INVALID_QUERY
        if code == "rate_limited":
            return LOOKUP_STATUS_RATE_LIMITED
        if code == "not_found" and self_test_passed:
            return LOOKUP_STATUS_NOT_FOUND
        return LOOKUP_STATUS_SERVICE_ERROR

    def _run_positive_self_test(
        self, dataset: str, assembly: Optional[str], *, control_response=None
    ) -> Dict[str, Any]:
        """Verify the (endpoint, dataset, assembly) returns its known positive control."""
        resolved_assembly = assembly or request_bound_assembly(dataset)
        control = (
            GNOMAD_POSITIVE_CONTROLS.get(resolved_assembly)
            if resolved_assembly
            else None
        )
        if not control:
            return {
                "passed": False,
                "cached": False,
                "error_code": "self_test_unconfigured",
                "error": (
                    f"No verified positive control configured for dataset '{dataset}' "
                    f"(assembly={resolved_assembly!r})."
                ),
                "dataset": dataset,
                "reference_genome": resolved_assembly,
            }

        cache_key = (self.endpoint_url, dataset, resolved_assembly)
        expected_id = control["variant_id"]
        expected_rsid = control.get("rsid")

        def _probe() -> Dict[str, Any]:
            probe_result = (
                control_response
                if control_response is not None
                else gnomADGraphQLTool.run(
                    self,
                    {"variantId": expected_id, "dataset": dataset},
                    query_schema=self._SELF_TEST_QUERY,
                    use_retry=True,
                )
            )
            base: Dict[str, Any] = {
                "dataset": dataset,
                "reference_genome": resolved_assembly,
                "control_variant_id": expected_id,
                "control_rsid": expected_rsid,
            }
            if probe_result.get("status") != "success":
                base.update(
                    passed=False,
                    error_code=probe_result.get("error_code") or "self_test_failed",
                    error=probe_result.get("error")
                    or "gnomAD positive-control self-test failed",
                    status_code=probe_result.get("status_code"),
                )
                if "retry" in probe_result:
                    base["retry"] = probe_result["retry"]
                return base

            variant = (probe_result.get("data") or {}).get("variant")
            if not isinstance(variant, dict):
                base.update(
                    passed=False,
                    error_code="self_test_failed",
                    error="gnomAD positive-control self-test returned no variant record",
                )
                return base

            returned_id = variant.get("variant_id")
            returned_rsid = variant.get("rsid")
            id_matches = (
                parse_variant_id_lenient(returned_id)
                == parse_variant_id_lenient(expected_id)
                if returned_id
                else False
            )
            rsid_matches = expected_rsid is None or (
                returned_rsid is not None
                and str(returned_rsid).lower() == str(expected_rsid).lower()
            )
            if not id_matches or not rsid_matches:
                base.update(
                    passed=False,
                    error_code="self_test_mismatch",
                    error=(
                        f"gnomAD positive-control self-test expected {expected_id} "
                        f"({expected_rsid}) but received {returned_id!r} ({returned_rsid!r})."
                    ),
                    returned_variant_id=returned_id,
                    returned_rsid=returned_rsid,
                )
                return base

            base.update(
                passed=True,
                returned_variant_id=returned_id,
                returned_rsid=returned_rsid,
            )
            return base

        return GNOMAD_SELF_TEST_CACHE.ensure(cache_key, _probe)

    @staticmethod
    def _observation_id(value):
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
        return "gnomad_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _frequency_observation(self, variant, dataset, callset, source_url):
        block = variant.get(callset)
        if block is None:
            return None
        faf95 = block.get("faf95")
        faf99 = block.get("faf99")
        observation = {
            "variant_id": variant.get("variant_id"),
            "dataset": dataset,
            "dataset_release": PINNED_DATASET_RELEASES.get(dataset),
            "reference_genome": variant.get("reference_genome")
            or resolve_dataset_assembly(dataset),
            "callset": callset,
            "ac": block.get("ac"),
            "an": block.get("an"),
            "af": self._compute_af(block.get("ac"), block.get("an")),
            "faf95": faf95,
            "faf99": faf99,
            "fafmax": block.get("fafmax"),
            "homozygote_count": block.get("homozygote_count"),
            "filters": block.get("filters"),
            "populations": block.get("populations"),
            "source": {
                "api_url": source_url,
                "schema_url": self._SCHEMA_URL,
            },
        }
        observation["observation_id"] = self._observation_id(observation)
        store_frequency_observation(observation)
        return observation

    def _miss_observation(
        self,
        variant_id: str,
        dataset: str,
        callset: str,
        detectability: Dict[str, Any],
        source_url: Optional[str],
    ) -> Dict[str, Any]:
        """One typed ``not_found`` observation: a receipt of the lookup, not a frequency.

        Shaped like a found observation so a consumer binds it the same way --
        allele, dataset, release, assembly, callset and source -- and typed by
        ``lookup_status`` so nothing reads it as one. Every count is null: a
        miss is not AC=0, not AN=0 and not AF=0, and a consumer that finds a
        number here is looking at something this tool did not write.
        """
        observation = {
            "variant_id": variant_id,
            "dataset": dataset,
            "dataset_release": PINNED_DATASET_RELEASES.get(dataset),
            "reference_genome": request_bound_assembly(dataset),
            "callset": callset,
            "lookup_status": LOOKUP_STATUS_NOT_FOUND,
            "ac": None,
            "an": None,
            "af": None,
            "faf95": None,
            "faf99": None,
            "fafmax": None,
            "homozygote_count": None,
            "filters": None,
            "populations": None,
            "detectability": detectability,
            "source": {"api_url": source_url, "schema_url": self._SCHEMA_URL},
        }
        observation["observation_id"] = self._observation_id(observation)
        try:
            store_frequency_observation(observation)
        except (OSError, ValueError) as exc:
            # The store could not take it (a read-only directory, say). The
            # miss is still verified and the content id is still the right
            # one; it just cannot be loaded by that id, which is said here
            # rather than by failing a lookup that gnomAD answered.
            observation["observation_error"] = str(exc)
        return observation

    def _miss_observations(
        self,
        variant_id: str,
        dataset: str,
        callset: Any,
        prior: Optional[Dict[str, Any]],
        requested_locus: Any,
        source_url: Optional[str],
    ) -> List[Dict[str, Any]]:
        """A miss receipt for every callset this request asked about.

        The same selection a found answer uses: a prior observation's callset,
        else the `callset` asked for, else every callset the dataset carries
        plus `joint`. The same allele assessment as the `absence` block.
        """
        if prior is not None:
            callsets: Tuple[str, ...] = (prior["callset"],)
        elif callset is not None:
            callsets = (callset,)
        else:
            callsets = _miss_callsets(dataset)
        detect = _requested_detectability(requested_locus)
        return [
            self._miss_observation(variant_id, dataset, c, detect, source_url)
            for c in callsets
        ]

    @staticmethod
    def _compute_af(ac, an):
        """Return ac/an, or None when an is missing/zero."""
        if not an:  # covers None and 0
            return None
        return ac / an

    def _build_callset(self, callset):
        """Build a callset summary (overall af + per-population rows)."""
        if not callset:
            return None
        populations = []
        for pop in callset.get("populations") or []:
            ac = pop.get("ac")
            an = pop.get("an")
            populations.append(
                {
                    "id": pop.get("id"),
                    "ac": ac,
                    "an": an,
                    "af": self._compute_af(ac, an),
                }
            )
        return {
            "ac": callset.get("ac"),
            "an": callset.get("an"),
            "af": self._compute_af(callset.get("ac"), callset.get("an")),
            "populations": populations,
        }

    @staticmethod
    def _normalise_variant_id(value: Any) -> Tuple[Any, Any]:
        """Return (the ID as the caller wrote it, the ID to send to gnomAD).

        gnomAD's own ID is chrom-pos-ref-alt. A site written CHROM:POS:REF:ALT,
        four whitespace-delimited fields or a full tab-delimited VCF row is
        accepted and converted, and any parsable ID is brought to gnomAD's
        spelling; gnomAD checks the allele itself. The first value keeps what
        the caller wrote, stripped of surrounding whitespace, so an answer can
        always be matched to the request that produced it.
        """
        if not isinstance(value, str):
            return value, value
        written = value.strip()
        variant_id = written
        # A site written as CHROM:POS:REF:ALT, four whitespace-delimited
        # fields, or a full tab-delimited VCF row. gnomAD checks the allele.
        columns = variant_id.split("\t")
        if len(columns) >= 8:
            chrom, pos, _, ref, alt = columns[:5]
            variant_id = f"{chrom}-{pos}-{ref}-{alt}"
        elif len(parts := variant_id.split()) == 4:
            variant_id = "-".join(parts)
        elif variant_id.count(":") == 3:
            variant_id = variant_id.replace(":", "-")
        if (locus := parse_variant_id_lenient(variant_id)) is not None:
            variant_id = "-".join(map(str, locus))
        return written, variant_id

    # -- a prior observation, and what became of it -----------------------------

    @staticmethod
    def _split_control_record(control: Any) -> Tuple[Any, Any]:
        """Return (the legacy top-level mirror, the full record) of a control result.

        The mirror keeps what says whether the control passed, and when. Which
        allele the control is, and what gnomAD returned for it, goes under
        `diagnostics` only: beside the answer for the requested allele, keys
        named `returned_variant_id` and `returned_rsid` read as that allele.
        """
        if not isinstance(control, dict):
            return control, control
        legacy = {k: v for k, v in control.items() if k not in _CONTROL_IDENTITY_KEYS}
        return legacy, dict(control)

    @staticmethod
    def _tuple(variant_id, dataset, release, assembly, callset) -> Dict[str, Any]:
        """The five facts a frequency observation is bound to."""
        return {
            "variant_id": variant_id,
            "dataset": dataset,
            "dataset_release": release,
            "reference_genome": assembly,
            "callset": callset,
        }

    def _expected_tuple(self, request: Dict[str, Any], callset: Any) -> Dict[str, Any]:
        """The tuple this request asks for: the request's allele and dataset,
        the release pinned for that dataset, and the assembly that dataset is
        built on."""
        dataset = request["dataset"]
        return self._tuple(
            request["variant_id"],
            dataset,
            PINNED_DATASET_RELEASES.get(dataset),
            request_bound_assembly(dataset),
            callset,
        )

    def _load_prior_observation(
        self, observation_id: Any, request: Dict[str, Any], callset: Any
    ) -> Tuple[
        Optional[Dict[str, Any]], Optional[Tuple[str, Optional[str]]], Dict[str, Any]
    ]:
        """Bind a prior observation to the request, exactly, or refuse it by name.

        Returns ``(observation, refusal, found)``. ``observation`` is None
        whenever there is a ``refusal``, which is ``(reason, detail)``.
        ``found`` is the tuple the stored record carries, so a refusal can show
        both sides of a mismatch. Nothing is inferred and nothing is
        substituted: an observation that is not exactly this request's tuple is
        not used, and the caller gets a fresh lookup instead.
        """
        expected = self._expected_tuple(request, callset)
        try:
            observation = load_frequency_observation(observation_id)
        except FileNotFoundError:
            return None, ("observation_unknown", None), expected
        except (OSError, ValueError) as exc:
            # Not shaped like an id, unreadable, a symlink, or content that no
            # longer hashes to its id.
            return None, ("observation_invalid", str(exc)), expected
        found = self._tuple(
            observation.get("variant_id"),
            observation.get("dataset"),
            observation.get("dataset_release"),
            observation.get("reference_genome"),
            observation.get("callset"),
        )

        def refused(reason: str, detail: Optional[str] = None):
            return None, (reason, detail), found

        # An allele-number receipt shares this store and id scheme and carries
        # no frequency.
        if observation.get("observation_kind") not in {None, "frequency"}:
            return refused(
                "observation_kind_mismatch",
                "The record is an allele-number receipt, not a frequency observation.",
            )
        requested = request.get("requested_locus")
        if (
            requested is None
            or parse_variant_id_lenient(observation.get("variant_id")) != requested
        ):
            return refused(
                "variant_mismatch", "The observation is about another allele."
            )
        if observation.get("dataset") != expected["dataset"]:
            return refused("dataset_mismatch")
        if expected["reference_genome"] is None:
            return refused(
                "assembly_unknown", "The assembly of this dataset is not known."
            )
        if observation.get("reference_genome") != expected["reference_genome"]:
            return refused("assembly_mismatch")
        if expected["dataset_release"] is None:
            return refused(
                "release_not_pinned",
                f"No release is pinned for dataset '{expected['dataset']}', so the "
                "observation's freshness cannot be checked.",
            )
        if observation.get("dataset_release") != expected["dataset_release"]:
            return refused("release_mismatch")
        if callset is not None and observation.get("callset") != callset:
            return refused("callset_mismatch")
        # A stored miss is a fact about one lookup, not about the allele: the
        # same allele can be present at the next one. It is never served back,
        # so handing one in asks gnomAD again rather than quoting the miss.
        if observation.get("lookup_status") == LOOKUP_STATUS_NOT_FOUND:
            return refused(
                "observation_not_found",
                "The record is a stored lookup miss, not a frequency observation; "
                "gnomAD is asked again.",
            )
        # Provenance and counts, without selecting any threshold: a record from
        # an unsuccessful lookup, or without a verified AC and positive AN,
        # establishes no frequency.
        problem = generic_observation_problem(observation)
        if problem:
            return refused("observation_unusable", problem)
        return observation, None, found

    def _reuse_record(
        self,
        observation_id: Any,
        prior: Optional[Dict[str, Any]],
        refusal: Optional[Tuple[str, Optional[str]]],
        found: Optional[Dict[str, Any]],
        expected: Dict[str, Any],
        refresh: Any,
    ) -> Dict[str, Any]:
        """The record of one reuse: what was offered, and on what terms.

        `fresh_lookup` and `outcome` are filled in when the call ends. The
        observation time is read from the store and is null when the store
        cannot say: it is reported, never estimated.
        """
        record: Dict[str, Any] = {
            "observation_id": observation_id,
            "reused": prior is not None,
            "refresh": refresh is True,
            "fresh_lookup": None,
            "outcome": None,
            "reason": refusal[0] if refusal else None,
            "observed_at": None,
            "checked_at": _utcnow().isoformat(),
        }
        if prior is not None:
            record["observed_at"] = _iso(_stored_observation_time(observation_id))
        if refusal is not None:
            if refusal[1]:
                record["detail"] = refusal[1]
            record["expected"] = expected
            if found is not None:
                record["found"] = found
        return record

    @staticmethod
    def _close_reuse(
        result: Dict[str, Any],
        prior: Optional[Dict[str, Any]],
        record: Optional[Dict[str, Any]],
        *,
        fresh_lookup: str,
        reason: Optional[str] = None,
        retain: bool = False,
    ) -> Dict[str, Any]:
        """Attach the reuse record to a finished answer.

        When the fresh lookup established nothing -- a 429, a transport or
        service failure, a verified miss, an answer about another allele -- or
        did not return the prior's callset, the prior observation is returned
        unchanged as `retained_observation`. The store entry is never touched,
        so a failed refresh neither replaces existing evidence nor retires it.
        """
        if record is None:
            return result
        record["fresh_lookup"] = fresh_lookup
        # A prior that was refused keeps the reason it was refused; the
        # outcome of a refresh only explains itself for one that was accepted.
        if reason is not None and prior is not None:
            record["reason"] = reason
        if prior is not None and (
            retain or fresh_lookup in {"unassessed", "not_found"}
        ):
            result["retained_observation"] = dict(prior)
        result["observation_reuse"] = record
        return result

    def _serve_reused(
        self, prior: Dict[str, Any], request: Dict[str, Any], record: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Answer from the stored observation. gnomAD is not called."""
        dataset = request["dataset"]
        callset = prior.get("callset")
        locus = parse_variant_id_lenient(prior.get("variant_id")) or (None,) * 4
        data = {
            "variant_id": prior.get("variant_id"),
            "chrom": locus[0],
            "pos": locus[1],
            "ref": locus[2],
            "alt": locus[3],
            # The observation carries no rsID, and none is guessed.
            "rsid": None,
            "genome": self._build_callset(prior) if callset == "genome" else None,
            "exome": self._build_callset(prior) if callset == "exome" else None,
        }
        data.update(self._describe_answered_dataset(dataset, prior))
        data["frequency_evidence"] = [dict(prior)]
        missing = " and ".join(c for c in ("genome", "exome") if c != callset)
        data["reuse_note"] = _REUSE_NOTE.format(
            observation_id=record["observation_id"], callset=callset, missing=missing
        )
        source = prior.get("source") if isinstance(prior.get("source"), dict) else {}
        return {
            "status": "success",
            "lookup_status": LOOKUP_STATUS_FOUND,
            "data": data,
            # Where the evidence came from; this call reached no endpoint.
            "url": source.get("api_url"),
            "query": self._query_block(request),
            "observation_reuse": dict(record, fresh_lookup="not_requested"),
            # No request was made, so no control ran.
            "diagnostics": {"positive_control": None, "refresh": False},
        }

    def run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Fetch a variant's per-ancestry allele frequencies.

        Every answer also carries `variant_id_as_requested`: the ID as the
        caller wrote it. `query.variant_id` is that ID normalised for gnomAD
        (`chr1:100:A:G` is sent as `1-100-A-G`), and an answer about
        `1-100-A-G` could not otherwise be matched to the request that made it.
        """
        arguments = arguments or {}
        requested_variant_id, _ = self._normalise_variant_id(
            arguments.get("variant_id")
        )
        result = self._run_lookup(arguments)
        if isinstance(result, dict):
            result["variant_id_as_requested"] = requested_variant_id
        return result

    def _run_lookup(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        _, variant_id = self._normalise_variant_id(arguments.get("variant_id"))

        dataset = arguments.get("dataset")
        callset = arguments.get("callset")
        refresh = arguments.get("refresh")
        observation_id = arguments.get("observation_id")
        graphql_args = {
            "variantId": variant_id,
            "dataset": self.default_variables["dataset"]
            if dataset is None
            else dataset,
        }
        request, error = self._normalise_variant_request(
            graphql_args, dataset is not None
        )
        if error is None and callset is not None and callset not in FREQUENCY_CALLSETS:
            error = (
                "invalid_callset",
                "`callset` must be 'joint', 'genome' or 'exome' -- the one callset "
                "whose observation is wanted -- or omitted for every callset the "
                "dataset carries.",
            )
        if error is None and refresh is not None and not isinstance(refresh, bool):
            error = (
                "invalid_refresh",
                "`refresh` must be a boolean. Pass true to ask gnomAD again even "
                "when a prior observation or a cached result is available.",
            )
        if error:
            invalid = self._invalid_request(error, request)
            invalid["lookup_status"] = LOOKUP_STATUS_INVALID_QUERY
            if observation_id is not None:
                invalid["observation_reuse"] = dict(
                    self._reuse_record(
                        observation_id,
                        None,
                        (error[0], None),
                        None,
                        self._expected_tuple(request, callset),
                        refresh,
                    ),
                    fresh_lookup="invalid_query",
                )
            return invalid

        dataset = graphql_args["dataset"]
        # Asking about observations, by any of the three routes, is asking for
        # the response that carries them.
        evidence = (
            bool(arguments.get("include_frequency_evidence", False))
            or callset is not None
            or observation_id is not None
        )
        prior = None
        record = None
        if observation_id is not None:
            prior, refusal, found = self._load_prior_observation(
                observation_id, request, callset
            )
            record = self._reuse_record(
                observation_id,
                prior,
                refusal,
                found,
                self._expected_tuple(request, callset),
                refresh,
            )
            # A valid prior serves the answer unless a refresh was asked for.
            if prior is not None and not refresh:
                return self._serve_reused(prior, request, record)

        query_schema = self.query_schema
        if evidence:
            query_schema = (
                "query($variantId: String!, $dataset: DatasetId!) { "
                "variant(variantId: $variantId, dataset: $dataset) { "
                "variant_id reference_genome chrom pos ref alt rsid "
                "genome { ac an homozygote_count filters faf95 { popmax popmax_population } "
                "faf99 { popmax popmax_population } populations { id ac an homozygote_count } } "
                "exome { ac an homozygote_count filters faf95 { popmax popmax_population } "
                "faf99 { popmax popmax_population } populations { id ac an homozygote_count } } "
                "joint { ac an homozygote_count filters "
                "faf95 { popmax popmax_population } faf99 { popmax popmax_population } "
                "populations { id ac an homozygote_count } } } }"
            )

        assembly = request.get("reference_genome")
        control_id = GNOMAD_POSITIVE_CONTROLS.get(assembly, {}).get("variant_id")

        # If the requested variant is the control, its full response also
        # serves as the probe. Never turn a miss on the control into absence.
        def fetch():
            return gnomADGraphQLTool.run(
                self,
                graphql_args,
                query_schema=query_schema,
                use_retry=evidence,
            )

        is_control = control_id is not None and variant_id == control_id
        result = fetch() if is_control else None
        self_test = None
        if control_id:
            self_test = self._run_positive_self_test(
                dataset, assembly, control_response=result
            )
            legacy, control = self._split_control_record(self_test)
            if not self_test.get("passed"):
                code = self_test.get("error_code") or "self_test_failed"
                limited = code == "rate_limited"
                failure = self._error(
                    self_test.get("error") or "gnomAD positive control failed",
                    url=self.endpoint_url,
                    status_code=self_test.get("status_code"),
                    error_code="self_test_failed" if code == "not_found" else code,
                    detail={"control": control_id},
                    retryable=limited,
                    retry=self_test.get("retry"),
                )
                failure.update(
                    self_test=legacy,
                    query=self._query_block(request),
                    lookup_status=LOOKUP_STATUS_RATE_LIMITED
                    if limited
                    else LOOKUP_STATUS_SERVICE_ERROR,
                    diagnostics={
                        "positive_control": control,
                        "refresh": refresh is True,
                    },
                )
                return self._close_reuse(
                    failure,
                    prior,
                    record,
                    fresh_lookup="unassessed",
                    reason=failure["lookup_status"],
                )
        legacy, control = self._split_control_record(self_test)
        diagnostics: Dict[str, Any] = {
            "positive_control": control,
            "refresh": refresh is True,
        }
        result = self._disclose_request(fetch() if result is None else result, request)
        if result.get("status") != "success":
            verified = bool(self_test and self_test.get("passed") and not is_control)
            if result.get("error_code") == "not_found" and not verified:
                result["error_code"] = "self_test_failed"
            result["lookup_status"] = self._classify_lookup_status(
                result, self_test_passed=verified
            )
            if legacy is not None:
                result["self_test"] = legacy
            result["diagnostics"] = diagnostics
            if result["lookup_status"] == LOOKUP_STATUS_NOT_FOUND:
                # A verified miss: reported with what it does not say, and,
                # when observations were asked for, receipted per callset.
                result["absence"] = _absence_block(
                    dataset, request.get("requested_locus")
                )
                if evidence:
                    result["frequency_evidence"] = self._miss_observations(
                        variant_id,
                        dataset,
                        callset,
                        prior,
                        request.get("requested_locus"),
                        result.get("url"),
                    )
                return self._close_reuse(
                    result, prior, record, fresh_lookup="not_found", reason="not_found"
                )
            if result["lookup_status"] == LOOKUP_STATUS_INVALID_QUERY:
                return self._close_reuse(
                    result, prior, record, fresh_lookup="invalid_query"
                )
            return self._close_reuse(
                result,
                prior,
                record,
                fresh_lookup="unassessed",
                reason=result["lookup_status"],
            )
        variant = result["data"].get("variant")
        if (
            isinstance(variant, dict)
            and variant.get("variant_id")
            and request["requested_locus"] is not None
            and parse_variant_id_lenient(variant["variant_id"])
            != request["requested_locus"]
        ):
            result.update(
                status="error",
                error="gnomAD returned a different variant ID",
                error_code="variant_mismatch",
                data=None,
                lookup_status=LOOKUP_STATUS_SERVICE_ERROR,
                # As before this change, this envelope always carries the key.
                self_test=legacy,
                diagnostics=diagnostics,
            )
            return self._close_reuse(
                result,
                prior,
                record,
                fresh_lookup="unassessed",
                reason="variant_mismatch",
            )
        if not isinstance(variant, dict) or not variant:
            result.update(
                status="error",
                error="gnomAD did not return a usable variant record",
                error_code="invalid_response",
                data=None,
                lookup_status=LOOKUP_STATUS_SERVICE_ERROR,
                diagnostics=diagnostics,
            )
            if legacy is not None:
                result["self_test"] = legacy
            return self._close_reuse(
                result,
                prior,
                record,
                fresh_lookup="unassessed",
                reason="invalid_response",
            )

        data = {
            "variant_id": variant.get("variant_id"),
            "chrom": variant.get("chrom"),
            "pos": variant.get("pos"),
            "ref": variant.get("ref"),
            "alt": variant.get("alt"),
            "rsid": variant.get("rsid"),
            "genome": self._build_callset(variant.get("genome")),
            "exome": self._build_callset(variant.get("exome")),
        }
        # This tool defaults to gnomad_r4 while gnomad_get_variant defaults to
        # gnomad_r3, so the two disagree on the same variant by design. The
        # dataset id was always reported here; the assembly and the structural
        # null now come with it.
        data.update(self._describe_answered_dataset(dataset, variant))
        response: Dict[str, Any] = {
            "status": "success",
            "lookup_status": LOOKUP_STATUS_FOUND,
            "data": data,
            "url": result.get("url"),
            "query": result["query"],
        }
        if legacy is not None:
            response["self_test"] = legacy
        response["diagnostics"] = diagnostics
        if evidence:
            if prior is not None:
                # With a prior observation the answer is that observation's
                # callset: the tuple the caller asked about.
                callsets = (callset or prior["callset"],)
            elif callset is not None:
                callsets = (callset,)
            else:
                callsets = FREQUENCY_CALLSETS
            observations = [
                self._frequency_observation(variant, dataset, c, result.get("url"))
                for c in callsets
            ]
            data["frequency_evidence"] = [
                observation for observation in observations if observation is not None
            ]
            if prior is not None:
                fresh = next(
                    (
                        observation
                        for observation in data["frequency_evidence"]
                        if observation["callset"] == prior["callset"]
                    ),
                    None,
                )
                if fresh is None:
                    # gnomAD's answer has no record for this callset. A null
                    # callset is "not present in this callset", not a
                    # statement about the allele, so the prior is kept.
                    record["outcome"] = "not_returned"
                    return self._close_reuse(
                        response,
                        prior,
                        record,
                        fresh_lookup="found",
                        reason="callset_not_returned",
                        retain=True,
                    )
                # Content ids are hashes, so an unchanged observation has the
                # same id and a changed one cannot.
                if fresh["observation_id"] == prior["observation_id"]:
                    record["outcome"] = "unchanged"
                else:
                    record["outcome"] = "changed"
                    record["superseded_by"] = fresh["observation_id"]
        if "retry" in result:
            response["retry"] = result["retry"]
        return self._close_reuse(response, prior, record, fresh_lookup="found")


@register_tool("gnomADGetGeneConstraints")
class gnomADGetGeneConstraints(gnomADGraphQLTool):
    """Get gene constraint metrics from gnomAD."""

    def __init__(self, tool_config):
        super().__init__(tool_config)
        # Set default query schema if not provided in config
        if not self.query_schema:
            self.query_schema = """
query GeneConstraints(
  $geneSymbol: String!,
  $referenceGenome: ReferenceGenomeId!
) {
  gene(gene_symbol: $geneSymbol, reference_genome: $referenceGenome) {
    symbol
    gene_id
    exac_constraint {
      exp_lof
      obs_lof
      pLI
      exp_mis
      obs_mis
      exp_syn
      obs_syn
    }
    gnomad_constraint {
      exp_lof
      obs_lof
      oe_lof
      pLI
      exp_mis
      obs_mis
      oe_mis
      exp_syn
      obs_syn
      oe_syn
    }
    mitochondrial_constraint {
      __typename
      ... on ProteinMitochondrialGeneConstraint {
        exp_lof
        obs_lof
        oe_lof
        oe_lof_upper
      }
      ... on RNAMitochondrialGeneConstraint {
        observed
        expected
        oe
        oe_upper
      }
    }
  }
}
"""

    def run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Get gene constraints."""
        gene_symbol = arguments.get("gene_symbol", "")
        if not gene_symbol:
            return {"status": "error", "error": "gene_symbol is required"}

        reference_genome = arguments.get("reference_genome") or "GRCh38"

        # Convert tool args to GraphQL variables
        graphql_args = {
            "geneSymbol": gene_symbol,
            "referenceGenome": reference_genome,
        }

        result = super().run(graphql_args)

        # Add gene_symbol to result for reference
        if result.get("status") == "success":
            result["gene_symbol"] = gene_symbol
            _note_absent_constraints(result)

        return result
