# mygene_tool.py
"""
MyGene.info API tool for ToolUniverse.

MyGene.info is a high-performance gene annotation service providing
access to gene information from 30+ sources for 22M+ genes across 22K+ species.

API Documentation: https://mygene.info/doc
"""

import re
import socket
import time
from datetime import datetime, timezone
from typing import Dict, Any, Optional, List, Tuple
from urllib.parse import urlparse

import requests
from .base_tool import BaseTool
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
)
from .tool_registry import register_tool

# Base URL for MyGene.info API v3
MYGENE_BASE_URL = "https://mygene.info/v3"
BIOTHINGS_MAX_PAGE_SIZE = 1000
BIOTHINGS_MAX_RESULT_WINDOW = 10000


def _validate_query_page(arguments: Dict[str, Any]) -> tuple[int, int, Optional[str]]:
    """Validate the page supported by BioThings Elasticsearch-backed APIs."""

    size = arguments.get("size", 10)
    offset = arguments.get("offset", 0)
    if size is None:
        size = 10
    if offset is None:
        offset = 0
    if (
        isinstance(size, bool)
        or not isinstance(size, int)
        or not 1 <= size <= BIOTHINGS_MAX_PAGE_SIZE
    ):
        return 0, 0, "size must be an integer between 1 and 1000"
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return 0, 0, "offset must be a non-negative integer"
    if offset + size > BIOTHINGS_MAX_RESULT_WINDOW:
        return (
            0,
            0,
            "offset + size must not exceed the BioThings result window of 10000; "
            "narrow the query to retrieve matches beyond that window",
        )
    return size, offset, None


def _paged_query_result(
    payload: Dict[str, Any], *, offset: int, limit: int, source: str
) -> Dict[str, Any]:
    """Wrap a BioThings query response with explicit reachable-page metadata."""

    hits = payload.get("hits", []) if isinstance(payload, dict) else []
    total = payload.get("total") if isinstance(payload, dict) else None
    returned = len(hits)
    accessible_results = (
        min(total, BIOTHINGS_MAX_RESULT_WINDOW) if isinstance(total, int) else None
    )
    has_more = (
        isinstance(accessible_results, int) and offset + returned < accessible_results
    )
    upstream_truncated = isinstance(total, int) and total > BIOTHINGS_MAX_RESULT_WINDOW
    warning = None
    if upstream_truncated:
        warning = (
            f"The query has {total} matches, but this BioThings endpoint exposes "
            f"only the first {BIOTHINGS_MAX_RESULT_WINDOW} through offset pagination. "
            "Narrow or partition the query to retrieve additional matches."
        )
    return {
        "status": "success",
        "data": payload,
        "metadata": {
            "source": source,
            "total_results": total,
            "accessible_results": accessible_results,
            "returned": returned,
            "offset": offset,
            "limit": limit,
            "has_more": has_more,
            "truncated": has_more,
            "next_offset": offset + returned if has_more else None,
            "upstream_truncated": upstream_truncated,
            "all_results_reachable": not upstream_truncated,
            "warning": warning,
        },
    }


# An rsID resolves in either assembly and to any number of records; an HGVS id
# does neither. Several MyVariant behaviours below fork on this distinction.
RSID_PATTERN = re.compile(r"^rs\d+$", re.IGNORECASE)

MYVARIANT_BACKOFF_SCHEDULE: Tuple[float, ...] = DEFAULT_BACKOFF_SCHEDULE
MYVARIANT_MAX_ATTEMPTS = len(MYVARIANT_BACKOFF_SCHEDULE) + 1
MYVARIANT_RETRY_BUDGET_SECONDS = DEFAULT_RETRY_BUDGET_SECONDS
MYVARIANT_RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_MYVARIANT_TRANSIENT_EXCEPTIONS = (requests.exceptions.Timeout,)

# Verified positive-control queries per assembly for MyVariant_query_variants.
MYVARIANT_POSITIVE_CONTROLS: Dict[str, Dict[str, str]] = {
    "hg38": {
        "query": "dbsnp.rsid:rs1801133",
        "expected_id": "chr1:g.11796321G>A",
    },
    "hg19": {
        "query": "dbsnp.rsid:rs1801133",
        "expected_id": "chr1:g.11856378G>A",
    },
}

MYVARIANT_SELF_TEST_CACHE = PositiveControlCache(
    ttl_seconds=DEFAULT_SELF_TEST_TTL_SECONDS
)

# Structured query patterns for distinguishing identifier/fielded lookups from
# free-text searches (whose zero-hit outcome is distinct from variant absence).
_STRUCTURED_MYVARIANT_QUERY_RE = re.compile(
    r"^(?:"
    r"rs\d+"
    r"|chr(?:[0-9]{1,2}|X|Y|M|MT):(?:g\.|m\.|\d+)"
    r"|[A-Za-z0-9_.-]+:\S+"
    r"|(?:clinvar\.|VCV)0*[1-9][0-9]*"
    r")$",
    re.IGNORECASE,
)


def _myvariant_utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _myvariant_monotonic() -> float:
    return time.monotonic()


def _is_structured_myvariant_query(query: str) -> bool:
    """True when `query` is a structured identifier or fielded BioThings query."""
    stripped = (query or "").strip()
    if not stripped:
        return False
    if ":" in stripped and not any(ch.isspace() for ch in stripped):
        return True
    return bool(_STRUCTURED_MYVARIANT_QUERY_RE.match(stripped))


# --- MyVariant transport failures --------------------------------------------
#
# MyVariant.info is reached over HTTPS at one fixed host, and every failure
# below the HTTP layer used to come back as one string, "MyVariant.info API
# request failed: ...". A report of
#
#   certificate verify failed: Hostname mismatch, certificate is not valid
#   for 'myvariant.info'
#
# was therefore indistinguishable from a timeout or a reset, and nothing in
# the receipt named the host or the assembly the request had been bound to.
# That report could not be reproduced afterwards: on 2026-12-07 the public
# endpoint served a valid certificate for myvariant.info and *.myvariant.info
# (Amazon RSA 2048 M01, valid 2026-09-06 to 2027-03-22, verify code 0). That
# is exactly why the failure needs its own code with the request host beside
# it -- the next occurrence has to be recognisable from the receipt alone.
#
# What is deliberately not done: TLS verification is never disabled, the
# endpoint is never swapped for another host or for plain HTTP, and nothing is
# retried over an insecure channel. A certificate that does not verify is a
# fact about the path between this deployment and the host, and bypassing it
# would return data whose provenance could not be vouched for.

MYVARIANT_TLS_ERROR = "tls_error"

# Why an HTTPS endpoint could not be reached securely, in order of specificity.
MYVARIANT_TLS_REASONS = (
    "certificate_hostname_mismatch",
    "certificate_verify_failed",
    "tls_handshake_failed",
    "hostname_resolution_failed",
)

_TLS_HINTS = {
    "certificate_hostname_mismatch": (
        "The certificate served for {host} does not name that host, so the "
        "connection was not trusted and no data was returned. TLS verification is "
        "never disabled and the endpoint is never swapped. From the SAME deployment, "
        "compare the certificate with the host: openssl s_client -connect {host}:443 "
        "-servername {host} </dev/null | openssl x509 -noout -subject -issuer -dates "
        "-ext subjectAltName -- then check the proxy, VPN or DNS path the server uses."
    ),
    "certificate_verify_failed": (
        "The certificate chain from {host} did not verify here (expired, self-signed, "
        "untrusted or re-signed by an intercepting proxy, or a CA missing from this "
        "environment). TLS verification is never disabled and the endpoint is never "
        "swapped. From the SAME deployment inspect the chain: openssl s_client -connect "
        "{host}:443 -servername {host} -showcerts </dev/null | openssl x509 -noout "
        "-subject -issuer -dates -- and check which CA bundle the server process uses."
    ),
    "tls_handshake_failed": (
        "The TLS handshake with {host} failed (for example a protocol version error or "
        "a connection closed mid-handshake). TLS verification is never disabled and "
        "the endpoint is never swapped. Check the proxy, VPN or firewall between this "
        "deployment and {host}."
    ),
    "hostname_resolution_failed": (
        "{host} could not be resolved from this deployment, so no request was made. "
        "Check DNS, and any proxy or VPN the server uses, from the SAME environment."
    ),
}

# Text markers of a name-resolution failure, read only when the exception
# chain does not already say so (requests wraps urllib3's NameResolutionError,
# which wraps socket.gaierror).
_NAME_RESOLUTION_MARKERS = (
    "failed to resolve",
    "nameresolutionerror",
    "nodename nor servname provided",
    "getaddrinfo failed",
    "name resolution",
    "no address associated with hostname",
)


def _request_host(base_url: str) -> str:
    """The host a request is sent to."""
    return urlparse(base_url).hostname or base_url


def _is_name_resolution_failure(exc: BaseException) -> bool:
    """True when a connection error is about resolving the host, not reaching it."""
    pending = [exc]
    seen = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, socket.gaierror) or type(current).__name__ in {
            "NameResolutionError",
            "gaierror",
        }:
            return True
        pending.extend(
            arg
            for arg in getattr(current, "args", ())
            if isinstance(arg, BaseException)
        )
        for attribute in ("reason", "__cause__", "__context__"):
            nested = getattr(current, attribute, None)
            if isinstance(nested, BaseException):
                pending.append(nested)
    text = str(exc).lower()
    return any(marker in text for marker in _NAME_RESOLUTION_MARKERS)


def classify_myvariant_failure(exc: BaseException) -> Tuple[str, Optional[str]]:
    """``(error_code, reason)`` for a failed MyVariant request.

    ``tls_error`` is the code for every failure that keeps the HTTPS endpoint
    from being reached securely, and ``reason`` keeps those apart: a
    certificate that does not name the host, one that does not verify, a
    handshake that fails, or a host that cannot be resolved at all. Every
    other request failure gets a plain code and no reason.
    """
    if isinstance(exc, requests.exceptions.SSLError):
        text = str(exc).lower()
        if "hostname mismatch" in text or "certificate is not valid for" in text:
            return MYVARIANT_TLS_ERROR, "certificate_hostname_mismatch"
        if "certificate_verify_failed" in text:
            return MYVARIANT_TLS_ERROR, "certificate_verify_failed"
        return MYVARIANT_TLS_ERROR, "tls_handshake_failed"
    if isinstance(exc, requests.exceptions.ConnectionError) and (
        _is_name_resolution_failure(exc)
    ):
        return MYVARIANT_TLS_ERROR, "hostname_resolution_failed"
    # ConnectTimeout is both a ConnectionError and a Timeout: it is a timeout.
    if isinstance(exc, requests.exceptions.Timeout):
        return "timeout", None
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "connection_error", None
    if isinstance(exc, requests.exceptions.HTTPError):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status == 429:
            return "rate_limited", None
        return "http_error", None
    # A 200 whose body is not JSON (a maintenance page, a truncated reply).
    # Checked by class and not as a ValueError: InvalidURL is a ValueError too.
    if isinstance(exc, requests.exceptions.JSONDecodeError):
        return "invalid_response", None
    return "request_failed", None


def _myvariant_failure(
    exc: BaseException, label: str, base_url: str, message: Optional[str] = None
) -> Dict[str, Any]:
    """The failure envelope for one MyVariant request.

    The assembly label the request was bound to is kept, so a failure can never
    be read in another frame, and the request host is named so a certificate
    or hostname problem can be checked against the right machine.
    """
    code, reason = classify_myvariant_failure(exc)
    host = _request_host(base_url)
    error: Dict[str, Any] = {
        "status": "error",
        "coordinate_assembly": label,
        "error": message or f"MyVariant.info API request failed: {str(exc)}",
        "error_code": code,
        "request_host": host,
    }
    if reason is not None:
        error["reason"] = reason
        error["hint"] = _TLS_HINTS[reason].format(host=host)
    return error


@register_tool("MyGeneTool")
class MyGeneTool(BaseTool):
    """
    Tool for querying MyGene.info API.

    MyGene.info provides gene annotation data from 30+ sources including
    Entrez Gene, Ensembl, UniProt, HGNC, and more.

    No authentication required. Free for academic/research use.
    """

    def __init__(self, tool_config: Dict[str, Any]):
        super().__init__(tool_config)
        self.timeout = tool_config.get("timeout", 30)
        # Get the operation type from config
        self.operation = tool_config.get("fields", {}).get("operation", "query")

    def run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute the MyGene.info API call."""
        operation = self.operation

        if operation == "query":
            return self._query_genes(arguments)
        elif operation == "get_gene":
            return self._get_gene(arguments)
        elif operation == "query_batch":
            return self._query_batch(arguments)
        else:
            return {"status": "error", "error": f"Unknown operation: {operation}"}

    def _query_genes(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Query genes by keyword, symbol, or other identifiers.

        Endpoint: GET /query
        """
        query = arguments.get("query", "")
        species = arguments.get("species", "human")
        fields = arguments.get("fields", "symbol,name,entrezgene,ensembl.gene")
        sort = arguments.get("sort")
        limit, offset, page_error = _validate_query_page(arguments)

        if not query:
            return {"status": "error", "error": "Query parameter is required"}
        if page_error:
            return {"status": "error", "error": page_error}

        params = {
            "q": query,
            "species": species,
            "fields": fields,
            "size": limit,
            "from": offset,
        }
        if sort:
            params["sort"] = sort

        try:
            response = requests.get(
                f"{MYGENE_BASE_URL}/query", params=params, timeout=self.timeout
            )
            response.raise_for_status()
            return _paged_query_result(
                response.json(), offset=offset, limit=limit, source="MyGene.info"
            )
        except requests.RequestException as e:
            return {
                "status": "error",
                "error": f"MyGene.info API request failed: {str(e)}",
            }

    def _get_gene(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Get detailed gene annotation by gene ID.

        Endpoint: GET /gene/<geneid>
        """
        gene_id = arguments.get("gene_id", "")
        fields = arguments.get(
            "fields", "symbol,name,entrezgene,ensembl,summary,generif,pathway"
        )

        if not gene_id:
            return {"status": "error", "error": "gene_id parameter is required"}

        params = {"fields": fields}

        try:
            response = requests.get(
                f"{MYGENE_BASE_URL}/gene/{gene_id}", params=params, timeout=self.timeout
            )
            response.raise_for_status()
            return {"status": "success", "data": response.json()}
        except requests.RequestException as e:
            return {
                "status": "error",
                "error": f"MyGene.info API request failed: {str(e)}",
            }

    def _query_batch(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Query multiple genes at once using POST.

        Endpoint: POST /query
        """
        gene_ids = arguments.get("gene_ids", [])
        fields = arguments.get("fields", "symbol,name,entrezgene")
        species = arguments.get("species", "human")

        if not gene_ids:
            return {
                "status": "error",
                "error": "gene_ids parameter is required (list of gene IDs)",
            }

        # Convert list to comma-separated string if needed
        if isinstance(gene_ids, list):
            gene_ids_str = ",".join(str(g) for g in gene_ids)
        else:
            gene_ids_str = str(gene_ids)

        data = {
            "q": gene_ids_str,
            "scopes": "entrezgene,ensembl.gene,symbol",
            "species": species,
            "fields": fields,
        }

        try:
            response = requests.post(
                f"{MYGENE_BASE_URL}/query", data=data, timeout=self.timeout
            )
            response.raise_for_status()
            return {"status": "success", "data": {"results": response.json()}}
        except requests.RequestException as e:
            return {
                "status": "error",
                "error": f"MyGene.info API request failed: {str(e)}",
            }


@register_tool("MyVariantTool")
class MyVariantTool(BaseTool):
    """
    Tool for querying MyVariant.info API.

    MyVariant.info provides variant annotation data from 19+ sources
    for 400M+ human variants.

    No authentication required. Free for academic/research use.
    """

    MYVARIANT_BASE_URL = "https://myvariant.info/v1"

    # MyVariant.info serves every genomic coordinate in a reference assembly
    # that its payload never names, and the one it defaults to is GRCh37/hg19:
    # rs4244285 comes back as chr10:g.96541616G>C, about 1.76 Mb from the
    # chr10:g.94781859G>C that Ensembl and gnomAD report for the same variant on
    # GRCh38. An unlabelled coordinate is exactly the value that ends up pasted
    # into a report beside a GRCh38 one, so every response now carries
    # `coordinate_assembly`, spelling out both nomenclatures because clinicians
    # read "GRCh37" where pipelines write "hg19". The default stays "hg19" so
    # callers who never pass `assembly` get precisely the frame they got before.
    # The label sits beside `status`/`data` rather than inside `data`, because
    # `data` is MyVariant's own payload and must stay untouched -- and for
    # /variant/<rsid> it is sometimes a list, with nowhere to put a key at all.
    ASSEMBLY_LABELS = {"hg19": "hg19 (GRCh37)", "hg38": "hg38 (GRCh38)"}

    # Field roots that locate or identify a variant rather than annotate it. A
    # record carrying only these is a stub, which is the state
    # _sibling_annotation_records cross-checks. Missing a root from this list
    # only costs the bonus lookup -- the primary answer is unaffected either
    # way -- so it is deliberately a short list of the common locator fields
    # rather than an exhaustive one.
    IDENTITY_FIELD_ROOTS = frozenset(
        {
            "_id",
            "_score",
            "_version",
            "_license",
            "dbsnp",
            "chrom",
            "vcf",
            "hg19",
            "hg38",
            "observed",
        }
    )

    def __init__(self, tool_config: Dict[str, Any]):
        super().__init__(tool_config)
        self.timeout = tool_config.get("timeout", 30)
        self.operation = tool_config.get("fields", {}).get("operation", "query")
        self.max_attempts = MYVARIANT_MAX_ATTEMPTS
        self.retry_budget_seconds = MYVARIANT_RETRY_BUDGET_SECONDS

    def _get_with_retry(
        self, url: str, *, params: Dict[str, Any]
    ) -> Tuple[Any, Dict[str, Any]]:
        """GET with bounded 429/transient retry honoring Retry-After and budget."""
        return execute_with_retry(
            lambda: requests.get(url, params=params, timeout=self.timeout),
            retry_statuses=MYVARIANT_RETRY_STATUSES,
            transient_exceptions=_MYVARIANT_TRANSIENT_EXCEPTIONS,
            backoff_schedule=MYVARIANT_BACKOFF_SCHEDULE,
            max_attempts=self.max_attempts,
            budget_seconds=self.retry_budget_seconds,
            sleep_fn=lambda seconds: time.sleep(seconds),
            monotonic_fn=lambda: _myvariant_monotonic(),
            utcnow_fn=lambda: _myvariant_utcnow(),
        )

    def _run_query_self_test(self, assembly: str) -> Dict[str, Any]:
        """Run or reuse the 5-minute TTL positive-control self-test for /query."""
        control = MYVARIANT_POSITIVE_CONTROLS.get(assembly)
        if not control:
            return {
                "passed": False,
                "cached": False,
                "error_code": "self_test_unconfigured",
                "error": f"No verified positive control configured for MyVariant assembly '{assembly}'.",
                "assembly": assembly,
            }

        cache_key = (self.MYVARIANT_BASE_URL, "query", assembly)
        control_query = control["query"]
        expected_id = control["expected_id"]

        def _probe() -> Dict[str, Any]:
            params: Dict[str, Any] = {
                "q": control_query,
                "fields": "_id,dbsnp.rsid",
                "size": 10,
                "from": 0,
            }
            params.update(self._assembly_params(assembly))
            response, retry = self._get_with_retry(
                f"{self.MYVARIANT_BASE_URL}/query", params=params
            )
            retried = retry["attempts"] > 1
            base: Dict[str, Any] = {
                "assembly": assembly,
                "control_query": control_query,
                "expected_id": expected_id,
            }
            if retried:
                base["retry"] = retry

            if isinstance(response, BaseException):
                code, reason = classify_myvariant_failure(response)
                base.update(
                    passed=False,
                    error_code=code,
                    error=f"MyVariant positive-control self-test failed: {response}",
                )
                if reason is not None:
                    base["reason"] = reason
                return base

            status_code = getattr(response, "status_code", None)
            try:
                response.raise_for_status()
                payload = response.json()
            except requests.RequestException as exc:
                code, reason = classify_myvariant_failure(exc)
                base.update(
                    passed=False,
                    error_code=code,
                    status_code=status_code,
                    error=f"MyVariant positive-control self-test failed: {exc}",
                )
                if reason is not None:
                    base["reason"] = reason
                return base
            except ValueError as exc:
                base.update(
                    passed=False,
                    error_code="invalid_response",
                    status_code=status_code,
                    error=f"MyVariant positive-control self-test returned invalid JSON: {exc}",
                )
                return base

            hits = payload.get("hits") if isinstance(payload, dict) else None
            if not isinstance(hits, list):
                base.update(
                    passed=False,
                    error_code="invalid_response",
                    status_code=status_code,
                    error="MyVariant positive-control self-test returned no hits list",
                )
                return base

            hit_ids = [
                h.get("_id") for h in hits if isinstance(h, dict) and h.get("_id")
            ]
            if expected_id not in hit_ids:
                base.update(
                    passed=False,
                    error_code="self_test_mismatch",
                    status_code=status_code,
                    error=(
                        f"MyVariant positive-control self-test for {assembly} expected "
                        f"'{expected_id}' among hits for '{control_query}', got {hit_ids!r}."
                    ),
                    returned_ids=hit_ids[:10],
                )
                return base

            base.update(
                passed=True,
                matched_id=expected_id,
                hit_count=len(hits),
            )
            return base

        return MYVARIANT_SELF_TEST_CACHE.ensure(cache_key, _probe)

    def run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute the MyVariant.info API call."""
        operation = self.operation

        if operation == "query":
            return self._query_variants(arguments)
        elif operation == "get_variant":
            return self._get_variant(arguments)
        else:
            return {"status": "error", "error": f"Unknown operation: {operation}"}

    def _resolve_assembly(self, arguments: Dict[str, Any]):
        """Validate the `assembly` argument; returns ``(assembly, error)``."""
        assembly = str(arguments.get("assembly") or "hg19").strip().lower()
        if assembly not in self.ASSEMBLY_LABELS:
            return None, {
                "status": "error",
                "error": (
                    f"Unknown assembly '{assembly}'. Supported assemblies: "
                    f"{', '.join(sorted(self.ASSEMBLY_LABELS))}."
                ),
            }
        return assembly, None

    @staticmethod
    def _assembly_params(assembly: str) -> Dict[str, str]:
        """Upstream query parameters selecting `assembly`.

        Empty for hg19: MyVariant already treats a missing `assembly` as hg19,
        so omitting it keeps the default request -- and therefore the default
        response -- byte-identical to what it was before this parameter existed.
        """
        return {} if assembly == "hg19" else {"assembly": assembly}

    def _query_variants(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Query variants by various criteria.

        Endpoint: GET /query
        """
        submitted_query = arguments.get("query", "")
        fields = arguments.get("fields", "dbsnp,clinvar,cadd,gnomad_genome")
        sort = arguments.get("sort")
        limit, offset, page_error = _validate_query_page(arguments)

        if not submitted_query or not str(submitted_query).strip():
            return {
                "status": "error",
                "lookup_status": LOOKUP_STATUS_INVALID_QUERY,
                "error_code": "invalid_query",
                "error": "Query parameter is required",
                "query": {
                    "submitted_query": submitted_query,
                    "effective_query": None,
                    "assembly": arguments.get("assembly") or "hg19",
                },
            }
        if page_error:
            return {
                "status": "error",
                "lookup_status": LOOKUP_STATUS_INVALID_QUERY,
                "error_code": "invalid_query",
                "error": page_error,
                "query": {
                    "submitted_query": submitted_query,
                    "effective_query": str(submitted_query).strip(),
                    "assembly": arguments.get("assembly") or "hg19",
                },
            }

        assembly, error = self._resolve_assembly(arguments)
        if error:
            return {
                **error,
                "lookup_status": LOOKUP_STATUS_INVALID_QUERY,
                "error_code": "invalid_assembly",
                "query": {
                    "submitted_query": submitted_query,
                    "effective_query": str(submitted_query).strip(),
                    "assembly": arguments.get("assembly"),
                },
            }

        label = self.ASSEMBLY_LABELS[assembly]
        effective_query = str(submitted_query).strip()
        # BioThings treats a bare accession as text. Translate only standalone
        # ClinVar aliases and leave the rest of its query syntax intact.
        clinvar_id = re.fullmatch(
            r"(?:clinvar\.|VCV)0*([1-9][0-9]*)", effective_query, re.IGNORECASE
        )
        if clinvar_id:
            effective_query = f"clinvar.variant_id:{clinvar_id[1]}"

        is_structured = _is_structured_myvariant_query(effective_query)
        query_identity = {
            "submitted_query": submitted_query,
            "effective_query": effective_query,
            "assembly": assembly,
            "coordinate_assembly": label,
            "query_type": "structured" if is_structured else "free_text",
            "fields": fields,
            "size": limit,
            "offset": offset,
        }

        self_test = self._run_query_self_test(assembly)
        if not self_test.get("passed"):
            st_code = self_test.get("error_code") or "self_test_failed"
            is_rate_limited = st_code == "rate_limited"
            failure = {
                "status": "error",
                "coordinate_assembly": label,
                "lookup_status": (
                    LOOKUP_STATUS_RATE_LIMITED
                    if is_rate_limited
                    else LOOKUP_STATUS_SERVICE_ERROR
                ),
                "error_code": st_code,
                "error": self_test.get("error")
                or "MyVariant positive-control self-test failed; refusing to report not_found",
                "request_host": _request_host(self.MYVARIANT_BASE_URL),
                "query": query_identity,
                "self_test": self_test,
            }
            if "retry" in self_test:
                failure["retry"] = self_test["retry"]
            return failure

        params = {
            "q": effective_query,
            "fields": fields,
            "size": limit,
            "from": offset,
        }
        if sort:
            params["sort"] = sort
        params.update(self._assembly_params(assembly))

        response, retry = self._get_with_retry(
            f"{self.MYVARIANT_BASE_URL}/query", params=params
        )
        retried = retry["attempts"] > 1 or bool(retry.get("budget_exceeded"))

        if isinstance(response, BaseException):
            failure = self._failure(response, label)
            failure["query"] = query_identity
            failure["lookup_status"] = (
                LOOKUP_STATUS_RATE_LIMITED
                if failure.get("error_code") == "rate_limited"
                else LOOKUP_STATUS_SERVICE_ERROR
            )
            if retried:
                failure["retry"] = retry
            return failure

        status_code = getattr(response, "status_code", None)
        try:
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as e:
            failure = self._failure(e, label)
            failure["query"] = query_identity
            if status_code == 400:
                failure["error_code"] = "invalid_query"
                failure["lookup_status"] = LOOKUP_STATUS_INVALID_QUERY
            elif status_code == 429 or failure.get("error_code") == "rate_limited":
                failure["error_code"] = "rate_limited"
                failure["lookup_status"] = LOOKUP_STATUS_RATE_LIMITED
            else:
                failure["lookup_status"] = LOOKUP_STATUS_SERVICE_ERROR
            if retried:
                failure["retry"] = retry
            return failure
        except ValueError as e:
            failure = {
                "status": "error",
                "coordinate_assembly": label,
                "lookup_status": LOOKUP_STATUS_SERVICE_ERROR,
                "error_code": "invalid_response",
                "error": f"MyVariant.info API returned invalid JSON: {e}",
                "request_host": _request_host(self.MYVARIANT_BASE_URL),
                "query": query_identity,
            }
            if retried:
                failure["retry"] = retry
            return failure

        if (
            not isinstance(payload, dict)
            or payload.get("error")
            or payload.get("errors")
            or not isinstance(payload.get("hits"), list)
            or type(payload.get("total")) is not int
            or payload["total"] < len(payload["hits"])
            or any(not isinstance(hit, dict) or not hit for hit in payload["hits"])
        ):
            failure = {
                "status": "error",
                "coordinate_assembly": label,
                "lookup_status": LOOKUP_STATUS_SERVICE_ERROR,
                "error_code": "invalid_response",
                "error": "MyVariant.info API returned an invalid hits or total",
                "request_host": _request_host(self.MYVARIANT_BASE_URL),
                "query": query_identity,
            }
            if retried:
                failure["retry"] = retry
            return failure

        result = _paged_query_result(
            payload,
            offset=offset,
            limit=limit,
            source="MyVariant.info",
        )
        hits = payload.get("hits", [])
        total = payload.get("total")
        has_hits = len(hits) > 0 or (isinstance(total, int) and total > 0)

        if has_hits:
            lookup_status = LOOKUP_STATUS_FOUND
        elif is_structured and status_code == 200:
            # Never report a negative (`not_found`) without a valid positive check.
            lookup_status = LOOKUP_STATUS_NOT_FOUND
        else:
            # Free-text zero-hit search is distinct from variant absence.
            lookup_status = LOOKUP_STATUS_INVALID_QUERY

        envelope: Dict[str, Any] = {
            "coordinate_assembly": label,
            "lookup_status": lookup_status,
            "query": query_identity,
            **result,
        }
        if self_test is not None:
            envelope["self_test"] = self_test
        if not has_hits and not is_structured:
            envelope["zero_hits_distinct_from_absence"] = True
            envelope["error_code"] = "free_text_no_hits"
        if retried:
            envelope["retry"] = retry
        return envelope

    def _declared_fields_default(self) -> str:
        """The `fields` default this tool instance declares in its schema.

        This handler backs both MyVariant_get_variant_annotation and
        MyVariant_get_pathogenicity_scores (both operation="get_variant").
        Read the per-instance declared default instead of hardcoding the
        generic annotation field list for both, or
        MyVariant_get_pathogenicity_scores (whose schema declares a curated
        list of dbnsfp pathogenicity-prediction fields) silently returns
        generic annotation data instead whenever `fields` is omitted.
        """
        return (
            self.tool_config.get("parameter", {})
            .get("properties", {})
            .get("fields", {})
            .get("default", "dbsnp,clinvar,cadd,gnomad_genome,dbnsfp")
        )

    def _get_variant(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Get detailed variant annotation by HGVS ID.

        Endpoint: GET /variant/<hgvsid>
        """
        variant_id = arguments.get("variant_id", "")
        fields = arguments.get("fields", self._declared_fields_default())

        if not variant_id:
            return {
                "status": "error",
                "error": "variant_id parameter is required (HGVS format)",
            }

        assembly, error = self._resolve_assembly(arguments)
        if error:
            return error

        params = {"fields": fields}
        params.update(self._assembly_params(assembly))
        label = self.ASSEMBLY_LABELS[assembly]

        try:
            response = requests.get(
                f"{self.MYVARIANT_BASE_URL}/variant/{variant_id}",
                params=params,
                timeout=self.timeout,
            )
            response.raise_for_status()
            # Read inside the guard: a 200 whose body is not JSON is a failed
            # request too and keeps its assembly label like any other, instead
            # of escaping as an uncaught exception.
            payload = response.json()
        except requests.RequestException as e:
            return self._failure(
                e, label, self._get_variant_error(e, variant_id, assembly)
            )

        result = {
            "status": "success",
            "coordinate_assembly": label,
            "data": payload,
        }
        result.update(
            self._sibling_annotation_records(payload, variant_id, fields, assembly)
        )
        return result

    def _failure(
        self, exc: BaseException, label: str, message: Optional[str] = None
    ) -> Dict[str, Any]:
        """The failure envelope: the legacy text, plus a code, the host and the assembly."""
        return _myvariant_failure(exc, label, self.MYVARIANT_BASE_URL, message)

    def _get_variant_error(self, exc: Exception, variant_id: str, assembly: str) -> str:
        """Name the assembly/id mismatch, which is the usual cause of a 404 here.

        /variant/<hgvs> is a verbatim key lookup, not a liftover: MyVariant
        files the GRCh37 and GRCh38 records for one variant under different
        ids, so asking for the hg19 id with assembly=hg38 is a 404 rather than
        a translated answer. A bare "request failed" sends the caller hunting
        for an outage instead of for the id they actually needed.
        """
        message = f"MyVariant.info API request failed: {str(exc)}"
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status == 404 and not RSID_PATTERN.match(variant_id.strip()):
            message += (
                f" No record with id '{variant_id}' exists in "
                f"{self.ASSEMBLY_LABELS[assembly]}. MyVariant looks HGVS ids up "
                "verbatim and never lifts coordinates over, so the id must already "
                "be written in the assembly you asked for. Supply the id for that "
                "assembly, switch `assembly`, or pass the rsID, which resolves in "
                "either."
            )
        return message

    @staticmethod
    def _field_roots(record: Any) -> set:
        """Top-level field names present on one MyVariant record."""
        return set(record) if isinstance(record, dict) else set()

    def _requested_annotation_roots(self, fields: str) -> set:
        """Which of the requested fields would carry an annotation.

        `all` and `*` name no field in particular, so they fall back to the
        list this tool declares: asking MyVariant for everything is still
        asking it for the scores, and treating it as "nothing requested" would
        switch the cross-check off on the broadest possible request.
        """
        text = str(fields).strip().lower()
        if text in ("", "all", "*"):
            text = self._declared_fields_default().lower()
        roots = {part.strip().split(".")[0] for part in text.split(",")}
        return {root for root in roots if root} - self.IDENTITY_FIELD_ROOTS

    def _sibling_annotation_records(
        self, payload: Any, variant_id: str, fields: str, assembly: str
    ) -> Dict[str, Any]:
        """Surface records filed under the same rsID that do carry the data.

        MyVariant can hold several records for one rsID, and /variant/<rsid>
        answers with the highest-scoring one. For rs267606617 that is
        chrMT:m.1555A>G, a dbSNP-only stub, while the CADD score lives on the
        sibling chrMT:g.1555A>G -- so a tool whose whole job is pathogenicity
        scores replied "no scores" for a variant that has one.

        The sibling records are reported alongside the primary one, never in
        place of it: `data` stays exactly what MyVariant resolved, so a caller
        reading it keeps reading the same record it always did.

        The extra request is confined to the case that motivates it -- an rsID
        input whose resolved record carries none of the requested annotation
        fields -- so the common path costs nothing.
        """
        if not RSID_PATTERN.match(variant_id.strip()):
            return {}
        wanted = self._requested_annotation_roots(fields)
        if not wanted:
            return {}

        primary = payload if isinstance(payload, list) else [payload]
        if any(self._field_roots(record) & wanted for record in primary):
            return {}

        # Reuse the /query handler so the assembly rule stays in one place.
        found = self._query_variants(
            {"query": variant_id, "fields": fields, "size": 10, "assembly": assembly}
        )
        try:
            hits = found["data"]["hits"]
        except (KeyError, TypeError):
            # A cross-check is a bonus; failing it must not fail the answer.
            return {}

        primary_ids = {
            record.get("_id") for record in primary if isinstance(record, dict)
        }
        siblings = [
            hit
            for hit in hits
            if isinstance(hit, dict)
            and hit.get("_id") not in primary_ids
            and self._field_roots(hit) & wanted
        ]
        if not siblings:
            return {}

        sibling_ids = [hit["_id"] for hit in siblings]
        resolved = ", ".join(sorted(str(i) for i in primary_ids if i)) or "a record"
        return {
            "sibling_variant_ids_with_requested_fields": sibling_ids,
            "sibling_records_with_requested_fields": siblings,
            "sibling_record_note": (
                f"MyVariant.info files more than one record under {variant_id}. "
                f"/variant/{variant_id} resolves to the highest-scoring one "
                f"({resolved}), which carries none of the requested "
                f"{', '.join(sorted(wanted))} fields, while "
                f"{', '.join(str(i) for i in sibling_ids)} does. `data` is left "
                "exactly as MyVariant returned it; the record(s) carrying the "
                "requested fields are in `sibling_records_with_requested_fields`."
            ),
        }


@register_tool("MyChemTool")
class MyChemTool(BaseTool):
    """
    Tool for querying MyChem.info API.

    MyChem.info provides chemical/drug annotation data from 30+ sources
    for 90M+ chemicals and drugs.

    No authentication required. Free for academic/research use.
    """

    MYCHEM_BASE_URL = "https://mychem.info/v1"

    def __init__(self, tool_config: Dict[str, Any]):
        super().__init__(tool_config)
        self.timeout = tool_config.get("timeout", 30)
        self.operation = tool_config.get("fields", {}).get("operation", "query")

    def run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute the MyChem.info API call."""
        operation = self.operation

        if operation == "query":
            return self._query_chemicals(arguments)
        elif operation == "get_chemical":
            return self._get_chemical(arguments)
        else:
            return {"status": "error", "error": f"Unknown operation: {operation}"}

    def _query_chemicals(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Query chemicals/drugs by name, InChIKey, or other identifiers.

        Endpoint: GET /query
        """
        query = arguments.get("query", "")
        fields = arguments.get("fields", "drugbank,chebi,pubchem,chembl")
        sort = arguments.get("sort")
        limit, offset, page_error = _validate_query_page(arguments)

        if not query:
            return {"status": "error", "error": "Query parameter is required"}
        if page_error:
            return {"status": "error", "error": page_error}

        params = {"q": query, "fields": fields, "size": limit, "from": offset}
        if sort:
            params["sort"] = sort

        try:
            response = requests.get(
                f"{self.MYCHEM_BASE_URL}/query", params=params, timeout=self.timeout
            )
            response.raise_for_status()
            return _paged_query_result(
                response.json(), offset=offset, limit=limit, source="MyChem.info"
            )
        except requests.RequestException as e:
            return {
                "status": "error",
                "error": f"MyChem.info API request failed: {str(e)}",
            }

    def _get_chemical(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Get detailed chemical annotation by InChIKey or other ID.

        Endpoint: GET /chem/<chemid>
        """
        chem_id = arguments.get("chem_id", "")
        fields = arguments.get("fields", "drugbank,chebi,pubchem,chembl,drugcentral")

        if not chem_id:
            return {
                "status": "error",
                "error": "chem_id parameter is required (InChIKey recommended)",
            }

        params = {"fields": fields}

        try:
            response = requests.get(
                f"{self.MYCHEM_BASE_URL}/chem/{chem_id}",
                params=params,
                timeout=self.timeout,
            )
            response.raise_for_status()
            return {"status": "success", "data": response.json()}
        except requests.RequestException as e:
            return {
                "status": "error",
                "error": f"MyChem.info API request failed: {str(e)}",
            }
