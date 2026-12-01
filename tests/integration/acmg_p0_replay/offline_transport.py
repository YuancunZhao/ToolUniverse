"""Offline provider transport for the ACMG P0 end-to-end replay.

This module runs INSIDE the stdio server subprocess of
``tests/integration/test_acmg_p0_replay_stdio.py`` (installed by a short
bootstrap before the installed ``tooluniverse-smcp-stdio`` entry script is
executed), or in-process for dry runs. It replaces
``requests.Session.request`` so that every provider call the tools make is
answered from a revision-bound fixture under
``tests/integration/fixtures/acmg_p0_replay``:

* a routed URL returns a real ``requests.Response`` built from the fixture
  bytes (status, headers and body), so ``.json()``, ``.text``,
  ``.raise_for_status()``, ``.url`` and ``.headers`` behave exactly as they
  do against the live provider;
* an UNROUTED URL raises ``requests.exceptions.ConnectionError`` -- the same
  exception a dead network produces -- so a tool discloses a transport
  failure through its own structured error channel instead of touching the
  network. The socket guard beneath that makes any non-``requests`` socket
  use fail loudly as well;
* every attempt is appended to ``route_log.jsonl`` in the state directory
  with the URL, the matched route and the response status. The log is the
  audit of which provider routes a replay actually exercised and how many
  attempts a retry made.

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
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from requests.structures import CaseInsensitiveDict

CSPEC = "https://cspec.genome.network"
CSPEC_API = f"{CSPEC}/cspec/api"
CSPEC_DOC = f"{CSPEC}/cspec/ui/svi/doc"
NCBI = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
GNOMAD = "https://gnomad.broadinstitute.org/api"

INDEX_FETCHED_AT = "2026-12-01T02:33:09Z"
INDEX_SHA256 = "54efe46dfc259df84eca7278d86d46ccc799952284478492b1de5482c89025d9"

# Synthetic identities used by the replay. They are not real variants; the
# gnomAD routes key on them so each dataset/AN/429/no-call case is selected
# explicitly rather than by call order.
SYNTHETIC_VARIANT = "10-87900000-C-T"  # routed: exome + genome + joint, AN > 0
SYNTHETIC_VARIANT_429 = "10-87900001-C-T"  # routed: persistent HTTP 429
SYNTHETIC_VARIANT_ABSENT = "10-87900002-C-T"  # routed: HTTP 200, variant null
SYNTHETIC_VCV = "VCV000999001"

JSON = "application/json; charset=utf-8"
HTML = "text/html"
OCTET = "application/octet-stream"


class Route:
    """One fixture answer: method + URL (+ query/body predicate) -> response."""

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


def _read(path: Path) -> bytes:
    return path.read_bytes()


def build_routes(fixtures: Path, tracked_cspec: Path) -> List[Route]:
    """Route table: real official rule material + clearly synthetic provider data.

    ``fixtures`` is ``tests/integration/fixtures/acmg_p0_replay``;
    ``tracked_cspec`` is the pre-existing ``tests/fixtures/cspec`` directory
    (GN003 3.2 and GN019 2.1 pages/assertions are referenced there, not
    duplicated).
    """
    cspec = fixtures / "cspec"
    clinvar = fixtures / "clinvar"
    gnomad = fixtures / "gnomad"
    json_headers = {"cache-control": "no-cache, max-age=0"}
    html_headers = {"cache-control": "no-cache, max-age=0"}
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
        Route(
            "cspec.attachment.GN003.PVS1_DecisionTree",
            "GET",
            f"{CSPEC}/cspec/File/id/def954a2-8224-4670-a67a-270b191af1d5/data",
            _read(cspec / "PVS1_DecisionTree_PTEN.pdf"),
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
            _read(cspec / "GN015-1.0.html"),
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
        # ---- ClinVar: SYNTHETIC six-submission mixed-type VCV XML ----
        Route(
            "clinvar.vcv.synthetic-six",
            "GET",
            f"{NCBI}/efetch.fcgi",
            _read(clinvar / "VCV_SYNTHETIC_MIXED_SIX.xml"),
            content_type="text/xml; charset=UTF-8",
            query={"db": "clinvar", "rettype": "vcv", "id": f"{SYNTHETIC_VCV}*"},
        ),
        Route(
            "clinvar.pubmed_esummary.synthetic",
            "GET",
            f"{NCBI}/esummary.fcgi",
            _read(clinvar / "pubmed_esummary_SYNTHETIC.json"),
            query={"db": "pubmed", "id": "9999000*"},
        ),
        # ---- gnomAD: SYNTHETIC GraphQL answers keyed on variables.variantId ----
        Route(
            "gnomad.variant.synthetic-an",
            "POST",
            GNOMAD,
            _read(gnomad / "variant_SYNTHETIC.json"),
            json_match={"variantId": SYNTHETIC_VARIANT},
        ),
        Route(
            "gnomad.variant.429",
            "POST",
            GNOMAD,
            _read(gnomad / "429.html"),
            status=429,
            content_type="text/html; charset=UTF-8",
            json_match={"variantId": SYNTHETIC_VARIANT_429},
        ),
        Route(
            "gnomad.variant.null",
            "POST",
            GNOMAD,
            _read(gnomad / "variant_null.json"),
            json_match={"variantId": SYNTHETIC_VARIANT_ABSENT},
        ),
    ]


class OfflineTransport:
    def __init__(self, routes: List[Route], log_path: Path):
        self.routes = routes
        self.log_path = log_path
        self.attempts = 0
        self.socket_attempts = 0
        self.hits: Dict[str, int] = {}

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
            "method": method.upper(),
            "url": url,
            "route": route.name if route else None,
            "status": route.status if route else None,
        }
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        if route is None:
            raise requests.exceptions.ConnectionError(
                f"offline replay: no fixture route for {method.upper()} {url}"
            )
        self.hits[route.name] = self.hits.get(route.name, 0) + 1
        return self._response(route, url, kwargs)

    @staticmethod
    def _response(route: Route, url: str, kwargs: Dict[str, Any]):
        response = requests.Response()
        response.status_code = route.status
        response.headers = CaseInsensitiveDict(route.headers)
        response._content = route.body
        response.url = url
        response.encoding = route.encoding
        response.reason = (
            "OK"
            if route.status == 200
            else "Too Many Requests"
            if route.status == 429
            else ""
        )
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

    def install(self) -> "OfflineTransport":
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
        return self


def install(
    state_dir: str, fixtures_dir: str, tracked_cspec_dir: str
) -> OfflineTransport:
    """Entry used by the subprocess bootstrap."""
    state = Path(state_dir)
    state.mkdir(parents=True, exist_ok=True)
    transport = OfflineTransport(
        build_routes(Path(fixtures_dir), Path(tracked_cspec_dir)),
        state / "route_log.jsonl",
    ).install()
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
    ):
        os.environ.pop(key, None)
