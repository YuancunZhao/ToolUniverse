"""Referenced rule material of a CSpec rule set: the Files & Images panel.

A rule set's page can point at documents that carry rules the page only
summarises (a decision tree, a scoring table). Such material is discovered
from the panel that belongs to the selected rule set, fetched as bytes with a
bounded GET from the official provider only, and recorded by content: size,
media type read from the bytes, and SHA-256. The provider serves no digest
header, so the hash is the client's to keep.

Two versions are reported and never merged. ``page_version`` is the version
of the page that links the file. ``document_version`` is a version the
document states about itself; a PDF that states none is reported as unstated
even when its metadata shows it was created years before the page version was
released -- the same file is linked from several page versions, so neither
its name nor its UUID is version evidence.
"""

import hashlib
import io
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from .cspec_scope import has_markup


ATTACHMENT_MATERIAL_VERSION = 1
# Bounded outputs: one referenced document is a decision tree or a table, not
# a dataset. Anything larger is refused rather than read into a snapshot.
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_ATTACHMENT_TEXT_CHARS = 20000
MAX_METADATA_CHARS = 200
TRUSTED_FILE_HOSTS = frozenset({"cspec.genome.network", "cspec.clinicalgenome.org"})
FILE_PATH_PREFIX = "/cspec/File/id/"

VERIFIED = "verified"
LINKED = "linked_not_fetched"

_MAGIC = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)

# Labels providers use for the same media type (the registry declares a JPEG
# as "image/jpg"). Normalised before the bytes are compared, so an alias is
# not reported as a mismatch while a real one still is.
_MEDIA_ALIASES = {
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
    "application/x-pdf": "application/pdf",
    "binary/octet-stream": "application/octet-stream",
}


def _clean_label(text: str) -> str:
    return " ".join(text.split()).rstrip(":").strip()


def trusted_file_url(url: Any) -> Optional[str]:
    """Error when ``url`` is not an official CSpec file address."""
    if not isinstance(url, str) or not url.strip():
        return "referenced file has no usable URL"
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return f"referenced file is not served over HTTPS: {url[:120]}"
    if parsed.hostname not in TRUSTED_FILE_HOSTS:
        return (
            "referenced file is not on an official ClinGen CSpec host: "
            f"{parsed.hostname!r}"
        )
    if not parsed.path.startswith(FILE_PATH_PREFIX):
        return f"referenced file is outside the CSpec file area: {url[:120]}"
    if parsed.username or parsed.password:
        return "referenced file URL carries credentials"
    return None


def sniff_media(data: bytes) -> Optional[str]:
    for magic, media_type in _MAGIC:
        if data.startswith(magic):
            return media_type
    return None


def discover_attachments(
    page_text: str, rule_set_id: str, page_url: str, page_version: str
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    """Files and images the selected rule set's Files & Images panel links.

    Returns ``(items, None)``; ``items`` is empty when the rule set's container
    is present and links nothing. ``(None, error)`` when the page cannot show
    whether material is referenced: no markup, no rule-set container, a
    duplicated panel, or a reference outside the official provider.
    """
    if not has_markup(page_text):
        return None, "page has no markup; referenced material cannot be discovered"
    soup = BeautifulSoup(page_text, "html.parser")
    if len(soup.find_all(id=f"ruleSet-{rule_set_id}")) != 1:
        return None, f"page has no single rule-set container for {rule_set_id}"
    panels = soup.find_all(id=f"files-panel-{rule_set_id}")
    if len(panels) > 1:
        return None, f"page has duplicate Files & Images panels for {rule_set_id}"
    if not panels:
        if soup.select(f'a[href="#files-panel-{rule_set_id}"]'):
            return None, "Files & Images tab has no panel to read"
        # The rule set is rendered and carries no Files & Images panel.
        return [], None
    items: List[Dict[str, Any]] = []
    seen = set()
    for node in panels[0].select(".image-file-item"):
        label_node = node.select_one(".file-label")
        label = _clean_label(label_node.get_text(" ", strip=True)) if label_node else ""
        if not label:
            return None, "Files & Images item has no label"
        link = node.select_one("a.ref-link[href]")
        image = node.find("img", src=True)
        if link is not None and image is not None:
            return None, f"Files & Images item {label!r} is both a file and an image"
        if link is not None:
            url, kind, required = link["href"], "file", True
        elif image is not None:
            url, kind, required = image["src"], "image", False
        else:
            return None, f"Files & Images item {label!r} links nothing"
        error = trusted_file_url(url)
        if error:
            return None, f"{error} (label {label!r})"
        if (kind, url) in seen:
            continue
        seen.add((kind, url))
        items.append(
            {
                "label": label,
                "kind": kind,
                "required": required,
                "url": url,
                "status": LINKED,
                "page_version": page_version,
                "linked_from": page_url,
            }
        )
    return items, None


def _content_disposition_filename(response) -> Optional[str]:
    try:
        value = response.headers.get("Content-Disposition", "") or ""
    except Exception:  # noqa: BLE001 - optional header
        return None
    match = re.search(r"""filename\*?=(?:UTF-8'')?"?([^";]+)"?""", value, re.I)
    return match.group(1).strip() if match else None


_PDF_DATE = re.compile(
    r"D:(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})"
    r"(?:([Zz+-])(\d{2})?'?(\d{2})?'?)?"
)


def _pdf_date(value: Any) -> Optional[str]:
    """PDF date (``D:YYYYMMDDHHmmSSOHH'mm``) as an ISO-8601 UTC instant."""
    match = _PDF_DATE.match(value) if isinstance(value, str) else None
    if not match:
        return None
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    sign, offset_hours, offset_minutes = match.groups()[6:]
    offset = timedelta(0)
    if sign and sign not in "Zz":
        offset = timedelta(
            hours=int(offset_hours or 0), minutes=int(offset_minutes or 0)
        )
        if sign == "-":
            offset = -offset
    try:
        stamp = datetime(
            year, month, day, hour, minute, second, tzinfo=timezone(offset)
        )
    except ValueError:
        return None
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_pdf(data: bytes) -> Tuple[Dict[str, Any], Optional[str]]:
    """Bounded text and the document's own statements about itself."""
    try:
        import pdfplumber
    except Exception as exc:  # noqa: BLE001 - the parser is a declared dependency
        return {}, f"pdf parser unavailable: {type(exc).__name__}"
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            raw = pdf.metadata or {}
            metadata = {
                key: str(value)[:MAX_METADATA_CHARS]
                for key, value in raw.items()
                if isinstance(value, (str, int))
            }
            pieces = []
            remaining = MAX_ATTACHMENT_TEXT_CHARS
            for page in pdf.pages:
                text = (page.extract_text() or "")[:remaining]
                pieces.append(text)
                remaining -= len(text)
                if remaining <= 0:
                    break
    except Exception as exc:  # noqa: BLE001 - a damaged document is reported
        return {}, f"pdf could not be parsed: {type(exc).__name__}: {exc}"
    # A PDF states no version of the specification it belongs to: its header
    # version is a file-format number and its dates are production dates.
    return {
        "document_version": None,
        "document_version_status": "unstated_in_document",
        "document_metadata": {
            "title": metadata.get("Title"),
            "producer": metadata.get("Producer"),
            "creation_date": _pdf_date(metadata.get("CreationDate")),
            "modification_date": _pdf_date(metadata.get("ModDate")),
        },
        "text": "\n\n".join(pieces),
        "text_status": "extracted",
    }, None


def describe_document(
    item: Dict[str, Any],
    data: bytes,
    declared_type: str = "",
    filename: Optional[str] = None,
    http_status: Optional[int] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Describe fetched bytes by content; no network is involved.

    The media type is read from the bytes and must agree with what the
    provider declared. PDF text and the document's own metadata are read with
    the parser the project already ships, bounded to ``MAX_ATTACHMENT_TEXT_CHARS``.
    """
    record = dict(item)
    declared = (declared_type or "").split(";")[0].strip().lower()
    declared = _MEDIA_ALIASES.get(declared, declared)
    if not data:
        return None, "document is empty"
    media_type = sniff_media(data)
    if media_type is None:
        return None, "document bytes are not a recognised PDF or image"
    if declared and declared not in {"application/octet-stream", media_type}:
        return None, (
            f"declared media type {declared!r} does not match the document bytes "
            f"({media_type})"
        )
    record.update(
        status=VERIFIED,
        http_status=http_status,
        content_type=declared or None,
        media_type=media_type,
        bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        filename=filename,
    )
    if media_type == "application/pdf":
        parsed, parse_error = _read_pdf(data)
        record.update(parsed)
        if parse_error:
            record.update(text_status="unparsed", parse_error=parse_error)
    else:
        record["text_status"] = "not_text"
    return record, None


def fetch_attachment(
    tool, item: Dict[str, Any], max_bytes: int = MAX_ATTACHMENT_BYTES
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Fetch one referenced document and describe it by content.

    The request is bounded in time and size and must land on the official
    provider after any redirect.
    """
    import requests

    url = item["url"]
    error = trusted_file_url(url)
    if error:
        return None, error
    try:
        response = requests.get(
            url, timeout=tool.timeout, stream=True, allow_redirects=True
        )
    except Exception as exc:  # noqa: BLE001 - reported as unavailable material
        return None, f"fetch failed: {type(exc).__name__}: {exc}"
    with response:
        try:
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            return None, f"fetch failed: {exc}"
        final_error = trusted_file_url(getattr(response, "url", url))
        if final_error:
            return None, f"redirect left the official provider: {final_error}"
        declared = response.headers.get("Content-Type") or ""
        length = response.headers.get("Content-Length")
        if length and length.isdigit() and int(length) > max_bytes:
            return None, f"document is larger than the {max_bytes}-byte bound"
        chunks = []
        received = 0
        try:
            for chunk in response.iter_content(chunk_size=65536):
                received += len(chunk)
                if received > max_bytes:
                    return None, f"document exceeds the {max_bytes}-byte bound"
                chunks.append(chunk)
        except Exception as exc:  # noqa: BLE001
            return None, f"fetch interrupted: {type(exc).__name__}: {exc}"
        status_code = response.status_code
        filename = _content_disposition_filename(response)
    return describe_document(item, b"".join(chunks), declared, filename, status_code)


def resolve_attachments(
    tool,
    page_text: str,
    rule_set_id: str,
    page_url: str,
    page_version: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Verify every document the selected rule set references.

    Returns ``(block, None)`` with ``block = {attachment_material, attachments}``
    ready to merge into a snapshot, or ``(None, error)``. A required document
    that cannot be fetched, hashed or matched to its declared media type is an
    error: material that could affect a decision must be available. Images
    are fetched only to prove they are reachable and are hashed, never read;
    one that cannot be fetched is recorded as unavailable and never blocks.
    """
    items, error = discover_attachments(page_text, rule_set_id, page_url, page_version)
    if error:
        return None, error
    attachments: List[Dict[str, Any]] = []
    for item in items or []:
        record, fetch_error = fetch_attachment(tool, item)
        if record is not None:
            attachments.append(record)
        elif item["required"]:
            return None, (
                f"referenced rule material {item['label']!r} is unavailable: "
                f"{fetch_error}"
            )
        else:
            attachments.append(dict(item, status="unavailable", error=fetch_error))
    return {
        "attachment_material": attachment_report(rule_set_id, attachments),
        "attachments": attachments,
    }, None


def attachment_report(
    rule_set_id: str, attachments: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """Counts a receipt shows for one rule set's referenced material."""
    return {
        "version": ATTACHMENT_MATERIAL_VERSION,
        "rule_set_id": rule_set_id,
        "coverage": "files_panel",
        "referenced": len(attachments),
        "required": sum(1 for item in attachments if item["required"]),
        "verified": sum(1 for item in attachments if item["status"] == VERIFIED),
        "unavailable_images": sum(
            1 for item in attachments if item["status"] == "unavailable"
        ),
    }


def attachment_material_status(material: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """``("verified" | "unverified" | "absent", detail)`` for a snapshot.

    ``absent`` means the snapshot predates attachment verification, so its
    stored page must be re-read before its material can be trusted.
    """
    report = material.get("attachment_material")
    attachments = material.get("attachments")
    if not isinstance(report, dict) or not isinstance(attachments, list):
        return "absent", "snapshot carries no attachment verification"
    for item in attachments:
        if (
            isinstance(item, dict)
            and item.get("required")
            and not (
                item.get("status") == VERIFIED
                and isinstance(item.get("sha256"), str)
                and len(item["sha256"]) == 64
                and isinstance(item.get("bytes"), int)
            )
        ):
            return (
                "unverified",
                f"required document {item.get('label')!r} is not verified",
            )
    return "verified", None
