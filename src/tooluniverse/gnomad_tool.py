"""
gnomAD GraphQL API Tool

This tool provides access to the gnomAD (Genome Aggregation Database) for
population genetics data, variant frequencies, and gene constraint metrics
using GraphQL.
"""

import hashlib
import json
import random
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Optional, Tuple

import requests

from .base_tool import BaseTool
from .frequency_evidence import store_frequency_observation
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


def _dataset_family(dataset: Optional[str]) -> Tuple[str, Optional[Tuple[str, ...]]]:
    """Return (reference assembly, callsets carried) for a gnomAD dataset id."""
    key = (dataset or "").lower()
    for prefix, assembly, callsets in _DATASET_FAMILIES:
        if key.startswith(prefix):
            return assembly, callsets
    return _DEFAULT_ASSEMBLY, None


def resolve_dataset_assembly(dataset: Optional[str]) -> str:
    """Map a gnomAD dataset id to the reference assembly it is built on."""
    return _dataset_family(dataset)[0]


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
# a rejected query, and nothing retried. The retry is bounded (three attempts)
# and every outcome names what happened, so a rate limit can never be mistaken
# for "no variant" or "no data".
GNOMAD_MAX_ATTEMPTS = 3
GNOMAD_BACKOFF_SECONDS = 0.5
GNOMAD_MAX_RETRY_AFTER_SECONDS = 30.0
GNOMAD_RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_TRANSIENT_EXCEPTIONS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
)
_NOT_FOUND_MESSAGE = "Variant not found"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_retry_after(
    value: Any, now: Optional[datetime] = None
) -> Tuple[Optional[float], Optional[str]]:
    """Seconds to wait per a ``Retry-After`` header, and which syntax it used.

    RFC 9110 allows either delay-seconds or an HTTP-date. Returns
    ``(seconds, "seconds" | "http_date")``, with seconds clamped at zero (a
    date in the past asks for no wait), or ``(None, None)`` when the header is
    absent or cannot be read.
    """
    if value is None:
        return None, None
    text = str(value).strip()
    if not text:
        return None, None
    try:
        return max(0.0, float(text)), "seconds"
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None, None
    if when is None:
        return None, None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    current = now or _utcnow()
    return max(0.0, (when - current).total_seconds()), "http_date"


def _retry_decision(response: Any, attempt: int) -> Dict[str, Any]:
    """How long to wait before the next attempt, and on what basis.

    A readable ``Retry-After`` is honoured but capped: the sleep happens outside
    the per-request timeout, so a server asking for an hour must not hold the
    caller for an hour. ``retry_after_capped`` records that the wait was cut.
    Without a usable header the wait is the exponential backoff, as before.
    """
    try:
        header = (getattr(response, "headers", None) or {}).get("Retry-After")
    except Exception:  # noqa: BLE001 - never raise from an error path
        header = None
    seconds, kind = parse_retry_after(header)
    decision: Dict[str, Any] = {
        "retry_after_seconds": seconds,
        "retry_after_format": kind,
        "retry_after_capped": False,
    }
    if kind is None:
        wait = GNOMAD_BACKOFF_SECONDS * (2**attempt)
    else:
        decision["retry_after_capped"] = seconds > GNOMAD_MAX_RETRY_AFTER_SECONDS
        wait = min(seconds, GNOMAD_MAX_RETRY_AFTER_SECONDS)
    # A little jitter so retried clients do not return in lockstep.
    decision["waited_seconds"] = wait + random.uniform(
        0.0, GNOMAD_BACKOFF_SECONDS * 0.25
    )
    return decision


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

    def _post(self, payload, use_retry=False):
        return self.session.post(self.endpoint_url, json=payload, timeout=self.timeout)

    def _send(self, payload, use_retry=False):
        """POST once, retrying rate limits and transient failures a bounded number of times.

        Returns ``(response, retry)`` on any HTTP status. When the attempts run
        out on a connection error or timeout the exception is returned in place
        of the response, so the caller reports a transport failure rather than
        an empty answer. ``use_retry`` is accepted for backwards compatibility:
        the bounded policy now applies to every call, opt-in or not.
        """
        attempts = max(1, int(self.max_attempts))
        retry: Dict[str, Any] = {
            "attempts": 0,
            "max_attempts": attempts,
            "exhausted": False,
            "status_codes": [],
            "retry_after_seconds": None,
            "retry_after_format": None,
            "retry_after_capped": False,
            "waited_seconds": None,
        }
        for attempt in range(attempts):
            retry["attempts"] = attempt + 1
            try:
                response = self._post(payload, use_retry=use_retry)
            except requests.exceptions.RequestException as exc:
                # Only a dropped connection or a timeout is worth another
                # attempt; a malformed URL fails the same way every time.
                transient = isinstance(exc, _TRANSIENT_EXCEPTIONS)
                retry["status_codes"].append(None)
                if transient and attempt < attempts - 1:
                    retry.update(_retry_decision(None, attempt))
                    time.sleep(retry["waited_seconds"])
                    continue
                retry["exhausted"] = transient
                return exc, retry
            code = getattr(response, "status_code", None)
            retry["status_codes"].append(code)
            if code not in GNOMAD_RETRY_STATUSES:
                return response, retry
            if attempt == attempts - 1:
                retry["exhausted"] = True
                return response, retry
            retry.update(_retry_decision(response, attempt))
            time.sleep(retry["waited_seconds"])
        return None, retry  # pragma: no cover - unreachable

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
        errors = result.get("errors") if isinstance(result, dict) else None
        if errors:
            first = errors[0] if isinstance(errors, list) and errors else None
            msg = first.get("message") if isinstance(first, dict) else None
            msg = msg or "gnomAD GraphQL query returned errors"
            return self._error(
                msg,
                url=url,
                status_code=status_code,
                detail=errors[:3],
                error_code="not_found"
                if msg == _NOT_FOUND_MESSAGE
                else "graphql_error",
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
        retried = retry["attempts"] > 1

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
    """

    def __init__(self, tool_config):
        super().__init__(tool_config)
        fields_cfg = tool_config.get("fields", {}) or {}
        self.variable_map = fields_cfg.get("variable_map", {}) or {}
        self.default_variables = fields_cfg.get("default_variables", {}) or {}
        self.derived_variables = fields_cfg.get("derived_variables", {}) or {}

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
        # Merge defaults + map argument names to GraphQL variables
        variables: Dict[str, Any] = dict(self.default_variables)
        for k, v in (arguments or {}).items():
            if v is None:
                continue
            variables[self.variable_map.get(k, k)] = v
        self._apply_derived_variables(variables)
        result = super().run(variables)
        # Disclose the callset that answered. `svDataset` is covered too because
        # the SV tools derive it rather than taking it from the caller, so it is
        # the least visible dataset choice in the family.
        dataset = variables.get("dataset") or variables.get("svDataset")
        data = result.get("data")
        if dataset and isinstance(data, dict):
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
        return result


@register_tool("gnomADGetVariantPopulations")
class gnomADGetVariantPopulations(gnomADGraphQLTool):
    """
    Get per-ancestry (population-stratified) allele frequencies for a variant.

    The gnomAD API returns per-population `ac` and `an` only; this tool computes
    `af = ac / an` (guarding `an == 0` -> `af = None`) and separates the rows by
    genome vs exome callset.
    """

    def __init__(self, tool_config):
        super().__init__(tool_config)
        if not self.query_schema:
            self.query_schema = (
                "query($variantId: String!, $dataset: DatasetId!) { "
                "variant(variantId: $variantId, dataset: $dataset) { "
                "variant_id chrom pos ref alt rsid "
                "genome { ac an populations { id ac an } } "
                "exome { ac an populations { id ac an } } } }"
            )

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
            "dataset_release": {"gnomad_r4": "4.1"}.get(dataset),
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
                "schema_url": (
                    "https://github.com/broadinstitute/gnomad-browser/blob/main/"
                    "graphql-api/src/graphql/types/variant.graphql"
                ),
            },
        }
        observation["observation_id"] = self._observation_id(observation)
        store_frequency_observation(observation)
        return observation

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

    def run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Fetch a variant's per-ancestry allele frequencies."""
        arguments = arguments or {}
        variant_id = arguments.get("variant_id")
        if not variant_id:
            return {"status": "error", "error": "variant_id is required", "data": None}

        dataset = arguments.get("dataset") or "gnomad_r4"
        include_frequency_evidence = bool(
            arguments.get("include_frequency_evidence", False)
        )
        query_schema = self.query_schema
        if include_frequency_evidence:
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
        graphql_args = {"variantId": variant_id, "dataset": dataset}

        result = gnomADGraphQLTool.run(
            self,
            graphql_args,
            query_schema=query_schema,
            use_retry=include_frequency_evidence,
        )
        if result.get("status") != "success":
            return result

        variant = (result.get("data") or {}).get("variant")
        if not variant:
            return {
                "status": "error",
                "error": f"No variant found for variant_id '{variant_id}' in dataset '{dataset}'",
                "url": result.get("url"),
                "status_code": 200,
                "detail": None,
                "data": None,
                "error_code": "not_found",
                "retryable": False,
            }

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
        data.update(describe_dataset(dataset, data))
        if include_frequency_evidence:
            observations = [
                self._frequency_observation(
                    variant, dataset, callset, result.get("url")
                )
                for callset in ("joint", "genome", "exome")
            ]
            data["frequency_evidence"] = [
                observation for observation in observations if observation is not None
            ]

        response = {
            "status": "success",
            "data": data,
            "url": result.get("url"),
        }
        if "retry" in result:
            response["retry"] = result["retry"]
        return response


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
