"""One synthetic Released CSpec scene, served without a network.

Shared by the resolver's offline tests (``test_cspec_runtime_*``) and by the
subprocesses of the cross-process receipt test, which run it as a program::

    python -m helpers.cspec_resolver_scene resolve|load|import <state_dir>
                                        [--index-failure NAME ...]

Every byte is synthetic except the "Rules for Combining Criteria" chapter the
page carries, which is the public GN094 fragment captured under
``tests/fixtures/cspec``. Nothing here reaches the network: ``Scene.get``
stands in for ``requests.get``.
"""

import argparse
import json
import socket
import ssl
from pathlib import Path

import requests
from urllib3.exceptions import MaxRetryError, NameResolutionError, SSLError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "cspec"
SPEC_ID = "GN094"
RULE_SET_ID = "635003681"
GENE = "MYOC"
MONDO_ID = "MONDO:0005338"
INHERITANCE_ID = "HP:0000006"
SCENE = {"gene": GENE, "mondo_id": MONDO_ID, "inheritance_id": INHERITANCE_ID}
INDEX_URL = "https://cspec.genome.network/cspec/api/svis"
DETAIL_BASE = "https://cspec.genome.network/cspec/api/SequenceVariantInterpretation/id/"
ASSERTION_URL = "https://cspec.example/public/assertion-method"


def index_record(spec_id=SPEC_ID, version="2.1", rule_set_id=RULE_SET_ID):
    """One Released index record whose only rule set binds the whole scene."""
    return {
        "@id": f"{DETAIL_BASE}{spec_id}",
        "affiliation": {"label": "Synthetic public VCEP"},
        "ruleSets": [
            {
                "@id": (
                    f"https://cspec.genome.network/cspec/api/RuleSet/id/{rule_set_id}"
                ),
                "genes": [
                    {
                        "@type": "Gene",
                        "label": GENE,
                        "diseases": [
                            {
                                "label": MONDO_ID,
                                "modeOfInheritance": [
                                    {"@label": "Autosomal dominant inheritance"}
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
        "status": "Released",
        "url": f"https://cspec.genome.network/cspec/ui/svi/doc/{spec_id}",
        "version": version,
    }


def api_detail(spec_id=SPEC_ID, version="2.1", rule_set_id=RULE_SET_ID):
    return {
        "@id": f"{DETAIL_BASE}{spec_id}",
        "version": version,
        "cspecStatus": "Released",
        "ruleSets": [
            {
                "@id": (
                    f"https://cspec.genome.network/cspec/api/RuleSet/id/{rule_set_id}"
                ),
                "genes": [{"@type": "Gene", "label": GENE}],
                "criteriaCodes": [
                    {
                        "@id": "https://cspec.example/criterion/PM2",
                        "label": "PM2",
                        "description": "Synthetic public rarity rule",
                        "evidenceStrengths": [
                            {
                                "label": "Supporting",
                                "applicability": "Applicable",
                                "description": "Synthetic public threshold",
                            }
                        ],
                    }
                ],
            }
        ],
        "assertionMethod": {"url": ASSERTION_URL},
    }


def _rule_set_page(spec_id, version, rule_set_id, title, body=""):
    """Minimal page mirroring the provider DOM the runtime binds to."""
    content = body or "Criteria &amp; Strength Specifications PVS1 PS1"
    return (
        '<html><body><div class="row prop-values">'
        '<span class="prop-value version col-xs-12">'
        '<span class="prop">Version</span> : '
        f'<span class="value">{version}</span></span></div>'
        f'<div id="ruleSet-{rule_set_id}" class="panel panel-default ruleset">'
        '<div class="panel-heading"><h4 class="panel-title">'
        f'<a data-toggle="collapse" data-parent="#ruleSet-{rule_set_id}" '
        f'href="#panel-{rule_set_id}" data-cspec-ruleset="{rule_set_id}">'
        f'<span class="search-date-title title-text">{title} </span></a>'
        "</h4></div>"
        f'<div class="panel-collapse" id="panel-{rule_set_id}"><div class="panel-body">'
        f"{content}</div></div></div>"
        f'<div id="lhs-{spec_id}"></div></body></html>'
    )


def official_pages(spec_id=SPEC_ID, version="2.1", rule_set_id=RULE_SET_ID):
    """The version-bound page and the assertion method of one specification."""
    page_url = f"https://cspec.genome.network/cspec/ui/svi/doc/{spec_id}"
    identity = (
        f"{spec_id} version {version} rule set {rule_set_id}\n"
        f"Version : {version}\n"
        f"gene {GENE} disease {MONDO_ID} inheritance "
        "Autosomal dominant inheritance\n"
    )
    fixture = (FIXTURES / f"{spec_id}_page_fragment.txt").read_text()
    chapter = fixture[
        fixture.index("Rules for Combining Criteria") : fixture.index("Files & Images")
        + len("Files & Images\n")
    ]
    page = _rule_set_page(
        spec_id, version, rule_set_id, f"Rules for {GENE}", body=identity + chapter
    )
    return {
        f"{page_url}?version={version}": page,
        ASSERTION_URL: f"{spec_id} version {version}\nSynthetic public assertion method",
    }


class _NotJSON:
    """A 200 whose body cannot be parsed."""


_NOT_JSON = _NotJSON()


class Reply:
    """What a response gives the resolver: a status, a JSON body or text."""

    def __init__(self, payload=None, url="", text="", status_code=200):
        self.payload = payload
        self.url = url
        self.text = text
        self.status_code = status_code
        self.headers = {"ETag": '"current"'}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"{self.status_code} Error for url: {self.url}", response=self
            )

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        if self.payload is _NOT_JSON:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self.payload


class Scene:
    """Serves the scene through a stand-in for ``requests.get``.

    ``index_replies`` is consumed one entry per index request: an exception is
    raised and a ``Reply`` is returned; once it is exhausted the current
    Released index answers. ``calls`` records every ``(url, kwargs)``.
    """

    def __init__(self, version="2.1", index_replies=(), records=None, details=None):
        self.version = version
        self.index_replies = list(index_replies)
        self.records = (
            records if records is not None else [index_record(version=version)]
        )
        self.details = (
            details if details is not None else {SPEC_ID: api_detail(version=version)}
        )
        self.pages = official_pages(SPEC_ID, version, RULE_SET_ID)
        self.calls = []

    def index_calls(self):
        return [kwargs for url, kwargs in self.calls if url == INDEX_URL]

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url == INDEX_URL:
            if self.index_replies:
                reply = self.index_replies.pop(0)
                if isinstance(reply, BaseException):
                    raise reply
                return reply
            return Reply({"data": self.records}, url)
        if url.startswith(DETAIL_BASE):
            return Reply(self.details[url[len(DETAIL_BASE) :]], url)
        if url in self.pages:
            return Reply(None, url, text=self.pages[url])
        raise AssertionError(f"no canned reply for {url}")


# Failures, built the way requests raises them.
def tls_eof():
    """The server closed the TLS connection (OpenSSL 3, measured 2026-12-11)."""
    inner = ssl.SSLEOFError(
        8,
        "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of "
        "protocol (_ssl.c:1000)",
    )
    return requests.exceptions.SSLError(
        MaxRetryError(None, INDEX_URL, reason=SSLError(inner))
    )


def certificate_expired():
    inner = ssl.SSLCertVerificationError(
        1,
        "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
        "certificate has expired (_ssl:1010)",
    )
    return requests.exceptions.SSLError(
        MaxRetryError(None, INDEX_URL, reason=SSLError(inner))
    )


def hostname_unresolved():
    gai = socket.gaierror(8, "nodename nor servname provided, or not known")
    return requests.exceptions.ConnectionError(
        MaxRetryError(None, INDEX_URL, reason=NameResolutionError("host", None, gai))
    )


def connection_reset():
    return requests.exceptions.ConnectionError(
        MaxRetryError(None, INDEX_URL, reason=ConnectionResetError(54, "reset by peer"))
    )


def read_timeout():
    return requests.exceptions.Timeout("read timed out")


def http_status(code):
    return Reply(status_code=code)


def not_json():
    return Reply(_NOT_JSON)


def damaged_index():
    return Reply({"data": [{"status": "Released"}]}, url=INDEX_URL)


FAILURES = {
    "tls_eof": tls_eof,
    "certificate_expired": certificate_expired,
    "hostname_unresolved": hostname_unresolved,
    "connection_reset": connection_reset,
    "read_timeout": read_timeout,
    "http_429": lambda: http_status(429),
    "http_503": lambda: http_status(503),
    "not_json": not_json,
    "damaged_index": damaged_index,
}


def main(argv=None) -> int:
    """Run one resolver step in a fresh process and print one JSON line."""
    parser = argparse.ArgumentParser(description="One offline CSpec resolver step.")
    parser.add_argument("action", choices=["resolve", "load", "import"])
    parser.add_argument("state_dir")
    parser.add_argument("--index-failure", action="append", default=[])
    args = parser.parse_args(argv)
    state = Path(args.state_dir)
    scene = Scene(index_replies=[FAILURES[name]() for name in args.index_failure])
    requests.get = scene.get

    from tooluniverse.clingen_tool import ClinGenTool
    from tooluniverse.cspec_runtime import load_cspec_snapshot

    tool = ClinGenTool(
        {"name": "ClinGen_resolve_cspec", "fields": {"operation": "resolve_cspec"}}
    )
    if args.action == "resolve":
        result = tool.run(dict(SCENE, include_receipt=True))
        data = result.get("data") if result.get("status") == "success" else {}
        receipt = (data or {}).get("resolution_receipt")
        if data:
            (state / "resolve.json").write_text(json.dumps(data))
            (state / "receipt.json").write_text(json.dumps(receipt))
        print(
            json.dumps(
                {
                    "action": "resolve",
                    "status": result.get("status"),
                    "resolution_status": (data or {}).get("resolution_status"),
                    "resolution_id": (data or {}).get("resolution_id"),
                    "has_receipt": isinstance(receipt, dict),
                    "index_calls": len(scene.index_calls()),
                },
                sort_keys=True,
            )
        )
        return 0 if result.get("status") == "success" else 1

    if args.action == "load":
        resolution_id = json.loads((state / "resolve.json").read_text())[
            "resolution_id"
        ]
        try:
            snapshot = load_cspec_snapshot(resolution_id)
        except (OSError, ValueError) as exc:
            print(
                json.dumps(
                    {
                        "action": "load",
                        "loaded": False,
                        "exception": type(exc).__name__,
                        "message": str(exc),
                    },
                    sort_keys=True,
                )
            )
            return 1
        print(
            json.dumps(
                {
                    "action": "load",
                    "loaded": True,
                    "resolution_id": snapshot["resolution_id"],
                    "spec_id": snapshot["response"].get("spec_id"),
                },
                sort_keys=True,
            )
        )
        return 0

    from tooluniverse.cspec_runtime import import_cspec_receipt

    try:
        snapshot = import_cspec_receipt((state / "receipt.json").read_text())
    except (OSError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "action": "import",
                    "imported": False,
                    "exception": type(exc).__name__,
                    "is_oserror": isinstance(exc, OSError),
                    "is_valueerror": isinstance(exc, ValueError),
                    "code": getattr(exc, "code", None),
                    "retryable": getattr(exc, "retryable", None),
                    "message": str(exc),
                },
                sort_keys=True,
            )
        )
        return 2
    print(
        json.dumps(
            {
                "action": "import",
                "imported": True,
                "resolution_id": snapshot["resolution_id"],
                "spec_id": snapshot["response"].get("spec_id"),
                "version": snapshot["response"].get("version"),
                "index_calls": len(scene.index_calls()),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
