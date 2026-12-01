"""Offline building blocks for CSpec material tests.

Every byte here is synthetic except where a test hands in a real document.
Nothing in this module reaches the network.
"""

from pathlib import Path
from typing import Any, Dict, Optional

from tooluniverse.cspec_material import (
    attachment_report,
    describe_document,
    discover_attachments,
)


FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "cspec"

_PDF_STREAM = b"BT /F1 12 Tf 20 100 Td (Synthetic rule document) Tj ET"


def tiny_pdf() -> bytes:
    """A one-page PDF the project's parser can read."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(_PDF_STREAM), _PDF_STREAM),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = [b"%PDF-1.4"]
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(sum(len(part) + 1 for part in out))
        out.append(f"{number} 0 obj".encode() + b"\n" + body + b"\nendobj")
    xref = sum(len(part) + 1 for part in out)
    table = [b"xref", f"0 {len(objects) + 1}".encode(), b"0000000000 65535 f "]
    table += [f"{offset:010d} 00000 n ".encode() for offset in offsets]
    trailer = f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>".encode()
    out += table + [trailer, f"startxref\n{xref}".encode(), b"%%EOF"]
    return b"\n".join(out)


def tiny_png() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 13


class FileResponse:
    """A streamed byte response, as the attachment fetch consumes it."""

    def __init__(
        self,
        content: bytes,
        url: str,
        content_type: str = "application/octet-stream",
        filename: Optional[str] = None,
        declared_length: Optional[int] = None,
    ):
        self.content = content
        self.url = url
        self.status_code = 200
        self.headers = {"Content-Type": content_type}
        if filename:
            self.headers["Content-Disposition"] = f"attachment; filename={filename}"
        if declared_length is not None:
            self.headers["Content-Length"] = str(declared_length)

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size):
        yield self.content

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def referenced_items(page_text, rule_set_id, page_url, version):
    items, error = discover_attachments(page_text, rule_set_id, page_url, version)
    assert error is None, error
    return items


def _bytes_for(item: Dict[str, Any], real: Dict[str, bytes]):
    if item["url"] in real:
        return real[item["url"]], "application/octet-stream"
    if item["kind"] == "file":
        return tiny_pdf(), "application/octet-stream"
    return tiny_png(), "image/png"


def serve_page_material(
    page_text, rule_set_id, page_url, version, real: Optional[Dict[str, bytes]] = None
):
    """A byte response for every document the page's rule set references."""
    files = {}
    for item in referenced_items(page_text, rule_set_id, page_url, version):
        data, content_type = _bytes_for(item, real or {})
        files[item["url"]] = FileResponse(
            data,
            item["url"],
            content_type=content_type,
            filename="document.pdf" if item["kind"] == "file" else None,
        )
    return files


def attachment_block(
    page_text, rule_set_id, page_url, version, real: Optional[Dict[str, bytes]] = None
):
    """A verified attachment block built from bytes, without any request."""
    attachments = []
    for item in referenced_items(page_text, rule_set_id, page_url, version):
        data, content_type = _bytes_for(item, real or {})
        record, error = describe_document(item, data, content_type, None, 200)
        assert error is None, error
        attachments.append(record)
    return {
        "attachment_material": attachment_report(rule_set_id, attachments),
        "attachments": attachments,
    }


# --------------------------------------------------------------------------- #
# Registry shapes (mirroring the live /cspec/api/svis index and detail).
# --------------------------------------------------------------------------- #
def index_record(
    spec_id="GN003",
    gene="PTEN",
    version="3.2",
    rule_set_id="135640513",
    disease="MONDO:0017623",
    inheritance="Autosomal dominant inheritance",
    bound=True,
):
    genes = []
    if bound:
        binding = {"label": disease}
        if inheritance is not None:
            binding["modeOfInheritance"] = [{"@label": inheritance}]
        genes = [{"@type": "Gene", "label": gene, "diseases": [binding]}]
    return {
        "@id": (
            "https://cspec.genome.network/cspec/api/"
            f"SequenceVariantInterpretation/id/{spec_id}"
        ),
        "affiliation": {"label": "Synthetic public VCEP"},
        "ruleSets": [
            {
                "@id": (
                    f"https://cspec.genome.network/cspec/api/RuleSet/id/{rule_set_id}"
                ),
                "genes": genes,
            }
        ],
        "status": "Released",
        "url": f"https://cspec.genome.network/cspec/ui/svi/doc/{spec_id}",
        "version": version,
    }


def api_detail(spec_id, version, rule_set_id, genes=None):
    if genes is None:
        genes = [{"@type": "Gene", "label": "PTEN"}]
    return {
        "@id": (
            "https://cspec.genome.network/cspec/api/"
            f"SequenceVariantInterpretation/id/{spec_id}"
        ),
        "version": version,
        "cspecStatus": "Released",
        "ruleSets": [
            {
                "@id": (
                    f"https://cspec.genome.network/cspec/api/RuleSet/id/{rule_set_id}"
                ),
                "genes": genes,
                "criteriaCodes": [
                    {
                        "@id": f"https://cspec.example/criterion/{label}",
                        "label": label,
                        "evidenceStrengths": [
                            {"label": "Supporting", "applicability": "Applicable"}
                        ],
                    }
                    for label in ("PM2", "PS4", "BS2")
                ],
            }
        ],
        "assertionMethod": {"url": "https://cspec.example/public/assertion-method"},
    }


class TextResponse:
    """A JSON or text response, as the resolver consumes index, detail, page."""

    def __init__(self, payload, url, text=""):
        self.payload = payload
        self.url = url
        self.text = text
        self.headers = {"ETag": '"current"'}

    def raise_for_status(self):
        return None

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


def router(records, details, pages, files, calls, index_error=None):
    """One fake ``requests.get`` serving index, detail, page and file URLs."""

    def fake_get(url, **_kwargs):
        calls.append(url)
        if url.endswith("/cspec/api/svis"):
            if index_error is not None:
                raise index_error
            return TextResponse({"data": records}, url)
        if url in files:
            served = files[url]
            if isinstance(served, Exception):
                raise served
            return (
                served
                if isinstance(served, FileResponse)
                else FileResponse(served, url)
            )
        if url in pages:
            return TextResponse(None, url, text=pages[url])
        spec_id = url.rstrip("/").rsplit("/", 1)[-1]
        payload = details.get(spec_id)
        if isinstance(payload, Exception):
            raise payload
        return TextResponse(payload, url)

    return fake_get
