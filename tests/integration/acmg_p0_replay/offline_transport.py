"""Offline provider transport for the ACMG P0 end-to-end replay.

This module runs INSIDE the stdio server subprocess of
``tests/integration/test_acmg_p0_replay_stdio.py`` (installed by a short
bootstrap before the installed ``tooluniverse-smcp-stdio`` entry script is
executed), or in-process for dry runs. It replaces
``requests.Session.request`` so that every provider call the tools make is
answered from revision-bound fixtures:

* a routed URL returns a real ``requests.Response`` built from the fixture
  bytes (status, headers and body), so ``.json()``, ``.text``,
  ``.raise_for_status()``, ``.url``, ``.headers`` and -- for the CSpec
  material fetch -- a streaming ``iter_content()`` behave exactly as they do
  against the live provider. The body is marked as already read, so a
  ``stream=True`` consumer receives these exact bytes and the hash it
  computes is the hash of the fixture;
* an UNROUTED URL raises ``requests.exceptions.ConnectionError`` -- the same
  exception a dead network produces -- so a tool discloses a transport
  failure through its own structured channel instead of touching the
  network. The socket guard beneath that makes any non-``requests`` socket
  use fail loudly as well;
* every attempt is appended to ``route_log.jsonl`` in the state directory
  with the URL, the matched route and the response status. The log is the
  audit of which provider routes a replay exercised and how many attempts a
  retry made.

Fixture material (``tests/integration/fixtures/acmg_p0_replay`` plus the
provider-owned ``tests/fixtures/cspec`` and ``tests/fixtures/clinvar``):

* REAL public rule material fetched 2026-12-01: the CSpec index records,
  detail JSON, official pages, assertion methods and the GN003 PVS1
  decision-tree attachment;
* clearly SYNTHETIC provider data: the variant identity, gnomAD answers
  (including persistent 429s, a lookup miss, a 429-then-success sequence)
  and PubMed titles. The gnomAD values for ``1-55039909-TC-T`` are the public
  values recorded in the 2026-11-30 recon.

Nothing here is production code and nothing here is imported by the package
under ``src/``.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import requests
from requests.structures import CaseInsensitiveDict

CSPEC = "https://cspec.genome.network"
CSPEC_API = f"{CSPEC}/cspec/api"
CSPEC_DOC = f"{CSPEC}/cspec/ui/svi/doc"
NCBI = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
GNOMAD = "https://gnomad.broadinstitute.org/api"

INDEX_FETCHED_AT = "2026-12-01T02:33:09Z"
INDEX_SHA256 = "54efe46dfc259df84eca7278d86d46ccc799952284478492b1de5482c89025d9"
PVS1_PDF_SHA256 = "534f526de8d90be2dc1fbe3317f11c4c214387b42c51bcdb2a79f825ab052a21"
PVS1_PDF_BYTES = 122417
GN015_PAGE_SHA256 = "c77f0b953b36a3f2eaf1a5cd986d21d1757886fc9c0faaa78c36b85e74e2ce23"

# Synthetic identities used by the replay. They are not real variants; the
# gnomAD routes key on them so each dataset/AN/429/no-call case is selected
# explicitly rather than by call order.
SYNTHETIC_VARIANT = "10-87900000-C-T"  # exome + genome + joint, AN > 0
SYNTHETIC_VARIANT_429 = "10-87900001-C-T"  # persistent HTTP 429, no Retry-After
SYNTHETIC_VARIANT_EMPTY = "10-87900002-C-T"  # HTTP 200, data.variant = null
SYNTHETIC_VARIANT_429_RETRY_AFTER = "10-87900003-C-T"  # persistent 429, Retry-After: 1
SYNTHETIC_VARIANT_429_THEN_OK = "10-87900004-C-T"  # 429 once, then 200
# Public gnomAD loci (values as recorded in the 2026-11-30 recon and the
# gnomAD owner's live check of 2026-12-01); used by the site-AN tool against
# the committed all-sites fixture.
PUBLIC_VARIANT_AN = "1-55039909-TC-T"  # exome ac 5 / an 1,413,216; genome null
PUBLIC_VARIANT_MISSED = "1-55039910-A-G"  # GraphQL "Variant not found"
INDEL_PROBE = "1-55051215-G-GA"  # indel probe of the all-sites tool (not found)
CLINVAR_SIX_VCV = "VCV001000000"  # synthetic six-submission mixed record (v7)
ALL_SITES_ENV = "TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR"

JSON = "application/json; charset=utf-8"
HTML = "text/html"
OCTET = "application/octet-stream"


class Route:
    """One fixture answer: method + URL (+ query/body predicate) -> response.

    ``responses`` optionally lists ``(status, headers, body_bytes)`` tuples
    played in order; the last one repeats. It models a transient failure that
    clears (429 then success).
    """

    def __init__(
        self,
        name: str,
        method: str,
        url: str,
        body: bytes,
        status: int = 200,
        content_type: Optional[str] = JSON,
        headers: Optional[Dict[str, str]] = None,
        query: Optional[Dict[str, str]] = None,
        json_match: Optional[Dict[str, Any]] = None,
        encoding: Optional[str] = "utf-8",
        responses: Optional[List[Tuple[int, Dict[str, str], bytes]]] = None,
    ):
        parts = urlsplit(url)
        self.name = name
        self.method = method.upper()
        self.base = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        self.query = dict(parse_qsl(parts.query)) if parts.query else {}
        if query:
            self.query.update(query)
        self.json_match = json_match or {}
        self.body = body
        self.status = status
        self.headers = CaseInsensitiveDict(headers or {})
        if content_type:
            self.headers["Content-Type"] = content_type
        self.encoding = encoding
        self.responses = list(responses or [])
        self.played = 0

    def matches(self, method: str, base: str, query: Dict[str, str], body: Any) -> bool:
        if method.upper() != self.method or base != self.base:
            return False
        for key, value in self.query.items():
            if value.endswith("*"):
                if not str(query.get(key, "")).startswith(value[:-1]):
                    return False
            elif query.get(key) != value:
                return False
        if self.json_match:
            if not isinstance(body, dict):
                return False
            variables = body.get("variables")
            if not isinstance(variables, dict):
                return False
            for key, value in self.json_match.items():
                if variables.get(key) != value:
                    return False
        return True

    def next_response(self) -> Tuple[int, CaseInsensitiveDict, bytes]:
        if not self.responses:
            return self.status, self.headers, self.body
        index = min(self.played, len(self.responses) - 1)
        self.played += 1
        status, headers, body = self.responses[index]
        merged = CaseInsensitiveDict(self.headers)
        merged.update(headers)
        return status, merged, body


def _read(path: Path) -> bytes:
    return path.read_bytes()


def _json_bytes(payload: Dict[str, Any]) -> bytes:
    return (json.dumps(payload, indent=2) + "\n").encode("utf-8")


def build_routes(
    fixtures: Path, tracked_cspec: Path, tracked_clinvar: Path
) -> List[Route]:
    """Route table: real official rule material + clearly synthetic provider data.

    ``fixtures`` is ``tests/integration/fixtures/acmg_p0_replay``;
    ``tracked_cspec`` is the provider-owned ``tests/fixtures/cspec`` (GN003
    3.2 / GN019 2.1 pages and assertions, the GN015 1.0 page and the GN003
    PVS1 decision tree live there, not duplicated); ``tracked_clinvar`` is
    ``tests/fixtures/clinvar`` (the synthetic six-submission mixed record).
    """
    cspec = fixtures / "cspec"
    gnomad = fixtures / "gnomad"
    json_headers = {"cache-control": "no-cache, max-age=0"}
    html_headers = {"cache-control": "no-cache, max-age=0"}
    synthetic = (gnomad / "variant_SYNTHETIC.json").read_bytes()
    # The same synthetic answer under the id of the 429-then-success probe, so
    # the response agrees with what was requested.
    synthetic_then_ok = _json_bytes(
        {
            "data": {
                "variant": dict(
                    json.loads(synthetic.decode("utf-8"))["data"]["variant"],
                    variant_id=SYNTHETIC_VARIANT_429_THEN_OK,
                    pos=int(SYNTHETIC_VARIANT_429_THEN_OK.split("-")[1]),
                )
            }
        }
    )
    rate_limited = (gnomad / "429.html").read_bytes()
    rate_limited_headers = {"cache-control": "no-cache"}
    return [
        # ---- ClinGen CSpec: real official material (fetched 2026-12-01) ----
        Route(
            "cspec.index",
            "GET",
            f"{CSPEC_API}/svis",
            _read(cspec / "index-trim-20261201.json"),
            headers={**json_headers, "ETag": '"acmg-p0-replay-20261201"'},
        ),
        Route(
            "cspec.detail.GN003",
            "GET",
            f"{CSPEC_API}/SequenceVariantInterpretation/id/GN003",
            _read(cspec / "GN003-detail.json"),
            headers=json_headers,
        ),
        Route(
            "cspec.detail.GN014",
            "GET",
            f"{CSPEC_API}/SequenceVariantInterpretation/id/GN014",
            _read(cspec / "GN014-detail.json"),
            headers=json_headers,
        ),
        Route(
            "cspec.detail.GN015",
            "GET",
            f"{CSPEC_API}/SequenceVariantInterpretation/id/GN015",
            _read(cspec / "GN015-detail.json"),
            headers=json_headers,
        ),
        Route(
            "cspec.detail.GN019",
            "GET",
            f"{CSPEC_API}/SequenceVariantInterpretation/id/GN019",
            _read(cspec / "GN019-detail.json"),
            headers=json_headers,
        ),
        Route(
            "cspec.page.GN003@3.2",
            "GET",
            f"{CSPEC_DOC}/GN003?version=3.2",
            _read(tracked_cspec / "GN003-3.2.html"),
            content_type=HTML,
            headers=html_headers,
        ),
        Route(
            "cspec.assertion.GN003",
            "GET",
            f"{CSPEC}/cspec/SequenceVariantInterpretation/id/135637575",
            _read(tracked_cspec / "GN003-assertion.json"),
            headers=json_headers,
        ),
        # The PVS1 decision tree: fetched by the CSpec material module with
        # stream=True and iter_content(); the bytes below are what it hashes.
        Route(
            "cspec.attachment.GN003.PVS1_DecisionTree",
            "GET",
            f"{CSPEC}/cspec/File/id/def954a2-8224-4670-a67a-270b191af1d5/data",
            _read(tracked_cspec / "PVS1_DecisionTree_PTEN.pdf"),
            content_type=OCTET,
            headers={
                "content-disposition": (
                    "attachment; filename=PVS1_DecisionTree_PTEN.pdf"
                )
            },
            encoding=None,
        ),
        Route(
            "cspec.page.GN015@1.0",
            "GET",
            f"{CSPEC_DOC}/GN015?version=1.0",
            _read(tracked_cspec / "GN015-1.0.html"),
            content_type=HTML,
            headers=html_headers,
        ),
        Route(
            "cspec.assertion.GN015",
            "GET",
            f"{CSPEC}/cspec/SequenceVariantInterpretation/id/135637588",
            _read(cspec / "GN015-assertion.json"),
            headers=json_headers,
        ),
        Route(
            "cspec.page.GN019@2.1",
            "GET",
            f"{CSPEC_DOC}/GN019?version=2.1",
            _read(tracked_cspec / "GN019-2.1.html"),
            content_type=HTML,
            headers=html_headers,
        ),
        Route(
            "cspec.assertion.GN019",
            "GET",
            f"{CSPEC}/cspec/SequenceVariantInterpretation/id/635003679",
            _read(tracked_cspec / "GN019-assertion.json"),
            headers=json_headers,
        ),
        # Deliberately UNROUTED: the GN014 page and assertion (POLG's own
        # specification) and the CSpec image files. The resolver discloses
        # the former as a transport failure and the latter as attachments
        # that are `unavailable` and never block.
        # ---- ClinVar: SYNTHETIC six-submission mixed-type VCV (provider fixture) ----
        Route(
            "clinvar.vcv.synthetic-six",
            "GET",
            f"{NCBI}/efetch.fcgi",
            _read(tracked_clinvar / "synthetic_vcv_six_mixed_submissions.xml"),
            content_type="text/xml; charset=UTF-8",
            query={"db": "clinvar", "rettype": "vcv", "id": f"{CLINVAR_SIX_VCV}*"},
        ),
        Route(
            "clinvar.pubmed_esummary.mixed",
            "GET",
            f"{NCBI}/esummary.fcgi",
            _read(fixtures / "clinvar" / "pubmed_esummary_mixed.json"),
            query={"db": "pubmed", "id": "10000001*"},
        ),
        # A real positive-control identity with synthetic counts. The two
        # assemblies must not share a self-test receipt.
        *[
            Route(
                "gnomad.control." + assembly,
                "POST",
                GNOMAD,
                _json_bytes(
                    {
                        "data": {
                            "variant": dict(
                                json.loads(synthetic)["data"]["variant"],
                                variant_id=f"1-{position}-{ref}-{alt}",
                                chrom="1",
                                pos=position,
                                ref=ref,
                                alt=alt,
                                reference_genome=assembly,
                                rsid="rs6025",
                            )
                        }
                    }
                ),
                json_match={"variantId": f"1-{position}-{ref}-{alt}"},
            )
            for assembly, position, ref, alt in (
                ("GRCh38", 169549811, "C", "T"),
                ("GRCh37", 169519049, "T", "C"),
            )
        ],
        # ---- gnomAD: GraphQL answers keyed on variables.variantId ----
        Route(
            "gnomad.variant.synthetic-an",
            "POST",
            GNOMAD,
            synthetic,
            json_match={"variantId": SYNTHETIC_VARIANT},
        ),
        Route(
            "gnomad.variant.429",
            "POST",
            GNOMAD,
            rate_limited,
            status=429,
            content_type="text/html; charset=UTF-8",
            headers=rate_limited_headers,
            json_match={"variantId": SYNTHETIC_VARIANT_429},
        ),
        Route(
            "gnomad.variant.429-retry-after",
            "POST",
            GNOMAD,
            rate_limited,
            status=429,
            content_type="text/html; charset=UTF-8",
            headers={**rate_limited_headers, "Retry-After": "1"},
            json_match={"variantId": SYNTHETIC_VARIANT_429_RETRY_AFTER},
        ),
        Route(
            "gnomad.variant.429-then-success",
            "POST",
            GNOMAD,
            synthetic,
            json_match={"variantId": SYNTHETIC_VARIANT_429_THEN_OK},
            responses=[
                (
                    429,
                    {"Content-Type": "text/html; charset=UTF-8", "Retry-After": "0"},
                    rate_limited,
                ),
                (200, {"Content-Type": JSON}, synthetic_then_ok),
            ],
        ),
        Route(
            "gnomad.variant.empty",
            "POST",
            GNOMAD,
            _read(gnomad / "variant_null.json"),
            json_match={"variantId": SYNTHETIC_VARIANT_EMPTY},
        ),
        Route(
            "gnomad.variant.not-found",
            "POST",
            GNOMAD,
            _read(gnomad / "graphql_not_found.json"),
            json_match={"variantId": PUBLIC_VARIANT_MISSED},
        ),
        # The indel probe of the all-sites tool: not in gnomAD, so only the
        # site AN is reported and the allele's detectability stays uncertain.
        Route(
            "gnomad.variant.not-found",
            "POST",
            GNOMAD,
            _read(gnomad / "graphql_not_found.json"),
            json_match={"variantId": INDEL_PROBE},
        ),
        Route(
            "gnomad.variant.public-1-55039909-TC-T",
            "POST",
            GNOMAD,
            _read(gnomad / "variant_1-55039909-TC-T.json"),
            json_match={"variantId": PUBLIC_VARIANT_AN},
        ),
    ]


class OfflineTransport:
    def __init__(self, routes: List[Route], log_path: Path):
        self.routes = routes
        self.log_path = log_path
        self.attempts = 0
        self.socket_attempts = 0
        self.hits: Dict[str, int] = {}
        self._originals = None

    # -- requests.Session.request replacement ------------------------------
    def request(self, session, method, url, **kwargs):
        self.attempts += 1
        method = str(method).upper()
        parts = urlsplit(str(url))
        base = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        params = kwargs.get("params")
        if isinstance(params, dict):
            query.update({k: str(v) for k, v in params.items()})
        body = kwargs.get("json")
        route = next(
            (r for r in self.routes if r.matches(method, base, query, body)), None
        )
        entry = {
            "n": self.attempts,
            "t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "method": method,
            "url": url,
            "route": route.name if route else None,
            "status": None,
        }
        if route is None:
            self._log(entry)
            raise requests.exceptions.ConnectionError(
                f"offline replay: no fixture route for {method} {url}"
            )
        status, headers, body_bytes = route.next_response()
        entry["status"] = status
        self._log(entry)
        self.hits[route.name] = self.hits.get(route.name, 0) + 1
        return self._response(status, headers, body_bytes, url, route, kwargs)

    def _log(self, entry: Dict[str, Any]) -> None:
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")

    @staticmethod
    def _response(
        status: int,
        headers: CaseInsensitiveDict,
        body: bytes,
        url: str,
        route: Route,
        kwargs: Dict[str, Any],
    ):
        response = requests.Response()
        response.status_code = status
        # The live provider sends Content-Length for every routed resource; the
        # CSpec material fetch reads it before deciding to stream.
        response.headers = CaseInsensitiveDict(
            {**headers, "Content-Length": str(len(body))}
        )
        response._content = body
        # Mark the body as already read so a streaming consumer
        # (`stream=True` + `iter_content`) is served from these exact bytes
        # instead of touching the (absent) raw socket. The PDF route is
        # therefore byte-correct: what the tool hashes is the fixture.
        response._content_consumed = True
        response.url = url
        response.encoding = route.encoding
        response.reason = {200: "OK", 429: "Too Many Requests"}.get(status, "")
        prepared = requests.Request(
            method=route.method, url=url, json=kwargs.get("json")
        ).prepare()
        prepared.headers.update({"User-Agent": "ToolUniverse/1.0"})
        response.request = prepared
        return response

    # -- socket guard -------------------------------------------------------
    def _connect(self, *_args, **_kwargs):
        self.socket_attempts += 1
        raise OSError("offline replay: network access is disabled")

    def install(self, all_sites_dir: Optional[Path] = None) -> "OfflineTransport":
        """Patch requests and sockets in this process; point tool caches at the state dir."""
        self._originals = (
            requests.Session.request,
            socket.socket.connect,
            socket.socket.connect_ex,
        )
        requests.Session.request = lambda session, method, url, **kw: self.request(
            session, method, url, **kw
        )
        socket.socket.connect = self._connect
        socket.socket.connect_ex = self._connect
        state = self.log_path.parent
        (state / "cspec").mkdir(parents=True, exist_ok=True)
        (state / "frequency").mkdir(parents=True, exist_ok=True)
        os.environ["TOOLUNIVERSE_CSPEC_RUNTIME_DIR"] = str(state / "cspec")
        os.environ["TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR"] = str(state / "frequency")
        if all_sites_dir is not None:
            os.environ[ALL_SITES_ENV] = str(all_sites_dir)
        else:
            os.environ.pop(ALL_SITES_ENV, None)
        return self


def install(
    state_dir: str,
    fixtures_dir: str,
    tracked_cspec_dir: str,
    tracked_clinvar_dir: str,
    all_sites_dir: str = "",
) -> OfflineTransport:
    """Entry used by the subprocess bootstrap."""
    state = Path(state_dir)
    state.mkdir(parents=True, exist_ok=True)
    routes = build_routes(
        Path(fixtures_dir), Path(tracked_cspec_dir), Path(tracked_clinvar_dir)
    )
    transport = OfflineTransport(routes, state / "route_log.jsonl").install(
        Path(all_sites_dir) if all_sites_dir else None
    )
    print(
        f"[acmg-p0-offline-transport] installed; routes={len(transport.routes)} "
        f"state={state} pid={os.getpid()}",
        file=sys.stderr,
        flush=True,
    )
    return transport


def uninstall(transport: OfflineTransport) -> None:
    """Restore the real ``requests``/socket calls (in-process dry runs only)."""
    request, connect, connect_ex = transport._originals
    requests.Session.request = request
    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    for key in (
        "TOOLUNIVERSE_CSPEC_RUNTIME_DIR",
        "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR",
        ALL_SITES_ENV,
    ):
        os.environ.pop(key, None)
