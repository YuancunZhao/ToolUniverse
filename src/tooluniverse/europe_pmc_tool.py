import hashlib
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from .acmg_variant_literature import (
    MAX_ALIASES,
    NOTATIONS_PER_CLASS,
    build_query_plan,
    derive_variant_forms,
    gene_terms,
    normalize_pmids,
    ordered_specs,
)
from .base_tool import BaseTool
from .tool_registry import register_tool
from .http_utils import request_with_retry
from .medical_spelling import us_spelling
import xml.etree.ElementTree as ET
import re


def _normalize_pmcid(pmcid: str | None) -> tuple[str | None, str | None]:
    """
    Return (pmcid_norm, pmcid_digits).

    pmcid_norm: "PMC123" form (or None)
    pmcid_digits: "123" digits only (or None)
    """
    if not isinstance(pmcid, str):
        return None, None
    s = pmcid.strip()
    if not s:
        return None, None
    upper = s.upper()
    pmcid_norm = upper if upper.startswith("PMC") else f"PMC{upper}"
    digits = pmcid_norm[3:]
    if not digits.isdigit():
        return pmcid_norm, None
    return pmcid_norm, digits


def _build_ncbi_pmc_oai_url(pmcid_digits: str | None) -> str | None:
    if not isinstance(pmcid_digits, str) or not pmcid_digits.isdigit():
        return None
    return (
        "https://www.ncbi.nlm.nih.gov/pmc/oai/oai.cgi"
        f"?verb=GetRecord&metadataPrefix=pmc&identifier=oai:pubmedcentral.nih.gov:{pmcid_digits}"
    )


def _build_ncbi_pmc_efetch_url(pmcid_digits: str | None) -> str | None:
    if not isinstance(pmcid_digits, str) or not pmcid_digits.isdigit():
        return None
    return (
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
        f"?db=pmc&id={pmcid_digits}&retmode=xml"
    )


def _build_ncbi_pmc_html_url(pmcid_norm: str | None) -> str | None:
    if not isinstance(pmcid_norm, str) or not pmcid_norm.strip():
        return None
    s = pmcid_norm.strip()
    s = s if s.upper().startswith("PMC") else f"PMC{s}"
    return f"https://pmc.ncbi.nlm.nih.gov/articles/{s}/"


def _extract_text_from_html(html_text: str) -> str:
    """
    Best-effort HTML -> text extraction.

    For PMC pages, try to restrict to the main content region to avoid nav/JS/CSS noise.
    """
    html_text = html_text or ""

    # Prefer main article content on PMC pages.
    m = re.search(
        r'(?is)<main[^>]*id=["\\\']maincontent["\\\'][^>]*>(.*?)</main>', html_text
    )
    if not m:
        m = re.search(
            r'(?is)<div[^>]*id=["\\\']maincontent["\\\'][^>]*>(.*?)</div>', html_text
        )
    if m:
        html_text = m.group(1)

    # Parse using stdlib HTMLParser (more robust than regex-only stripping).
    try:
        from html.parser import HTMLParser

        class _TextExtractor(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self._parts: list[str] = []
                self._skip_depth = 0

            def handle_starttag(self, tag, attrs):
                t = (tag or "").lower()
                if t in {"script", "style", "noscript"}:
                    self._skip_depth += 1
                    return
                if self._skip_depth:
                    return
                if t in {
                    "p",
                    "br",
                    "div",
                    "section",
                    "li",
                    "tr",
                    "h1",
                    "h2",
                    "h3",
                    "h4",
                    "h5",
                    "h6",
                }:
                    self._parts.append(" ")

            def handle_endtag(self, tag):
                t = (tag or "").lower()
                if t in {"script", "style", "noscript"} and self._skip_depth:
                    self._skip_depth -= 1
                    return
                if self._skip_depth:
                    return
                # Headings end a block too: Europe PMC abstracts close one
                # straight into its text ("<h4>Background</h4>The ...").
                if t in {
                    "p",
                    "br",
                    "div",
                    "section",
                    "li",
                    "tr",
                    "h1",
                    "h2",
                    "h3",
                    "h4",
                    "h5",
                    "h6",
                }:
                    self._parts.append(" ")

            def handle_data(self, data):
                if self._skip_depth:
                    return
                if data:
                    self._parts.append(data)

        parser = _TextExtractor()
        parser.feed(html_text)
        text = "".join(parser._parts)
    except Exception:
        # Fallback: regex stripping (kept for safety).
        html_text = re.sub(r"(?is)<(script|style|noscript).*?>.*?</\1>", " ", html_text)
        text = re.sub(r"(?s)<[^>]+>", " ", html_text)

    return " ".join((text or "").split())


def _extract_abstract_from_pmc_html(html_text: str) -> str | None:
    # Try meta tags first (most robust for machines).
    candidates = [
        r'(?is)<meta\\s+name=["\\\']citation_abstract["\\\']\\s+content=["\\\'](.*?)["\\\']',
        r'(?is)<meta\\s+name=["\\\']DC\\.Description["\\\']\\s+content=["\\\'](.*?)["\\\']',
        r'(?is)<meta\\s+name=["\\\']dc\\.description["\\\']\\s+content=["\\\'](.*?)["\\\']',
    ]
    for pat in candidates:
        m = re.search(pat, html_text or "")
        if m:
            abstract = m.group(1)
            abstract = _extract_text_from_html(abstract)
            if abstract:
                return abstract
    return None


def _detect_ncbi_oai_error(xml_text: str) -> dict | None:
    """
    NCBI PMC OAI-PMH often returns HTTP 200 even for logical errors, e.g.:
      <error code="cannotDisseminateFormat">...</error>

    Returns a small structured dict when an error is detected, else None.
    """
    if not isinstance(xml_text, str) or not xml_text.strip():
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    # Only treat OAI-PMH top-level <error> as a logical error.
    if not (root.tag or "").lower().endswith("oai-pmh"):
        return None
    for el in list(root):
        if (el.tag or "").endswith("error"):
            code = el.attrib.get("code")
            msg = " ".join((el.text or "").split()) or None
            return {"code": code, "message": msg}
    return None


def _fetch_fulltext_with_trace(
    session: requests.Session,
    *,
    europe_fulltext_xml_url: str | None,
    pmcid: str | None,
    timeout: int = 20,
) -> dict:
    """
    Fetch full text content with a trace of attempts.

    Returns:
      {
        ok: bool,
        url: str|None,
        source: str|None,
        format: "xml"|"html"|None,
        content_type: str|None,
        status_code: int|None,
        content: str|None,
        trace: list[dict],
      }
    """
    pmcid_norm, pmcid_digits = _normalize_pmcid(pmcid)
    trace: list[dict] = []

    def _record(
        attempt: str, url: str | None, resp, *, note: str | None = None
    ) -> None:
        headers = getattr(resp, "headers", {}) or {}
        entry = {
            "attempt": attempt,
            "url": url,
            "status_code": getattr(resp, "status_code", None),
            "content_type": headers.get("content-type"),
            "note": note,
        }
        trace.append(entry)

    # 1) Europe PMC fullTextXML
    if isinstance(europe_fulltext_xml_url, str) and europe_fulltext_xml_url.strip():
        url = europe_fulltext_xml_url.strip()
        resp = request_with_retry(session, "GET", url, timeout=timeout, max_attempts=2)
        _record("europe_pmc_fulltextxml", getattr(resp, "url", url), resp)
        if resp.status_code == 200 and (resp.text or "").strip():
            headers = getattr(resp, "headers", {}) or {}
            return {
                "ok": True,
                "url": getattr(resp, "url", url),
                "source": "Europe PMC fullTextXML",
                "format": "xml",
                "content_type": headers.get("content-type"),
                "status_code": resp.status_code,
                "content": resp.text,
                "trace": trace,
            }

    # 2) NCBI PMC OAI-PMH (JATS XML)
    oai_url = _build_ncbi_pmc_oai_url(pmcid_digits)
    if oai_url:
        resp = request_with_retry(
            session, "GET", oai_url, timeout=timeout, max_attempts=2
        )
        oai_err = None
        if resp.status_code == 200 and (resp.text or "").strip():
            oai_err = _detect_ncbi_oai_error(resp.text)
        note = None
        if oai_err:
            code = oai_err.get("code") or "unknown"
            msg = oai_err.get("message")
            note = f"oai_error:{code}" + (f":{msg}" if msg else "")
        _record("ncbi_pmc_oai", getattr(resp, "url", oai_url), resp, note=note)

        if resp.status_code == 200 and (resp.text or "").strip() and not oai_err:
            headers = getattr(resp, "headers", {}) or {}
            return {
                "ok": True,
                "url": getattr(resp, "url", oai_url),
                "source": "NCBI PMC OAI (JATS)",
                "format": "xml",
                "content_type": headers.get("content-type"),
                "status_code": resp.status_code,
                "content": resp.text,
                "trace": trace,
            }

    # 3) NCBI PMC efetch (XML) - may return a restricted stub.
    efetch_url = _build_ncbi_pmc_efetch_url(pmcid_digits)
    if efetch_url:
        resp = request_with_retry(
            session, "GET", efetch_url, timeout=timeout, max_attempts=2
        )
        note = None
        if resp.status_code == 200 and (resp.text or "").strip():
            # Some publishers return a stub like: "does not allow download".
            lowered = (resp.text or "").lower()
            if "does not allow download" not in lowered:
                _record("ncbi_pmc_efetch", getattr(resp, "url", efetch_url), resp)
                headers = getattr(resp, "headers", {}) or {}
                return {
                    "ok": True,
                    "url": getattr(resp, "url", efetch_url),
                    "source": "NCBI PMC efetch (XML)",
                    "format": "xml",
                    "content_type": headers.get("content-type"),
                    "status_code": resp.status_code,
                    "content": resp.text,
                    "trace": trace,
                }
            note = "restricted_stub"
        _record("ncbi_pmc_efetch", getattr(resp, "url", efetch_url), resp, note=note)

    # 4) NCBI PMC HTML (last resort)
    html_url = _build_ncbi_pmc_html_url(pmcid_norm)
    if html_url:
        resp = request_with_retry(
            session, "GET", html_url, timeout=timeout, max_attempts=2
        )
        note = "forbidden" if resp.status_code == 403 else None
        _record("ncbi_pmc_html", getattr(resp, "url", html_url), resp, note=note)
        if resp.status_code == 200 and (resp.text or "").strip():
            headers = getattr(resp, "headers", {}) or {}
            return {
                "ok": True,
                "url": getattr(resp, "url", html_url),
                "source": "NCBI PMC HTML",
                "format": "html",
                "content_type": headers.get("content-type"),
                "status_code": resp.status_code,
                "content": resp.text,
                "trace": trace,
            }

    last = trace[-1] if trace else {}
    return {
        "ok": False,
        "url": last.get("url"),
        "source": None,
        "format": None,
        "content_type": last.get("content_type"),
        "status_code": last.get("status_code"),
        "content": None,
        "trace": trace,
    }


def _disclose_truncation(result, returned, hit_count, max_limit):
    """Top-level ``truncated`` (and ``truncation_note`` when matches were left
    behind), so a short page is not read as a short result set."""
    result["truncated"] = returned < hit_count
    if result["truncated"]:
        result["truncation_note"] = (
            f"Returned the top {returned} of {hit_count} articles matching "
            f"this query in Europe PMC. This is a ranked slice, not the full "
            f"result set — an article absent here may still match. Raise `limit` "
            f"(up to {max_limit} per request) or narrow the query to see the rest."
        )


# ----------------------------------------------------------------------
# Table rows and supplementary files, for EuropePMCStructuredFullTextTool
# ----------------------------------------------------------------------
#
# The recorded articles these shapes were measured on are under
# tests/fixtures/europe_pmc/, with the measurements in its README.

_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
_EPMC_REST = "https://www.ebi.ac.uk/europepmc/webservices/rest"

_ROW_LIMIT_MAX = 500
_ROW_LIMIT_DEFAULT = 100
_CELL_CHARS_MAX = 50000
_CELL_CHARS_DEFAULT = 5000
# A single rowspan or colspan is clamped here so a corrupt value cannot make
# the grid as wide as it says.
_SPAN_MAX = 1000
_CELL_TAGS = ("td", "th")
_TRUNCATED = "... [truncated]"


def _by_local(parent, name):
    """Yield every element under *parent* whose name, minus its namespace, is *name*.

    The same article arrives here with no namespace from Europe PMC
    fullTextXML and efetch, and with one on every tag from the PMC OAI-PMH
    host, which declares ``xmlns="https://jats.nlm.nih.gov/ns/archiving/1.4/"``
    on ``<article>`` (measured 2026-12-02). A lookup by bare name finds
    nothing in the second case, and an empty answer reads exactly like an
    article that has no tables.
    """
    for el in parent.iter():
        if isinstance(el.tag, str) and el.tag.rsplit("}", 1)[-1] == name:
            yield el


def _first_by_local(parent, name):
    return next(_by_local(parent, name), None)


def _direct_by_local(parent, name):
    """Like `_by_local`, but over the direct children of *parent* only."""
    if parent is None:
        return
    for el in parent:
        if isinstance(el.tag, str) and el.tag.rsplit("}", 1)[-1] == name:
            yield el


def _text_of(el) -> str | None:
    """The collapsed text of *el*, or None when there is no element or no text."""
    if el is None:
        return None
    text = " ".join("".join(el.itertext()).split())
    return text or None


def _xlink_href(el) -> str | None:
    href = el.get(_XLINK_HREF) if el is not None else None
    return href.strip() if isinstance(href, str) and href.strip() else None


def _cell_text(cell) -> str:
    """The text a reader sees in one cell.

    Inline markup (italic, a superscript footnote marker, a formula) becomes
    plain text, as it does everywhere else in this module. Runs of whitespace
    collapse to one space, except that a cell which begins with whitespace
    keeps one leading space: PMC10220040 `Tab2` marks its sub-rows with an em
    space and nothing else, and collapsing it detaches each from the row above.
    """
    text = "".join(cell.itertext())
    collapsed = " ".join(text.split())
    if collapsed and text[:1].isspace():
        return " " + collapsed
    return collapsed


def _span(cell, name: str, ceiling: int) -> int:
    try:
        value = int(cell.get(name))
    except (TypeError, ValueError):
        return 1
    # A span cannot reach past the last row, and a corrupt one cannot make the
    # grid as wide as it says.
    return max(1, min(value, ceiling))


def _grid(rows) -> tuple[list[list], list[dict]]:
    """Lay out ``<tr>`` elements as a rectangular grid of cell text.

    One ``<tr>`` in, one row out, and every row the same width. A cell that
    spans columns or rows sits in its first slot and the slots it covers are
    None. An empty cell stays ``""``, so "no value" and "covered by the row
    above" stay different things. The second return value lists each cell
    whose rowspan or colspan is more than one, by its 1-based row and 0-based
    column.
    """
    grid: list[list] = []
    spans: list[dict] = []
    # covered[c] is how many further rows, counting this one, column c is
    # already holding a cell from an earlier row.
    covered: list[int] = []
    count = len(rows)
    for r, tr in enumerate(rows):
        cells = [
            c
            for c in tr
            if isinstance(c.tag, str) and c.tag.rsplit("}", 1)[-1] in _CELL_TAGS
        ]
        row: list = []
        col = 0
        for cell in cells:
            while col < len(covered) and covered[col] > 0:
                row.append(None)
                col += 1
            rowspan = _span(cell, "rowspan", count - r)
            colspan = _span(cell, "colspan", _SPAN_MAX)
            row.append(_cell_text(cell))
            if rowspan > 1 or colspan > 1:
                spans.append(
                    {"row": r + 1, "col": col, "rowspan": rowspan, "colspan": colspan}
                )
            row.extend([None] * (colspan - 1))
            for offset in range(colspan):
                column = col + offset
                while len(covered) <= column:
                    covered.append(0)
                covered[column] = max(covered[column], rowspan)
            col += colspan
        grid.append(row)
        covered = [max(0, n - 1) for n in covered]
    width = max((len(row) for row in grid), default=0)
    for row in grid:
        # A row with fewer cells than the widest one has no cell there.
        row.extend([""] * (width - len(row)))
    return grid, spans


def _table_kind(wrap) -> str:
    """What a ``<table-wrap>`` holds in place of rows."""
    if _first_by_local(wrap, "table") is not None:
        return "table"
    for name in ("media", "graphic"):
        if _first_by_local(wrap, name) is not None:
            return name
    if any(_xlink_href(el) for el in _by_local(wrap, "ext-link")):
        return "link"
    return "none"


def _file_reference(el) -> tuple[str | None, str | None, object]:
    """The first file or link reference under *el*.

    Returns (href, where it was read, the element that carries it). Only the
    upstream reference is returned; nothing is composed here.
    """
    for name in ("media", "graphic", "ext-link"):
        for candidate in _by_local(el, name):
            href = _xlink_href(candidate)
            if href:
                return href, f"{name}/@xlink:href", candidate
    return None, None, None


def _archive_url(pmcid_norm: str) -> str:
    return f"{_EPMC_REST}/{pmcid_norm}/supplementaryFiles"


def _locator(href, href_source, pmcid_norm: str, has_archive: bool) -> dict:
    """Say where a referenced file can be got from, and no more than that.

    Measured 2026-12-02: the Europe PMC and PMC `bin/` paths for one
    supplementary PDF answered 403, a JavaScript challenge and 404, so no
    per-file URL is built here. The one programmatic route is Europe PMC's
    archive of the article's files, and only for an article that has
    supplementary files; for one without, the same endpoint answered a
    truncated body and then HTTP 500. A member's presence in the archive is
    not known until a download is attempted.
    """
    nothing = {
        "href": href,
        "href_source": href_source,
        "link_kind": "none",
        "file_url": None,
        "archive_url": None,
        "archive_member": None,
    }
    if not href:
        return nothing
    if href.startswith(("http://", "https://")):
        return {**nothing, "link_kind": "url", "file_url": href}
    is_file = href_source is None or not href_source.startswith("ext-link")
    if is_file:
        located = {**nothing, "link_kind": "file"}
        if has_archive:
            located.update(archive_url=_archive_url(pmcid_norm), archive_member=href)
        return located
    # An <ext-link> to something that is neither a URL nor a file
    # ("NCT03525431" is one in the recorded article).
    return nothing


def _supplementary_manifest(root, pmcid_norm: str) -> tuple[list[dict], dict, bool]:
    """(manifest, file href -> id, whether the article has an archive).

    Nothing is fetched. Every field is read from the article XML: what the
    publisher named the file, and which supplementary labels the body's own
    ``<xref>`` elements bind to it. A label the text only mentions, with no
    ``<xref>``, is deliberately not bound -- the recorded article names
    "Supplementary Table 14" that way, and no file reference exists for it.
    """
    materials = list(_by_local(root, "supplementary-material"))
    references = [_file_reference(el) for el in materials]
    has_archive = any(
        href
        and (source is None or not source.startswith("ext-link"))
        and not href.startswith(("http://", "https://"))
        for href, source, _ in references
    )
    manifest: list[dict] = []
    file_index: dict[str, str] = {}
    ids: set[str] = set()
    for el, (href, source, carrier) in zip(materials, references):
        media_type = None
        if carrier is not None:
            main, sub = carrier.get("mimetype"), carrier.get("mime-subtype")
            if main and sub:
                media_type = f"{main}/{sub}"
        identifier = el.get("id") or None
        if identifier:
            ids.add(identifier)
        entry = {
            "id": identifier,
            "label": _text_of(_first_by_local(el, "label")),
            "caption": _text_of(_first_by_local(el, "caption")),
            **_locator(href, source, pmcid_norm, has_archive),
            "media_type": media_type,
        }
        manifest.append(entry)
        if href:
            file_index.setdefault(href, identifier)
    # What the body cites each file as, in order of first appearance.
    cited: dict[str, list[str]] = {identifier: [] for identifier in ids}
    counts: dict[str, int] = {identifier: 0 for identifier in ids}
    for xref in _by_local(root, "xref"):
        text = _text_of(xref)
        if not text:
            continue
        for rid in (xref.get("rid") or "").split():
            if rid in cited:
                counts[rid] += 1
                if text not in cited[rid]:
                    cited[rid].append(text)
    for entry in manifest:
        identifier = entry["id"]
        entry["cited_as"] = cited.get(identifier, [])
        entry["citation_count"] = counts.get(identifier, 0)
    return manifest, file_index, has_archive


def _bounded_int(value, name: str, default: int, minimum: int, maximum: int | None):
    """Read one bounded whole-number argument.

    Returns (value to use, value supplied, error). The supplied value is None
    when the caller gave none, so a caller can tell a default from a bound it
    hit. A value under the minimum is an error rather than something to
    raise: a caller who asks for -5 rows has not said what they meant.
    """
    if value is None:
        return default, None, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return (
            None,
            None,
            f"`{name}` must be a whole number of {minimum} or more, not {value!r}.",
        )
    if isinstance(value, float) and not value.is_integer():
        return (
            None,
            None,
            f"`{name}` must be a whole number of {minimum} or more, not {value!r}.",
        )
    value = int(value)
    if value < minimum:
        return None, None, f"`{name}` must be {minimum} or more, not {value}."
    if maximum is not None and value > maximum:
        return maximum, value, None
    return value, value, None


def _reduction_note(name: str, supplied, used) -> str | None:
    if supplied is not None and supplied != used:
        return f"{name} {supplied} was reduced to the maximum of {used}."
    return None


def _table_options(arguments: dict) -> tuple[dict, str | None]:
    """The new arguments, checked, before anything is fetched."""
    limit, supplied_limit, error = _bounded_int(
        arguments.get("row_limit"), "row_limit", _ROW_LIMIT_DEFAULT, 1, _ROW_LIMIT_MAX
    )
    offset, _, offset_error = _bounded_int(
        arguments.get("row_offset"), "row_offset", 0, 0, None
    )
    cell_chars, supplied_chars, chars_error = _bounded_int(
        arguments.get("max_cell_chars"),
        "max_cell_chars",
        _CELL_CHARS_DEFAULT,
        200,
        _CELL_CHARS_MAX,
    )
    for message in (error, offset_error, chars_error):
        if message:
            return {}, message
    wanted = arguments.get("table_id")
    notes = [
        note
        for note in (
            _reduction_note("row_limit", supplied_limit, limit),
            _reduction_note("max_cell_chars", supplied_chars, cell_chars),
        )
        if note
    ]
    return {
        "table_id": str(wanted).strip() if wanted else None,
        "row_offset": offset,
        "row_limit": limit,
        "max_cell_chars": cell_chars,
        "bounded_inputs_note": " ".join(notes) or None,
        "include_supplements": bool(arguments.get("include_supplements", False)),
    }, None


def _table_rows(table_el) -> tuple[list, list]:
    """The ``<tr>`` elements of one table, split into header and body.

    A ``<tr>`` inside a nested table is not a row of this one.
    """
    parents = {id(child): parent for parent in table_el.iter() for child in parent}
    own = []
    for tr in _by_local(table_el, "tr"):
        ancestor = parents.get(id(tr))
        while ancestor is not None and ancestor.tag.rsplit("}", 1)[-1] != "table":
            ancestor = parents.get(id(ancestor))
        if ancestor is table_el:
            own.append(tr)
    header = [
        tr
        for tr in own
        if any(p.tag.rsplit("}", 1)[-1] == "thead" for p in _ancestors(parents, tr))
    ]
    header_set = set(map(id, header))
    body = [tr for tr in own if id(tr) not in header_set]
    return header, body


def _ancestors(parents: dict, el):
    ancestor = parents.get(id(el))
    while ancestor is not None:
        yield ancestor
        ancestor = parents.get(id(ancestor))


def _table_record(
    wrap, kind: str, pmcid_norm: str, has_archive: bool, file_index: dict, options: dict
) -> dict:
    """Everything the tool can say about one ``<table-wrap>``.

    Every key is always present. For a table that is not rows in the XML the
    row keys are None rather than empty, because an empty list reads as a
    table with no rows.
    """
    record = {
        "id": wrap.get("id") or None,
        "label": _text_of(_first_by_local(wrap, "label")),
        "caption": _text_of(_first_by_local(wrap, "caption")),
        "footnote": _text_of(_first_by_local(wrap, "table-wrap-foot")),
        "kind": kind,
        "column_count": None,
        "header_rows": None,
        "row_count": None,
        "row_offset": options["row_offset"],
        "row_limit": options["row_limit"],
        "returned": None,
        "truncated": None,
        "next_row_offset": None,
        "rows": None,
        "spans": None,
        "cells_truncated": None,
    }
    if kind != "table":
        href, source, _ = _file_reference(wrap)
        record.update(_locator(href, source, pmcid_norm, has_archive))
        record["supplement_id"] = file_index.get(href) if href else None
        return record

    header_rows, body_rows = _table_rows(_first_by_local(wrap, "table"))
    header, _ = _grid(header_rows)
    body, spans = _grid(body_rows)
    offset, limit, cap = (
        options["row_offset"],
        options["row_limit"],
        options["max_cell_chars"],
    )
    rows = []
    cut = 0
    for position, cells in enumerate(body[offset : offset + limit]):
        kept = []
        for cell in cells:
            if isinstance(cell, str) and len(cell) > cap:
                cell = cell[:cap] + _TRUNCATED
                cut += 1
            kept.append(cell)
        rows.append({"row": offset + position + 1, "cells": kept})
    record.update(
        {
            "column_count": max(
                [len(r) for r in header] + [len(r) for r in body], default=0
            ),
            "header_rows": header,
            "row_count": len(body),
            "row_offset": offset,
            "row_limit": limit,
            "returned": len(rows),
            "truncated": offset + len(rows) < len(body),
            "next_row_offset": offset + limit if offset + limit < len(body) else None,
            "rows": rows,
            "spans": spans,
            "cells_truncated": cut,
        }
    )
    if not rows and offset >= len(body):
        record["page_note"] = (
            f"row_offset {offset} is at or beyond the {len(body)} body rows of "
            "this table; there is no further page."
        )
    if options["bounded_inputs_note"]:
        record["bounded_inputs_note"] = options["bounded_inputs_note"]
    return record


def _resolve_table(
    root,
    wanted: str,
    pmcid_norm: str,
    has_archive: bool,
    file_index: dict,
    options: dict,
):
    """Find one table by id, or by a label only one table has."""
    tables = [(wrap, _table_kind(wrap)) for wrap in _by_local(root, "table-wrap")]
    available = [
        {
            "id": wrap.get("id") or None,
            "label": _text_of(_first_by_local(wrap, "label")),
            "kind": kind,
        }
        for wrap, kind in tables
    ]
    listed = (
        ", ".join(
            f"{entry['id'] or '(no id)'} ({entry['label'] or 'no label'}, {entry['kind']})"
            for entry in available
        )
        or "none"
    )
    matches = [t for t in tables if (t[0].get("id") or "") == wanted]
    if not matches:
        matches = [
            t
            for t in tables
            if (_text_of(_first_by_local(t[0], "label")) or "").casefold()
            == wanted.casefold()
        ]
    if len(matches) > 1:
        ids = ", ".join(sorted(wrap.get("id") or "(no id)" for wrap, _ in matches))
        return (
            None,
            (
                f"`table_id` {wanted!r} is the label of more than one table: {ids}. "
                "Ask for one of them by id."
            ),
            available,
        )
    if not matches:
        return (
            None,
            (
                f"`table_id` {wanted!r} is not a table of this article. "
                f"Its tables, as (id, label, kind), are: {listed}."
            ),
            available,
        )
    wrap, kind = matches[0]
    return (
        _table_record(wrap, kind, pmcid_norm, has_archive, file_index, options),
        None,
        available,
    )


def _rows_elsewhere_warning(table: dict, pmcid_norm: str) -> str:
    name = table["label"] or table["id"] or "This table"
    how = {
        "graphic": "it is published as an image",
        "media": "it is a linked file",
        "link": "it is only a link",
    }.get(table["kind"], "only its caption is given")
    text = (
        f"{name} of {pmcid_norm} has no rows in the article XML: {how}, so no "
        "row can be read from here."
    )
    if table.get("archive_url"):
        text += (
            f" Upstream names the file {table['href']}. It is expected to be a "
            f"member of the article's archive at {table['archive_url']}, which is "
            "not checked until a download is attempted."
        )
    elif table.get("file_url"):
        text += (
            f" Upstream links it to {table['file_url']}, which download_file can fetch."
        )
    elif table.get("href"):
        text += (
            f" Upstream names the file {table['href']}, but this article declares "
            "no supplementary files, so no archive is known to hold it; it has to "
            "be opened from the article page."
        )
    return text


def _truncate_sections(sections: dict, max_chars: int) -> None:
    """Cut each section's text to ``max_chars``, marking where it was cut."""
    for key, val in sections.items():
        if isinstance(val, str) and len(val) > max_chars:
            sections[key] = val[:max_chars] + "... [truncated]"
        elif isinstance(val, list):
            for entry in val:
                if isinstance(entry, dict) and isinstance(entry.get("text"), str):
                    if len(entry["text"]) > max_chars:
                        entry["text"] = entry["text"][:max_chars] + "... [truncated]"


@register_tool("EuropePMCTool")
class EuropePMCTool(BaseTool):
    """
    Tool to search for articles on Europe PMC including abstracts.
    """

    def __init__(
        self,
        tool_config,
        base_url="https://www.ebi.ac.uk/europepmc/webservices/rest/search",
    ):
        super().__init__(tool_config)
        self.base_url = base_url
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json",
                # Some upstreams (notably NCBI/PMC) return 403 for the default
                # python-requests User-Agent. Set a conservative browser UA.
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
            }
        )

    def run(self, arguments):
        query = arguments.get("query")
        limit = arguments.get("limit") or arguments.get("page_size") or 5
        enrich_missing_abstract = bool(arguments.get("enrich_missing_abstract", False))
        extract_terms_from_fulltext = arguments.get("extract_terms_from_fulltext")
        require_has_ft = bool(arguments.get("require_has_ft", False))
        fulltext_terms = arguments.get("fulltext_terms")
        if not query:
            return {"status": "error", "error": "`query` parameter is required."}
        terms = (
            [t.strip() for t in fulltext_terms if isinstance(t, str) and t.strip()]
            if isinstance(fulltext_terms, list)
            else []
        )
        if terms:
            require_has_ft = True

            def _escape_phrase(s: str) -> str:
                # Europe PMC uses a Lucene-like syntax; keep this conservative.
                return s.replace('"', '\\"')

            clause = " OR ".join([f'BODY:"{_escape_phrase(t)}"' for t in terms])
            query = f"({query}) AND ({clause})"
        if require_has_ft:
            query = f"({query}) AND HAS_FT:Y"
        articles, hit_count = self._search(
            query,
            limit,
            enrich_missing_abstract=enrich_missing_abstract,
            extract_terms_from_fulltext=extract_terms_from_fulltext,
        )
        if hit_count is None and articles and articles[0].get("error"):
            failure = articles[0]
            result = {
                "status": "error",
                "error": failure["error"],
                "retryable": bool(failure.get("retryable")),
                "metadata": {
                    "query": query,
                    "source": "Europe PMC",
                    "total_results": None,
                },
            }
            for key in ("status_code", "reason"):
                if failure.get(key) is not None:
                    result[key] = failure[key]
            return result
        metadata = {
            "count": len(articles),
            "query": query,
            "source": "Europe PMC",
        }
        result = {"status": "success", "data": articles, "metadata": metadata}

        # `count` is the number of records returned, which on its own is
        # indistinguishable from the number of records that matched. Europe PMC
        # reports the real figure as `hitCount` in every search response
        # (verified live: .../search?query=NSCLC+radiogenomics+EGFR+CT+radiomics+
        # TCIA&format=json&pageSize=1 -> "hitCount": 103); it used to be parsed
        # and thrown away. Surface it, and say plainly when the returned set is
        # only a slice of it.
        metadata["total_results"] = hit_count
        if hit_count is None:
            return result
        _disclose_truncation(result, len(articles), hit_count, max_limit=1000)
        return result

    def _local_name(self, tag: str) -> str:
        return tag.rsplit("}", 1)[-1] if "}" in tag else tag

    def _extract_abstract_from_fulltext_xml(self, xml_text: str) -> str | None:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return None

        for el in root.iter():
            if self._local_name(el.tag).lower() == "abstract":
                text = " ".join("".join(el.itertext()).split())
                if text:
                    return text
        return None

    def _build_fulltext_xml_url(
        self, *, source_db: str | None, article_id: str | None, pmcid: str | None
    ) -> str | None:
        if pmcid:
            return (
                f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
            )
        if source_db and article_id:
            return f"https://www.ebi.ac.uk/europepmc/webservices/rest/{source_db}/{article_id}/fullTextXML"
        return None

    def _build_pmc_oai_url(self, pmcid: str | None) -> str | None:
        """
        Build an NCBI PMC OAI-PMH URL to retrieve JATS XML for a PMC article.

        Europe PMC fullTextXML is not always available even when an article is in PMC.
        The OAI endpoint provides a robust fallback for extracting full text/abstract.
        """
        if not isinstance(pmcid, str):
            return None
        s = pmcid.strip()
        if not s:
            return None
        s = s.upper()
        if s.startswith("PMC"):
            s = s[3:]
        if not s.isdigit():
            return None
        return (
            "https://www.ncbi.nlm.nih.gov/pmc/oai/oai.cgi"
            f"?verb=GetRecord&metadataPrefix=pmc&identifier=oai:pubmedcentral.nih.gov:{s}"
        )

    def _fetch_fulltext_with_trace(
        self, *, fulltext_url: str | None, pmcid: str | None, timeout: int = 20
    ) -> dict:
        return _fetch_fulltext_with_trace(
            self.session,
            europe_fulltext_xml_url=fulltext_url,
            pmcid=pmcid,
            timeout=timeout,
        )

    @staticmethod
    def _is_search_payload(payload):
        """True for a real Europe PMC search body (it always has hitCount or resultList)."""
        return isinstance(payload, dict) and (
            "hitCount" in payload or "resultList" in payload
        )

    def _search(
        self,
        query,
        limit,
        *,
        enrich_missing_abstract: bool = False,
        extract_terms_from_fulltext: list | None = None,
        lite: bool = True,
    ) -> tuple[list, int | None]:
        """Run the Europe PMC search.

        Returns ``(articles, hit_count)`` where ``hit_count`` is the total
        number of records matching the query upstream (Europe PMC's
        ``hitCount``), or ``None`` when the search failed and no total is
        known. The caller needs the total to tell a truncated page apart from
        a complete result set.

        ``lite=False`` skips the second request, which only fetches the journal
        title, and reads it from the core record instead. A tool that sends
        many queries (``ACMG_search_variant_literature``) halves its requests
        that way.
        """
        # First try core mode to get abstracts
        core_params = {
            "query": query,
            "resultType": "core",
            "pageSize": limit,
            "format": "json",
        }
        core_response = request_with_retry(
            self.session,
            "GET",
            self.base_url,
            params=core_params,
            timeout=20,
            max_attempts=3,
        )

        # The core request is the mandatory one. Its status is checked before the
        # lite request below, so a core failure is returned at once and an
        # unavailable lite call can neither mask it nor delay it.
        if core_response.status_code != 200:
            return [
                {
                    "title": "Error",
                    "abstract": None,
                    "authors": [],
                    "journal": None,
                    "year": None,
                    "doi": None,
                    "url": None,
                    "citations": 0,
                    "open_access": False,
                    "keywords": [],
                    "source": "Europe PMC",
                    "error": f"Europe PMC API error {core_response.status_code}",
                    "status_code": core_response.status_code,
                    "reason": core_response.reason,
                    "retryable": core_response.status_code
                    in (408, 429, 500, 502, 503, 504),
                }
            ], None

        # Get core mode results
        try:
            core_payload = core_response.json()
        except ValueError:
            return [
                {
                    "title": "Error",
                    "abstract": None,
                    "authors": [],
                    "journal": None,
                    "year": None,
                    "doi": None,
                    "url": None,
                    "citations": 0,
                    "open_access": False,
                    "keywords": [],
                    "source": "Europe PMC",
                    "error": "Europe PMC returned invalid JSON",
                    "retryable": True,
                }
            ], None

        if not self._is_search_payload(core_payload):
            # HTTP 200 with a body that is not a search response: seen live, a query
            # with 66,695 hits came back as 0 results and no hitCount, reported as
            # a successful empty search. A genuine empty result carries hitCount 0,
            # so retry once and otherwise report a retryable error.
            time.sleep(0.5)
            retry = request_with_retry(
                self.session,
                "GET",
                self.base_url,
                params=core_params,
                timeout=20,
                max_attempts=3,
            )
            try:
                core_payload = retry.json() if retry.status_code == 200 else None
            except ValueError:
                core_payload = None
            if not self._is_search_payload(core_payload):
                return [
                    {
                        "title": "Error",
                        "abstract": None,
                        "authors": [],
                        "journal": None,
                        "year": None,
                        "doi": None,
                        "url": None,
                        "citations": 0,
                        "open_access": False,
                        "keywords": [],
                        "source": "Europe PMC",
                        "error": "Europe PMC returned an unexpected response "
                        "(no hitCount or resultList), so the result count is unknown",
                        "retryable": True,
                    }
                ], None

        hit_count = core_payload.get("hitCount")
        try:
            hit_count = int(hit_count)
        except (TypeError, ValueError):
            hit_count = None

        # Only now that the core search has succeeded: try lite mode for journal
        # information.
        core_results = core_payload.get("resultList", {}).get("result", [])
        lite_map = {}
        if lite:
            lite_params = {
                "query": query,
                "resultType": "lite",
                "pageSize": limit,
                "format": "json",
            }
            lite_response = request_with_retry(
                self.session,
                "GET",
                self.base_url,
                params=lite_params,
                timeout=20,
                max_attempts=3,
            )

            # If lite mode also succeeds, get journal information
            if lite_response.status_code == 200:
                try:
                    lite_payload = lite_response.json()
                except ValueError:
                    lite_payload = {}
                lite_results = lite_payload.get("resultList", {}).get("result", [])
                lite_map = {rec.get("id"): rec for rec in lite_results}

        articles = []
        for rec in core_results:
            # Extract basic information
            title = rec.get("title")
            raw_abstract = rec.get("abstractText") or None
            # Strip HTML tags that sometimes appear in EuropePMC abstracts
            if raw_abstract and "<" in raw_abstract:
                abstract = _extract_text_from_html(raw_abstract) or raw_abstract
            else:
                abstract = raw_abstract
            year = rec.get("pubYear")

            # Extract author information
            authors = []
            author_list = rec.get("authorList", {}).get("author", [])
            if isinstance(author_list, list):
                for author in author_list:
                    if isinstance(author, dict):
                        full_name = author.get("fullName", "")
                        if full_name:
                            authors.append(full_name)
            elif isinstance(author_list, dict):
                full_name = author_list.get("fullName", "")
                if full_name:
                    authors.append(full_name)

            # Get journal information from lite mode
            journal = None
            if rec.get("id") in lite_map:
                lite_rec = lite_map[rec["id"]]
                journal = lite_rec.get("journalTitle")

            # Without the lite request the journal is in the core record.
            if not journal and not lite:
                journal_info = rec.get("journalInfo")
                if isinstance(journal_info, dict):
                    journal_info = journal_info.get("journal")
                if isinstance(journal_info, dict):
                    journal = journal_info.get("title")

            # If still no journal information, use source field
            if not journal:
                journal = rec.get("source")

            # Extract DOI
            doi = rec.get("doi") or None
            doi_url = f"https://doi.org/{doi}" if doi else None

            source_db = rec.get("source") or None
            article_id = rec.get("id") or None
            pmid = rec.get("pmid") or None
            pmcid = rec.get("pmcid") or None

            if isinstance(pmcid, str):
                pmcid = pmcid.strip() or None

            # Extract citation count
            citations = rec.get("citedByCount", 0)
            if citations:
                try:
                    citations = int(citations)
                except (ValueError, TypeError):
                    citations = 0

            # Extract open access status
            open_access_raw = rec.get("isOpenAccess", False)
            # Normalize to boolean (API can return 'Y'/'N' or True/False)
            if isinstance(open_access_raw, str):
                open_access = open_access_raw.upper() == "Y"
            else:
                open_access = bool(open_access_raw)

            # Extract keywords from keywordList (author-supplied keywords)
            keywords = []
            kw_list = rec.get("keywordList", {})
            if isinstance(kw_list, dict):
                kw_data = kw_list.get("keyword", [])
                if isinstance(kw_data, list):
                    keywords.extend(kw_data)
                elif isinstance(kw_data, str):
                    keywords.append(kw_data)

            # Build URL
            url = (
                f"https://europepmc.org/article/{source_db}/{article_id}"
                if source_db and article_id
                else None
            )
            # Only generate fulltext XML URL for open-access articles (Feature-125A-004)
            fulltext_xml_url = (
                self._build_fulltext_xml_url(
                    source_db=source_db, article_id=article_id, pmcid=pmcid
                )
                if open_access
                else None
            )

            articles.append(
                {
                    "title": title or "Title not available",
                    "abstract": abstract,
                    "authors": authors,
                    "journal": journal or None,
                    "year": year,
                    # Earliest of the electronic and print dates; the
                    # FIRST_PDATE search field filters on it.
                    "first_publication_date": rec.get("firstPublicationDate") or None,
                    "doi": doi,
                    "url": url,
                    "source_db": source_db,
                    "article_id": article_id,
                    "pmid": pmid,
                    "pmcid": pmcid,
                    "doi_url": doi_url,
                    "fulltext_xml_url": fulltext_xml_url,
                    "citations": citations,
                    "open_access": open_access,
                    "keywords": keywords,
                    "source": "Europe PMC",
                    "data_quality": {
                        "has_abstract": bool(abstract),
                        "has_authors": bool(authors),
                        "has_journal": bool(journal),
                        "has_year": bool(year),
                        "has_doi": bool(doi),
                        "has_citations": bool(citations and citations > 0),
                        "has_keywords": bool(keywords),
                        "has_url": bool(url),
                    },
                }
            )

        if enrich_missing_abstract:
            # Keep enrichment bounded to avoid slow calls.
            max_enrich = min(int(limit) if limit else 5, 3)
            enriched = 0
            for a in articles:
                if enriched >= max_enrich:
                    break
                if not isinstance(a, dict):
                    continue
                if a.get("abstract"):
                    continue
                fulltext_url = a.get("fulltext_xml_url")
                if not isinstance(fulltext_url, str) or not fulltext_url:
                    continue
                fetch = self._fetch_fulltext_with_trace(
                    fulltext_url=fulltext_url, pmcid=a.get("pmcid"), timeout=20
                )
                content = fetch.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue

                abstract_from_fulltext = None
                if fetch.get("format") == "xml":
                    abstract_from_fulltext = self._extract_abstract_from_fulltext_xml(
                        content
                    )
                elif fetch.get("format") == "html":
                    abstract_from_fulltext = _extract_abstract_from_pmc_html(content)

                if abstract_from_fulltext:
                    a["abstract"] = abstract_from_fulltext
                    a["abstract_source"] = fetch.get("source") or "fulltext"
                    a["abstract_retrieval_trace"] = fetch.get("trace") or []
                    if isinstance(a.get("data_quality"), dict):
                        a["data_quality"]["has_abstract"] = True
                    enriched += 1

        # Extract fulltext snippets if requested
        if extract_terms_from_fulltext and isinstance(
            extract_terms_from_fulltext, list
        ):
            # Filter valid terms -- accept any number, process in batches of 5
            all_valid_terms = [
                t.strip()
                for t in extract_terms_from_fulltext
                if isinstance(t, str) and t.strip()
            ]

            if all_valid_terms:
                # Chunk terms into batches of 5 to stay within safe limits
                batch_size = 5
                term_batches = [
                    all_valid_terms[i : i + batch_size]
                    for i in range(0, len(all_valid_terms), batch_size)
                ]

                # Process up to 3 OA articles to avoid latency
                max_snippet_articles = 3
                processed = 0

                for a in articles:
                    if processed >= max_snippet_articles:
                        break
                    if not isinstance(a, dict):
                        continue
                    # Only process open access articles with fulltext URLs
                    if not a.get("open_access"):
                        continue
                    fulltext_url = a.get("fulltext_xml_url")
                    if not isinstance(fulltext_url, str) or not fulltext_url:
                        continue

                    # Extract snippets using the existing tool logic
                    try:
                        fetch = self._fetch_fulltext_with_trace(
                            fulltext_url=fulltext_url, pmcid=a.get("pmcid"), timeout=30
                        )
                        content = fetch.get("content")
                        if not isinstance(content, str) or not content.strip():
                            continue

                        if fetch.get("format") == "xml":
                            try:
                                root = ET.fromstring(content or "")
                                text = " ".join("".join(root.itertext()).split())
                            except ET.ParseError:
                                continue
                        else:
                            text = _extract_text_from_html(content)

                        # Extract snippets around terms, processing all batches
                        snippets = []
                        total_chars = 0
                        max_total_chars = 8000
                        window_chars = 220
                        max_snippets_per_term = 3
                        low = text.lower()

                        for batch in term_batches:
                            for term in batch:
                                needle = term.lower()
                                found = 0
                                for m in re.finditer(re.escape(needle), low):
                                    if found >= max_snippets_per_term:
                                        break
                                    start = max(0, m.start() - window_chars)
                                    end = min(len(text), m.end() + window_chars)
                                    snippet = text[start:end].strip()
                                    if total_chars + len(snippet) > max_total_chars:
                                        break
                                    snippets.append({"term": term, "snippet": snippet})
                                    total_chars += len(snippet)
                                    found += 1
                            # Stop processing more batches if char budget exhausted
                            if total_chars >= max_total_chars:
                                break

                        if snippets:
                            a["fulltext_snippets"] = snippets
                            a["fulltext_snippets_count"] = len(snippets)
                            a["fulltext_snippets_source"] = fetch.get("source")
                            a["fulltext_snippets_retrieval_trace"] = (
                                fetch.get("trace") or []
                            )

                        processed += 1
                    except Exception:
                        # Silently skip articles that fail snippet extraction
                        continue

        return articles, hit_count


_PHRASE_OR_WORD = re.compile(r'"[^"]*"|\w+(?:[-\']\w+)*')
_WORD = re.compile(r"\w+(?:[-\']\w+)*")
# Europe PMC reads these as operators in either case: TITLE_ABS:(intussusception
# adult or child) returned 4,845 hits against 12 without the "or" (2026-10-10).
_OPERATOR_WORDS = frozenset({"and", "or", "not"})


def _search_terms(text: str) -> list:
    """Quoted phrases (when the quotes pair up) and words, nothing else.

    Inside a field clause any other syntax silently changes the search
    (measured: ``TITLE_ABS:(scaphoid "fracture)`` returns 0 hits and
    ``TITLE_ABS:(intussusception (adult)`` 2,147 instead of 973); a colon
    makes a word a field name, a leading ``-`` excludes it, and bare
    AND/OR/NOT are operators. Parentheses add nothing to an implicit AND.
    """
    if text.count('"') % 2:
        text = text.replace('"', " ")
    terms = []
    for token in _PHRASE_OR_WORD.findall(text):
        if token.startswith('"'):
            words = _WORD.findall(token)
            if words:
                terms.append(_with_us_spelling('"%s"' % " ".join(words)))
        elif token.lower() not in _OPERATOR_WORDS:
            terms.append(_with_us_spelling(token))
    return terms


def _with_us_spelling(term: str) -> str:
    """A British spelling also searched in its American form: Europe PMC does
    not fold them ("carcinoid tumour" 908 case reports, "carcinoid tumor"
    3,593, both 4,413)."""
    american = us_spelling(term)
    return term if american == term else "(%s OR %s)" % (term, american)


def _date_bound(value, key, year_suffix):
    """``(date, error)`` for a published_after / published_before value."""
    if value in (None, ""):
        return None, None
    value = str(value).strip()
    if not re.fullmatch(r"\d{4}(-\d{2}-\d{2})?", value):
        return None, f"`{key}` must be a year (2019) or a date (2019-06-30)."
    return (value if len(value) > 4 else value + year_suffix), None


@register_tool("EuropePMCCaseReportsTool")
class EuropePMCCaseReportsTool(EuropePMCTool):
    """Published case reports on a condition, with their abstracts."""

    MAX_LIMIT = 25

    def run(self, arguments):
        query = arguments.get("query")
        terms = _search_terms(query) if isinstance(query, str) else []
        if not terms:
            return {
                "status": "error",
                "error": "`query` is required: the condition, presentation or "
                "treatment to find case reports about, e.g. 'axial torsion of "
                "Meckel diverticulum'.",
            }
        try:
            limit = int(arguments.get("limit") or 5)
        except (TypeError, ValueError):
            return {
                "status": "error",
                "error": f"`limit` must be an integer from 1 to {self.MAX_LIMIT}.",
            }
        limit = min(max(limit, 1), self.MAX_LIMIT)
        after, after_error = _date_bound(
            arguments.get("published_after"), "published_after", "-01-01"
        )
        before, before_error = _date_bound(
            arguments.get("published_before"), "published_before", "-12-31"
        )
        if after_error or before_error:
            return {"status": "error", "error": after_error or before_error}
        filters = ['PUB_TYPE:"Case Reports"']
        if after or before:
            filters.append(
                "FIRST_PDATE:[%s TO %s]"
                % (after or "1800-01-01", before or "3000-12-31")
            )

        def search(joiner):
            clause = "TITLE_ABS:(%s)" % joiner.join(terms)
            search_query = " AND ".join([clause] + filters)
            return (search_query, *self._search(search_query, limit))

        search_query, articles, hit_count = search(" ")
        matching = (
            "every query word in the title or abstract of an article Europe PMC "
            "types as a case report, ranked by relevance"
        )
        if hit_count == 0 and len(terms) > 1:
            # Europe PMC ANDs the words and does not stem them, so a long
            # description of a patient usually matches nothing. Fall back to
            # any of the words, ranked by relevance (the rarest words decide).
            search_query, articles, hit_count = search(" OR ")
            matching = (
                "ANY query word: no case report has all of them in its title or "
                "abstract, so these are the most relevant reports matching some "
                "of them; check each against the case. A shorter query naming only "
                "the condition (2-5 words) matches more precisely."
            )
        if hit_count is None:
            failure = articles[0] if articles else {}
            return {
                "status": "error",
                "error": failure.get("error") or "Europe PMC search failed",
                "retryable": bool(failure.get("retryable")),
                "query": search_query,
            }
        result = {
            "status": "success",
            "data": articles,
            "metadata": {
                "count": len(articles),
                "total_results": hit_count,
                "query": search_query,
                "matching": matching,
                "source": "Europe PMC",
            },
        }
        if hit_count == 0:
            result["metadata"]["hint"] = (
                "No case report has this in its title or abstract. Europe PMC does "
                "not stem words: try the singular, or another name for the condition."
            )
        _disclose_truncation(result, len(articles), hit_count, self.MAX_LIMIT)
        return result


@register_tool("EuropePMCFullTextSnippetsTool")
class EuropePMCFullTextSnippetsTool(BaseTool):
    """
    Fetch Europe PMC fullTextXML (open access) and return bounded text snippets
    around user-provided terms. This helps answer questions where the crucial
    detail is present in the full text (e.g., methods/section titles) but not
    necessarily in the abstract.
    """

    def __init__(self, tool_config):
        super().__init__(tool_config)
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/xml, text/xml;q=0.9, */*;q=0.8",
                # NCBI/PMC frequently blocks the default python-requests UA.
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
            }
        )

    def _build_pmc_html_url(self, pmcid: str | None) -> str | None:
        if not isinstance(pmcid, str):
            return None
        s = pmcid.strip()
        if not s:
            return None
        s = s if s.upper().startswith("PMC") else f"PMC{s}"
        return f"https://pmc.ncbi.nlm.nih.gov/articles/{s}/"

    def _build_pmc_oai_url(self, pmcid: str | None) -> str | None:
        if not isinstance(pmcid, str):
            return None
        s = pmcid.strip()
        if not s:
            return None
        s = s.upper()
        if s.startswith("PMC"):
            s = s[3:]
        if not s.isdigit():
            return None
        return (
            "https://www.ncbi.nlm.nih.gov/pmc/oai/oai.cgi"
            f"?verb=GetRecord&metadataPrefix=pmc&identifier=oai:pubmedcentral.nih.gov:{s}"
        )

    def _build_fulltext_xml_url(self, arguments: dict) -> str | None:
        fulltext_xml_url = arguments.get("fulltext_xml_url")
        if isinstance(fulltext_xml_url, str) and fulltext_xml_url.strip():
            return fulltext_xml_url.strip()

        pmcid = arguments.get("pmcid")
        if isinstance(pmcid, str) and pmcid.strip():
            pmcid = pmcid.strip()
            pmcid = pmcid if pmcid.upper().startswith("PMC") else f"PMC{pmcid}"
            return (
                f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
            )

        source_db = arguments.get("source_db") or arguments.get("source")
        article_id = arguments.get("article_id")
        if (
            isinstance(source_db, str)
            and source_db.strip()
            and isinstance(article_id, str)
            and article_id.strip()
        ):
            return f"https://www.ebi.ac.uk/europepmc/webservices/rest/{source_db.strip()}/{article_id.strip()}/fullTextXML"

        return None

    def _extract_text(self, xml_text: str) -> str:
        root = ET.fromstring(xml_text)
        # Collapse whitespace to make snippets readable and stable.
        return " ".join("".join(root.itertext()).split())

    def _extract_text_from_html(self, html_text: str) -> str:
        return _extract_text_from_html(html_text or "")

    def run(self, arguments):
        fulltext_url = self._build_fulltext_xml_url(arguments)
        terms = arguments.get("terms")
        if terms is None:
            terms = arguments.get("keywords")

        if not fulltext_url:
            return {
                "status": "error",
                "error": "Provide `fulltext_xml_url`, or `pmcid`, or (`source_db` + `article_id`).",
                "retryable": False,
            }
        if not isinstance(terms, list) or not [
            t for t in terms if isinstance(t, str) and t.strip()
        ]:
            return {
                "status": "error",
                "error": "Provide a non-empty list of search terms via `terms` (preferred) or `keywords` (alias).",
                "retryable": False,
            }

        try:
            window_chars = int(arguments.get("window_chars", 220))
        except (TypeError, ValueError):
            window_chars = 220
        window_chars = max(20, min(window_chars, 2000))

        try:
            max_snippets_per_term = int(arguments.get("max_snippets_per_term", 3))
        except (TypeError, ValueError):
            max_snippets_per_term = 3
        max_snippets_per_term = max(1, min(max_snippets_per_term, 10))

        try:
            max_total_chars = int(arguments.get("max_total_chars", 8000))
        except (TypeError, ValueError):
            max_total_chars = 8000
        max_total_chars = max(1000, min(max_total_chars, 50000))

        fetch = _fetch_fulltext_with_trace(
            self.session,
            europe_fulltext_xml_url=fulltext_url,
            pmcid=arguments.get("pmcid"),
            timeout=30,
        )
        content = fetch.get("content")
        if not isinstance(content, str) or not content.strip():
            return {
                "status": "error",
                "error": "Full text fetch failed",
                "url": fetch.get("url") or fulltext_url,
                "status_code": fetch.get("status_code"),
                "retryable": fetch.get("status_code") in (408, 429, 500, 502, 503, 504),
                "retrieval_trace": fetch.get("trace") or [],
            }

        try:
            if fetch.get("format") == "xml":
                text = self._extract_text(content)
            else:
                text = _extract_text_from_html(content)
        except ET.ParseError:
            return {
                "status": "error",
                "error": "Full text returned invalid XML",
                "url": fetch.get("url") or fulltext_url,
                "retryable": True,
                "retrieval_trace": fetch.get("trace") or [],
            }

        snippets = []
        total_chars = 0
        low = text.lower()

        for raw_term in terms:
            if not isinstance(raw_term, str):
                continue
            term = raw_term.strip()
            if not term:
                continue

            needle = term.lower()
            found = 0
            for m in re.finditer(re.escape(needle), low):
                if found >= max_snippets_per_term:
                    break
                start = max(0, m.start() - window_chars)
                end = min(len(text), m.end() + window_chars)
                snippet = text[start:end].strip()
                # Bound total output size
                if total_chars + len(snippet) > max_total_chars:
                    break
                snippets.append({"term": term, "snippet": snippet})
                total_chars += len(snippet)
                found += 1

        return {
            "status": "success",
            "url": fetch.get("url"),
            "source": fetch.get("source"),
            "format": fetch.get("format"),
            "content_type": fetch.get("content_type"),
            "retrieval_trace": fetch.get("trace") or [],
            "snippets": snippets,
            "snippets_count": len(snippets),
            "truncated": total_chars >= max_total_chars,
        }


@register_tool("EuropePMCFullTextFetchTool")
class EuropePMCFullTextFetchTool(BaseTool):
    """
    Fetch full text content for a PMC article with deterministic fallbacks and
    machine-readable provenance (retrieval_trace).

    This tool is intended for machine consumption: it always returns a structured
    status payload and, when successful, includes source/format/content_type.
    """

    def __init__(self, tool_config):
        super().__init__(tool_config)
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/xml, text/xml;q=0.9, text/html;q=0.8, */*;q=0.7",
                # NCBI/PMC frequently blocks the default python-requests UA.
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
            }
        )

    def _build_fulltext_xml_url(self, arguments: dict) -> str | None:
        fulltext_xml_url = arguments.get("fulltext_xml_url")
        if isinstance(fulltext_xml_url, str) and fulltext_xml_url.strip():
            return fulltext_xml_url.strip()

        pmcid = arguments.get("pmcid")
        if isinstance(pmcid, str) and pmcid.strip():
            pmcid = pmcid.strip()
            pmcid = pmcid if pmcid.upper().startswith("PMC") else f"PMC{pmcid}"
            return (
                f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
            )

        source_db = arguments.get("source_db") or arguments.get("source")
        article_id = arguments.get("article_id")
        if (
            isinstance(source_db, str)
            and source_db.strip()
            and isinstance(article_id, str)
            and article_id.strip()
        ):
            return f"https://www.ebi.ac.uk/europepmc/webservices/rest/{source_db.strip()}/{article_id.strip()}/fullTextXML"

        return None

    def run(self, arguments):
        fulltext_url = self._build_fulltext_xml_url(arguments)
        pmcid = arguments.get("pmcid")

        output_format = arguments.get("output_format", "text")
        if output_format not in ("text", "raw"):
            output_format = "text"

        include_raw = bool(arguments.get("include_raw", False))

        try:
            max_chars = int(arguments.get("max_chars", 200000))
        except (TypeError, ValueError):
            max_chars = 200000
        max_chars = max(1000, min(max_chars, 2_000_000))

        try:
            max_raw_chars = int(arguments.get("max_raw_chars", 200000))
        except (TypeError, ValueError):
            max_raw_chars = 200000
        max_raw_chars = max(1000, min(max_raw_chars, 2_000_000))

        try:
            timeout = int(arguments.get("timeout", 30))
        except (TypeError, ValueError):
            timeout = 30
        timeout = max(5, min(timeout, 120))

        if not fulltext_url and not isinstance(pmcid, str):
            return {
                "status": "error",
                "error": "Provide `pmcid`, or `fulltext_xml_url`, or (`source_db` + `article_id`).",
                "retryable": False,
            }

        fetch = _fetch_fulltext_with_trace(
            self.session,
            europe_fulltext_xml_url=fulltext_url,
            pmcid=pmcid,
            timeout=timeout,
        )
        content = fetch.get("content")
        if not isinstance(content, str) or not content.strip():
            return {
                "status": "error",
                "error": "Full text fetch failed",
                "url": fetch.get("url") or fulltext_url,
                "status_code": fetch.get("status_code"),
                "retryable": fetch.get("status_code") in (408, 429, 500, 502, 503, 504),
                "retrieval_trace": fetch.get("trace") or [],
            }

        raw_out = None
        truncated_raw = False
        if include_raw:
            raw_out = content[:max_raw_chars]
            truncated_raw = len(content) > max_raw_chars

        if output_format == "raw":
            return {
                "status": "success",
                "url": fetch.get("url"),
                "source": fetch.get("source"),
                "format": fetch.get("format"),
                "content_type": fetch.get("content_type"),
                "retrieval_trace": fetch.get("trace") or [],
                "content": content[:max_chars],
                "truncated": len(content) > max_chars,
                "raw": raw_out,
                "raw_truncated": truncated_raw if include_raw else None,
            }

        # output_format == "text"
        try:
            if fetch.get("format") == "xml":
                root = ET.fromstring(content or "")
                text = " ".join("".join(root.itertext()).split())
            else:
                text = _extract_text_from_html(content)
        except ET.ParseError:
            return {
                "status": "error",
                "error": "Full text returned invalid XML",
                "url": fetch.get("url") or fulltext_url,
                "retryable": True,
                "retrieval_trace": fetch.get("trace") or [],
            }

        out_text = text[:max_chars]
        return {
            "status": "success",
            "url": fetch.get("url"),
            "source": fetch.get("source"),
            "format": fetch.get("format"),
            "content_type": fetch.get("content_type"),
            "retrieval_trace": fetch.get("trace") or [],
            "text": out_text,
            "truncated": len(text) > max_chars,
            "raw": raw_out,
            "raw_truncated": truncated_raw if include_raw else None,
        }


@register_tool("EuropePMCRESTTool")
class EuropePMCRESTTool(BaseTool):
    """
    Generic REST tool for Europe PMC API endpoints.
    Supports citations, references, and other article-related endpoints.
    """

    def __init__(self, tool_config):
        super().__init__(tool_config)
        self.base_url = "https://www.ebi.ac.uk/europepmc/webservices/rest"
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        self.timeout = 30

    def _build_url(self, arguments):
        """Build URL from endpoint template and arguments, applying schema defaults for missing path params."""
        endpoint = self.tool_config["fields"]["endpoint"]
        url = endpoint

        # Merge schema defaults so optional path params (e.g. {source}) are always substituted
        props = self.tool_config.get("parameter", {}).get("properties", {})
        merged = {k: v.get("default") for k, v in props.items() if "default" in v}
        merged.update(arguments)

        for key, value in merged.items():
            placeholder = f"{{{key}}}"
            if placeholder in url and value is not None:
                url = url.replace(placeholder, str(value))
        return url

    def run(self, arguments):
        """Execute the Europe PMC REST API request."""
        try:
            props = self.tool_config.get("parameter", {}).get("properties", {})
            page = arguments.get("page", props.get("page", {}).get("default", 1))
            page_size = arguments.get(
                "page_size", props.get("page_size", {}).get("default", 25)
            )
            if isinstance(page, bool) or not isinstance(page, int) or page < 1:
                return {
                    "status": "error",
                    "error": "page must be an integer greater than or equal to 1",
                    "parameter": "page",
                }
            if (
                isinstance(page_size, bool)
                or not isinstance(page_size, int)
                or not 1 <= page_size <= 1000
            ):
                return {
                    "status": "error",
                    "error": "page_size must be an integer between 1 and 1000",
                    "parameter": "page_size",
                }
            arguments = dict(arguments)
            arguments["page"] = page
            arguments["page_size"] = page_size
            url = self._build_url(arguments)

            # Extract query parameters (those not in URL path)
            params = {"format": "json"}
            endpoint_template = self.tool_config["fields"]["endpoint"]

            # Add parameters that are not path parameters
            for key, value in arguments.items():
                placeholder = f"{{{key}}}"
                if placeholder not in endpoint_template and value is not None:
                    # Europe PMC expects pageSize, not page_size; limit maps to pageSize too
                    if key in ("page_size", "limit"):
                        params["pageSize"] = value
                    else:
                        params[key] = value

            response = request_with_retry(
                self.session,
                "GET",
                url,
                params=params,
                timeout=self.timeout,
                max_attempts=3,
            )

            if response.status_code == 200:
                data = response.json()
                container_key = self.tool_config.get("fields", {}).get(
                    "record_container"
                )
                record_key = self.tool_config.get("fields", {}).get("record_key")
                container = data.get(container_key) if isinstance(data, dict) else None
                records = (
                    container.get(record_key, []) if isinstance(container, dict) else []
                )
                if not isinstance(records, list):
                    records = []
                total = data.get("hitCount") if isinstance(data, dict) else None
                total_is_exact = isinstance(total, int) and not isinstance(total, bool)
                returned = len(records)
                consumed = (page - 1) * page_size + returned
                has_more = bool(total_is_exact and returned and consumed < total)
                return {
                    "status": "success",
                    "data": data,
                    "url": response.url,
                    "count": returned,
                    "metadata": {
                        "returned": returned,
                        "total_results": total if total_is_exact else None,
                        "total_results_is_exact": total_is_exact,
                        "page": page,
                        "page_size": page_size,
                        "total_pages": (
                            (total + page_size - 1) // page_size
                            if total_is_exact
                            else None
                        ),
                        "has_more": has_more,
                        "next_page": page + 1 if has_more else None,
                        "truncated": page > 1 or has_more,
                        "result_set_complete": bool(
                            total_is_exact and page == 1 and returned == total
                        ),
                        "record_path": f"{container_key}.{record_key}",
                        "pagination_scope": "europe_pmc_hitcount_one_based_page",
                    },
                }
            else:
                return {
                    "status": "error",
                    "error": f"Europe PMC API returned status {response.status_code}",
                    "url": response.url,
                    "status_code": response.status_code,
                    "detail": response.text[:200] if response.text else None,
                }

        except Exception as e:
            return {
                "status": "error",
                "error": f"Europe PMC API request failed: {str(e)}",
                "url": url if "url" in locals() else None,
            }


@register_tool("EuropePMCStructuredFullTextTool")
class EuropePMCStructuredFullTextTool(BaseTool):
    """
    Retrieve and parse full-text XML from Europe PMC into structured sections
    (title, abstract, introduction, methods, results, discussion, figures,
    tables, references).  Accepts a PMC ID or PMID (auto-resolved via the
    Europe PMC search API).
    """

    _SECTION_KEYWORDS: dict[str, list[str]] = {
        "introduction": ["introduction", "background", "intro"],
        "methods": [
            "methods",
            "materials and methods",
            "material and methods",
            "methodology",
            "experimental",
            "experimental procedures",
            "study design",
            "patients and methods",
        ],
        "results": ["results", "findings"],
        "discussion": ["discussion"],
        "conclusions": ["conclusions", "conclusion", "summary"],
        "acknowledgments": ["acknowledgments", "acknowledgements", "funding"],
    }

    def __init__(self, tool_config):
        super().__init__(tool_config)
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/xml, text/xml;q=0.9, */*;q=0.8",
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
            }
        )

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _local(tag: str) -> str:
        """Strip XML namespace prefix."""
        return tag.rsplit("}", 1)[-1] if "}" in tag else tag

    @staticmethod
    def _itertext(el) -> str:
        """Collapse all text under *el* into a single whitespace-normalised string."""
        return " ".join("".join(el.itertext()).split())

    def _resolve_pmid_to_pmcid(self, pmid: str) -> str | None:
        """Use Europe PMC search to convert a PMID to a PMCID."""
        url = (
            "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
            f"?query=EXT_ID:{pmid}&format=json&pageSize=1"
        )
        try:
            resp = request_with_retry(
                self.session, "GET", url, timeout=15, max_attempts=2
            )
            if resp.status_code != 200:
                return None
            results = resp.json().get("resultList", {}).get("result", [])
            if results:
                return results[0].get("pmcid") or None
        except Exception:
            pass
        return None

    def _classify_section(self, title_text: str) -> str:
        """Map a section title to a canonical name, or return 'other'."""
        low = title_text.lower().strip()
        for canonical, keywords in self._SECTION_KEYWORDS.items():
            for kw in keywords:
                if low == kw or low.startswith(kw):
                    return canonical
        return "other"

    # ------------------------------------------------------------------
    # XML parsing
    # ------------------------------------------------------------------

    def _parse_article_xml(self, xml_text: str, root=None) -> dict:
        """Parse JATS/NLM article XML into structured sections.

        Elements are found by name without their namespace. For an article
        served by Europe PMC or efetch that is the same lookup it always was;
        for one served by the PMC OAI-PMH host, whose ``<article>`` carries a
        JATS namespace on every tag, the bare-name lookups used here matched
        nothing and returned an empty article -- title None, no sections, no
        tables -- as a successful parse (measured 2026-12-02 against the
        recorded article, which has three tables and 41 references).
        """
        if root is None:
            root = ET.fromstring(xml_text)

        def child(el, name):
            return next(_direct_by_local(el, name), None)

        # --- title ---
        title_el = _first_by_local(root, "article-title")
        title = self._itertext(title_el) if title_el is not None else None

        # --- abstract ---
        abstract_el = _first_by_local(root, "abstract")
        abstract = self._itertext(abstract_el) if abstract_el is not None else None

        # --- body sections ---
        sections: dict[str, list[dict]] = {}
        body = _first_by_local(root, "body")
        if body is not None:
            for sec in _direct_by_local(body, "sec"):
                sec_type_attr = sec.attrib.get("sec-type", "")
                title_el = child(sec, "title")
                sec_title = self._itertext(title_el) if title_el is not None else ""

                # Classify
                canonical = self._classify_section(sec_title)
                if canonical == "other" and sec_type_attr:
                    # Fallback to sec-type attribute
                    canonical = self._classify_section(sec_type_attr)

                # Skip reference-list and footnote sections
                if sec_type_attr in ("ref-list", "fn-group"):
                    continue

                text = self._itertext(sec)
                entry = {"title": sec_title, "text": text}
                sections.setdefault(canonical, []).append(entry)

        # Flatten single-entry sections into strings for common ones
        structured_body: dict[str, str | list[dict]] = {}
        for key in (
            "introduction",
            "methods",
            "results",
            "discussion",
            "conclusions",
            "acknowledgments",
        ):
            parts = sections.pop(key, [])
            if len(parts) == 1:
                structured_body[key] = parts[0]["text"]
            elif len(parts) > 1:
                structured_body[key] = parts
        # Remaining sections go into 'other_sections'
        other = []
        for key, entries in sections.items():
            other.extend(entries)
        if other:
            structured_body["other_sections"] = other

        # --- figures ---
        figures = []
        for fig in _by_local(root, "fig"):
            fig_id = fig.attrib.get("id", "")
            label_el = child(fig, "label")
            label = self._itertext(label_el) if label_el is not None else None
            cap_el = _first_by_local(fig, "caption")
            caption = self._itertext(cap_el) if cap_el is not None else None
            if label or caption:
                figures.append({"id": fig_id, "label": label, "caption": caption})

        # --- tables ---
        tables = []
        for tbl in _by_local(root, "table-wrap"):
            tbl_id = tbl.attrib.get("id", "")
            label_el = child(tbl, "label")
            label = self._itertext(label_el) if label_el is not None else None
            cap_el = _first_by_local(tbl, "caption")
            caption = self._itertext(cap_el) if cap_el is not None else None
            if label or caption:
                tables.append({"id": tbl_id, "label": label, "caption": caption})

        # --- references ---
        references = []
        for ref in _by_local(root, "ref"):
            ref_id = ref.attrib.get("id", "")
            text = self._itertext(ref)
            if text:
                references.append({"id": ref_id, "text": text})

        return {
            "title": title,
            "abstract": abstract,
            "sections": structured_body,
            "figures": figures,
            "tables": tables,
            "references": references,
            "figure_count": len(figures),
            "table_count": len(tables),
            "reference_count": len(references),
        }

    # ------------------------------------------------------------------
    # run
    # ------------------------------------------------------------------

    def run(self, arguments):
        pmcid = arguments.get("pmcid")
        pmid = arguments.get("pmid")

        # Resolve PMID -> PMCID when only PMID is given
        if not pmcid and pmid:
            pmcid = self._resolve_pmid_to_pmcid(str(pmid))
            if not pmcid:
                return {
                    "status": "error",
                    "error": (
                        f"Could not resolve PMID {pmid} to a PMC ID. "
                        "The article may not be in PubMed Central or may not have open-access full text."
                    ),
                }

        if not pmcid:
            return {
                "status": "error",
                "error": "Provide `pmcid` (e.g. 'PMC7096075') or `pmid` (e.g. '32226684').",
            }

        # Normalise PMC ID
        pmcid_norm, _ = _normalize_pmcid(pmcid)
        if not pmcid_norm:
            return {
                "status": "error",
                "error": f"Invalid pmcid format: {pmcid!r}",
            }

        # The table and supplement options are checked before anything is
        # fetched, so a request that cannot be honoured makes no request.
        options, options_error = _table_options(arguments)
        if options_error:
            return {"status": "error", "error": options_error}

        try:
            max_chars = int(arguments.get("max_section_chars", 50000))
        except (TypeError, ValueError):
            max_chars = 50000
        max_chars = max(1000, min(max_chars, 500000))

        # Fetch full text using the shared fallback chain
        fetch = _fetch_fulltext_with_trace(
            self.session,
            europe_fulltext_xml_url=(
                f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid_norm}/fullTextXML"
            ),
            pmcid=pmcid_norm,
            timeout=30,
        )
        content = fetch.get("content")
        if not isinstance(content, str) or not content.strip():
            return {
                "status": "error",
                "error": (
                    f"Full text not available for {pmcid_norm}. "
                    "The article may not be open access."
                ),
                "retrieval_trace": fetch.get("trace") or [],
            }

        # Only XML sources can be structurally parsed
        if fetch.get("format") != "xml":
            return {
                "status": "error",
                "error": (
                    f"Full text for {pmcid_norm} was retrieved as HTML, "
                    "which cannot be structurally parsed into sections. "
                    "Use EuropePMC_get_fulltext for plain-text extraction instead."
                ),
                "retrieval_trace": fetch.get("trace") or [],
            }

        try:
            root = ET.fromstring(content)
        except ET.ParseError as exc:
            return {
                "status": "error",
                "error": f"XML parse error: {exc}",
                "retrieval_trace": fetch.get("trace") or [],
            }

        # An error page or a challenge served with HTTP 200 can be well formed,
        # and parsing it found no title, section, table or reference, which was
        # returned as a successful empty article (with `title: null`, which the
        # tool's own schema rejects).
        if _first_by_local(root, "article") is None:
            head = " ".join(content[:300].split())
            return {
                "status": "error",
                "error": (
                    f"The document retrieved for {pmcid_norm} is not a JATS "
                    "article: it has no <article> element, so nothing in it can "
                    f"be read. It begins: {head}"
                ),
                "retrieval_trace": fetch.get("trace") or [],
            }

        if options["table_id"] or options["include_supplements"]:
            return self._run_detail(arguments, options, root, fetch, pmcid_norm)

        parsed = self._parse_article_xml(content, root=root)

        # Truncate long section text
        _truncate_sections(parsed.get("sections", {}), max_chars)

        return {
            "status": "success",
            "data": parsed,
            "metadata": {
                "pmcid": pmcid_norm,
                "source": fetch.get("source"),
                "format": fetch.get("format"),
            },
        }

    def _run_detail(self, arguments, options, root, fetch, pmcid_norm):
        """Read table rows and supplementary locators from the fetched article."""
        trace = fetch.get("trace") or []
        content = fetch.get("content") or ""
        metadata = {
            "pmcid": pmcid_norm,
            "source": fetch.get("source"),
            "format": fetch.get("format"),
            "xml_url": fetch.get("url"),
            "xml_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        }
        manifest, file_index, has_archive = _supplementary_manifest(root, pmcid_norm)
        warning = None

        title = _text_of(_first_by_local(root, "article-title"))
        if options["table_id"]:
            table, table_error, available = _resolve_table(
                root,
                options["table_id"],
                pmcid_norm,
                has_archive,
                file_index,
                options,
            )
            if table_error:
                return {
                    "status": "error",
                    "error": table_error,
                    "available_tables": available,
                    "metadata": metadata,
                    "retrieval_trace": trace,
                }
            data = {"title": title, "table": table}
            if table["kind"] != "table":
                warning = _rows_elsewhere_warning(table, pmcid_norm)
        else:
            data = self._parse_article_xml(content, root=root)
            try:
                max_chars = int(arguments.get("max_section_chars", 50000))
            except (TypeError, ValueError):
                max_chars = 50000
            _truncate_sections(
                data.get("sections", {}), max(1000, min(max_chars, 500000))
            )

        if options["include_supplements"]:
            data["supplementary_materials"] = manifest
            metadata["supplements"] = {"status": "ok", "count": len(manifest)}

        result = {"status": "success", "data": data, "metadata": metadata}
        if warning:
            result["warning"] = warning

        return result


# ----------------------------------------------------------------------
# ACMG_search_variant_literature: where a variant's notation appears
# ----------------------------------------------------------------------
#
# The queries come from acmg_variant_literature, which is pure. What follows
# does the I/O: runs the plan, reads full texts, and reports every query,
# failure and full text it could not read, so a miss is never read as absence.

_LIT_WORKERS = 4
_LIT_TIMEOUT = 15
_LIT_XML_MAX_CHARS = 30_000_000
_LIT_UNIT_CHARS = 600
_LIT_MAX_PMIDS = 20
_ENTITY_DECLARATION = re.compile(r"<!ENTITY", re.IGNORECASE)
_TIER_ORDER = {"supplied_pmid": 0, "specific": 1, "broader_gene": 2}
_LOCATOR_KEYS = (
    "section",
    "title",
    "table_id",
    "table_label",
    "row",
    "fig_id",
    "fig_label",
    "supplementary_id",
    "supplementary_label",
    "href",
    "media_type",
    "archive_url",
)
_TABLE_ELSEWHERE = {
    "graphic": "published_as_graphic",
    "media": "linked_file",
    "link": "link_only",
    "none": "no_table_in_xml",
}
_LIT_SCAN_NOTE = (
    "Read the abstract, body paragraphs and section titles, table captions, "
    "rows and footnotes, figure captions and supplementary-material captions. "
    "The reference list is not read: a notation inside a citation is not this "
    "article's own statement. Nothing was downloaded beyond the article XML."
)
_LIT_SCOPE_NOTE = (
    "Searched Europe PMC (PubMed/MEDLINE, PMC and preprints). A specific query "
    "needs a gene term and a variant form in the same record (title, abstract, "
    "keywords or indexed full text); a broader-gene candidate matched the gene "
    "with general variant terms and is not a variant match. Open-access or PMC "
    "full texts were read for the forms, with table rows, captions and "
    "supplementary references located; fulltext_gaps lists what was not read. "
    "This tool reports where a notation appears. It does not confirm that a "
    "report is of this variant in this gene, count patients, or assign "
    "ACMG/AMP evidence."
)


def _safe_jats_root(xml_text):
    """``(root, reason)``: a parsed JATS article, or why there is none.

    ``xml.etree`` never loads a DTD or an external entity, and a document that
    declares any entity is refused before it is parsed, so an entity-expansion
    body costs nothing. The DOCTYPE itself is kept: a recorded Europe PMC full
    text (tests/fixtures/europe_pmc/PMC10220040_fullTextXML.xml) opens with
    one, and refusing it would report a real article as unreadable.
    """
    if not isinstance(xml_text, str) or not xml_text.strip():
        return None, "empty_document"
    if len(xml_text) > _LIT_XML_MAX_CHARS:
        return None, "oversized"
    if _ENTITY_DECLARATION.search(xml_text):
        return None, "entity_declarations_rejected"
    try:
        root = ET.fromstring(xml_text)
    except (ET.ParseError, ValueError):
        return None, "xml_parse_error"
    if _first_by_local(root, "article") is None:
        return None, "not_jats"
    return root, None


def _media_type(carrier):
    if carrier is None:
        return None
    main, sub = carrier.get("mimetype"), carrier.get("mime-subtype")
    return f"{main}/{sub}" if main and sub else None


def _jats_text_units(root, pmcid_norm):
    """``(units, unread)``: the article's text with locators, and what has none.

    A unit is ``{"locator", "text", "supplementary_refs"}``, in document
    order. Elements are found without their namespace (see ``_by_local``).
    ``unread`` lists each table that is not rows in the XML and each
    supplementary file, with where Europe PMC says it is; none is downloaded.
    """
    parents = {id(child): parent for parent in root.iter() for child in parent}
    manifest, _, has_archive = _supplementary_manifest(root, pmcid_norm)
    by_id = {entry["id"]: entry for entry in manifest if entry["id"]}
    units, unread = [], []

    def name_of(el):
        return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else None

    def has_ancestor(el, *names):
        return any(name_of(a) in names for a in _ancestors(parents, el))

    def section_of(el):
        """The chain of section titles above *el*, outermost first."""
        titles = []
        for anc in _ancestors(parents, el):
            if name_of(anc) != "sec":
                continue
            title = next(_direct_by_local(anc, "title"), None)
            # A section title is not part of its own path.
            if title is not el and _text_of(title):
                titles.append(_text_of(title))
        return " > ".join(reversed(titles)) or None

    def supplementary_refs(el):
        """What the body's own ``<xref>`` elements bind to a file, with its locator."""
        refs = []
        for xref in _by_local(el, "xref"):
            if (xref.get("ref-type") or "") != "supplementary-material":
                continue
            for rid in (xref.get("rid") or "").split():
                entry = by_id.get(rid)
                refs.append(
                    {
                        "label": _text_of(xref),
                        "supplementary_label": entry["label"] if entry else None,
                        "href": entry["href"] if entry else None,
                        "media_type": entry["media_type"] if entry else None,
                        "archive_url": entry["archive_url"] if entry else None,
                    }
                )
        return refs

    def add(kind, text, el, **locator):
        if text:
            units.append(
                {
                    "locator": {
                        "kind": kind,
                        **dict.fromkeys(_LOCATOR_KEYS),
                        **{k: v for k, v in locator.items() if v is not None},
                    },
                    "text": text,
                    "supplementary_refs": supplementary_refs(el),
                }
            )

    def add_float(wrap):
        wid = wrap.get("id") or None
        label = _text_of(_first_by_local(wrap, "label"))
        caption = _text_of(_first_by_local(wrap, "caption"))
        section = section_of(wrap)
        if name_of(wrap) == "fig":
            add(
                "figure_caption",
                caption,
                wrap,
                section=section,
                fig_id=wid,
                fig_label=label,
            )
            return
        add(
            "table_caption",
            caption,
            wrap,
            section=section,
            table_id=wid,
            table_label=label,
        )
        kind = _table_kind(wrap)
        if kind != "table":
            href, source, carrier = _file_reference(wrap)
            located = _locator(href, source, pmcid_norm, has_archive)
            unread.append(
                {
                    "kind": "table",
                    "id": wid,
                    "label": label,
                    "href": href,
                    "media_type": _media_type(carrier),
                    "archive_url": located["archive_url"],
                    "reason": _TABLE_ELSEWHERE.get(kind, "no_table_in_xml"),
                }
            )
            return
        _, body_rows = _table_rows(_first_by_local(wrap, "table"))
        grid, _ = _grid(body_rows)
        for number, (tr, cells) in enumerate(zip(body_rows, grid), 1):
            # A slot covered by a rowspan is None; an empty cell is "".
            add(
                "table_row",
                " | ".join(c for c in cells if isinstance(c, str)),
                tr,
                section=section,
                table_id=wid,
                table_label=label,
                row=number,
            )
        foot = _first_by_local(wrap, "table-wrap-foot")
        add(
            "table_footnote",
            _text_of(foot),
            foot if foot is not None else wrap,
            section=section,
            table_id=wid,
            table_label=label,
        )

    for abstract in _by_local(root, "abstract"):
        add(
            "abstract",
            _text_of(abstract),
            abstract,
            section=abstract.get("abstract-type") or None,
        )
    body = _first_by_local(root, "body")
    if body is not None:
        for el in body.iter():
            name = name_of(el)
            if name in ("table-wrap", "fig"):
                add_float(el)
            elif name == "p":
                # A paragraph of a caption, a table, a file's own description or
                # a citation is read with that part, not as running text.
                if has_ancestor(
                    el, "table-wrap", "fig", "supplementary-material", "ref-list"
                ):
                    continue
                add("body", _text_of(el), el, section=section_of(el), title=False)
            elif name == "title":
                parent = parents.get(id(el))
                if parent is not None and name_of(parent) == "sec":
                    add("body", _text_of(el), el, section=section_of(el), title=True)
    for el, entry in zip(_by_local(root, "supplementary-material"), manifest):
        text = ": ".join(part for part in (entry["label"], entry["caption"]) if part)
        add(
            "supplementary_material",
            text,
            el,
            supplementary_id=entry["id"],
            supplementary_label=entry["label"],
            href=entry["href"],
            media_type=entry["media_type"],
            archive_url=entry["archive_url"],
        )
        unread.append(
            {
                "kind": "supplementary_file",
                "id": entry["id"],
                "label": entry["label"],
                "href": entry["href"],
                "media_type": entry["media_type"],
                "archive_url": entry["archive_url"],
                "reason": "not_downloaded" if entry["href"] else "no_file_reference",
            }
        )
    return units, unread


def _scan_units_for_forms(units, specs, *, window_chars, max_snippets):
    """``(evidence, found, forms)``: the units in which a form occurs.

    Matching ignores case (``q197x`` is the same mention) and keeps the
    article's spelling in ``matched_texts``. A form never matches inside a
    longer notation: ``589C>T`` is not read in ``c.1589C>T``.
    """
    regexes = [
        (spec["form"], re.compile(spec["pattern"], re.IGNORECASE)) for spec in specs
    ]
    evidence, forms = [], []
    for unit in units:
        text = unit["text"]
        hits = [(m.start(), m.end()) for _, rx in regexes for m in rx.finditer(text)]
        if not hits:
            continue
        matched_forms, matched_texts = [], []
        for form, rx in regexes:
            m = rx.search(text)
            if m:
                matched_forms.append(form)
                matched_texts.append(m.group(0))
        first = min(start for start, _ in hits)
        start = max(0, first - window_chars)
        end = min(len(text), max(stop for s, stop in hits if s == first) + window_chars)
        evidence.append(
            {
                "locator": unit["locator"],
                "matched_forms": matched_forms,
                "matched_texts": matched_texts,
                "occurrences": len(hits),
                "text": text
                if len(text) <= _LIT_UNIT_CHARS
                else text[:_LIT_UNIT_CHARS] + "… [truncated]",
                "snippet": ("…" if start else "")
                + text[start:end]
                + ("…" if end < len(text) else ""),
                "supplementary_refs": unit["supplementary_refs"],
            }
        )
        forms.extend(matched_forms)
    found = len(evidence)
    return evidence[:max_snippets], found, sorted(set(forms))


def _lit_stable_id(record):
    """The record's identity in Europe PMC's own terms, never its position in a page."""
    if record.get("source_db") and record.get("article_id"):
        return f"{record['source_db']}:{record['article_id']}"
    for key, prefix in (("pmid", "PMID:"), ("pmcid", ""), ("doi", "DOI:")):
        if record.get(key):
            return prefix + str(record[key])
    return None


def _lit_fulltext():
    return {
        "status": None,
        "reason": None,
        "outcome": None,
        "source": None,
        "xml_url": None,
        "xml_sha256": None,
        "retrieval_trace": [],
        "matched_forms": [],
        "evidence_returned": 0,
        "evidence_found": 0,
        "unparsed_parts": [],
        "note": None,
    }


@register_tool("ACMGSearchVariantLiteratureTool")
class ACMGSearchVariantLiteratureTool(EuropePMCTool):
    """Find where a variant's notation appears in Europe PMC, gene in the same record.

    Three sources are combined: the caller's PMIDs, specific queries (a gene
    term AND one derived form of the notation) and one broader gene query.
    Open-access or PMC full texts are then read for the forms, with table
    rows, captions and supplementary references located. Every query sent,
    every failure and every full text not read is reported, so a miss is
    never read as absence, and nothing is inferred about a patient.
    """

    def run(self, arguments):
        started = time.monotonic()
        request, error = self._lit_prepare(
            arguments if isinstance(arguments, dict) else {}
        )
        if error:
            return {"status": "error", "error": error, "retryable": False}
        plan = request["plan"]
        queries, hits = self._lit_collect(plan, self._lit_run_queries(plan))
        metadata = {
            "source": "Europe PMC",
            "search_url": self.base_url,
            "query_count": len(queries),
        }
        if plan and not any(q["status"] == "ok" for q in queries):
            failures = [q for q in queries if q["status"] == "error"]
            metadata["elapsed_seconds"] = round(time.monotonic() - started, 3)
            return {
                "status": "error",
                "error": (
                    f"Europe PMC search failed for all {len(plan)} queries; no result "
                    "was obtained, which is not evidence of absence"
                ),
                "retryable": any(q.get("retryable") for q in failures),
                "queries": queries,
                "failures": failures,
                "metadata": metadata,
            }
        data = self._lit_assemble(request, queries, hits)
        metadata["elapsed_seconds"] = round(time.monotonic() - started, 3)
        return {"status": "success", "data": data, "metadata": metadata}

    # ------------------------------------------------------------------
    # the request, checked before anything is fetched
    # ------------------------------------------------------------------

    def _lit_prepare(self, arguments):
        notes = []
        gene = arguments.get("gene")
        if not isinstance(gene, str) or not gene.strip():
            return None, "`gene` is required: the HGNC symbol of the gene, e.g. XIAP."

        notations = {"protein": [], "coding": []}
        for key in ("coding_hgvs", "protein_hgvs"):
            value = arguments.get(key)
            if value is None:
                continue
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, list):
                return (
                    None,
                    f"`{key}` must be a notation or a list of notations, e.g. c.589C>T.",
                )
            value = [v.strip() for v in value if isinstance(v, str) and v.strip()]
            if len(value) > NOTATIONS_PER_CLASS:
                notes.append(_reduction_note(key, len(value), NOTATIONS_PER_CLASS))
                value = value[:NOTATIONS_PER_CLASS]
            notations[key.split("_")[0]] = value
        if not any(notations.values()):
            return None, (
                "`coding_hgvs` or `protein_hgvs` is required: a gene alone gives "
                "no variant to search for."
            )

        bounds = {}
        for name, default, minimum, maximum in (
            ("max_results", 25, 1, 100),
            ("max_fulltext_scans", 10, 0, 25),
            ("specific_page_size", 10, 1, 50),
            ("broader_page_size", 25, 0, 100),
            ("window_chars", 200, 20, 600),
            ("max_snippets_per_article", 8, 1, 40),
        ):
            used, supplied, bound_error = _bounded_int(
                arguments.get(name), name, default, minimum, maximum
            )
            if bound_error:
                return None, bound_error
            bounds[name] = used
            notes.extend(filter(None, [_reduction_note(name, supplied, used)]))

        aliases = arguments.get("gene_aliases")
        if aliases is not None and not isinstance(aliases, list):
            return None, '`gene_aliases` must be a list of symbols, e.g. ["BIRC4"].'
        if isinstance(aliases, list) and len(aliases) > MAX_ALIASES:
            notes.append(_reduction_note("gene_aliases", len(aliases), MAX_ALIASES))
            aliases = aliases[:MAX_ALIASES]
        terms, alias_note, gene_notes = gene_terms(gene, aliases)
        if not terms:
            return None, (
                f"`gene` has no letters or digits left to search for: {gene.strip()!r}."
            )

        pmid_value = arguments.get("candidate_pmids")
        if isinstance(pmid_value, list) and len(pmid_value) > _LIT_MAX_PMIDS:
            notes.append(
                _reduction_note("candidate_pmids", len(pmid_value), _LIT_MAX_PMIDS)
            )
            pmid_value = pmid_value[:_LIT_MAX_PMIDS]
        pmids, pmid_error = normalize_pmids(pmid_value)
        if pmid_error:
            return None, pmid_error

        forms = derive_variant_forms(notations)
        plan = build_query_plan(
            terms,
            forms["specs"],
            pmids,
            specific_page_size=bounds["specific_page_size"],
            broader_page_size=bounds["broader_page_size"],
        )
        request = {
            "gene": terms[0],
            "terms": terms,
            "alias_note": alias_note,
            "forms": forms,
            "specs": ordered_specs(forms["specs"]),
            "pmids": pmids,
            "bounds": bounds,
            "plan": plan,
            "input_notes": gene_notes + forms["notes"],
            "bounded_inputs_note": " ".join(notes) or None,
        }
        return request, None

    # ------------------------------------------------------------------
    # the plan, run
    # ------------------------------------------------------------------

    def _lit_run_queries(self, plan):
        """``{query_id: (articles, hit_count, exception message)}`` for the whole plan."""

        def one(entry):
            try:
                articles, hit_count = self._search(
                    entry["query"], entry["page_size"], lite=False
                )
                return articles, hit_count, None
            except Exception as exc:  # a refused query is that query's failure
                return [], None, f"{type(exc).__name__}: {exc}"

        if not plan:
            return {}
        with ThreadPoolExecutor(max_workers=min(_LIT_WORKERS, len(plan))) as pool:
            futures = {pool.submit(one, entry): entry for entry in plan}
            outcomes = {}
            for future, entry in futures.items():
                try:
                    outcomes[entry["query_id"]] = future.result()
                except Exception as exc:
                    outcomes[entry["query_id"]] = (
                        [],
                        None,
                        f"{type(exc).__name__}: {exc}",
                    )
            return outcomes

    def _lit_collect(self, plan, outcomes):
        """``(queries, hits)``: one record per planned query, and its articles."""
        queries, hits = [], {}
        for entry in plan:
            articles, hit_count, exc = outcomes[entry["query_id"]]
            record = {
                key: entry[key]
                for key in ("query_id", "tier", "form", "wildcard", "query")
            }
            record.update(
                status="ok",
                hit_count=None,
                returned=0,
                truncated=False,
                truncation_note=None,
                error=None,
                status_code=None,
                retryable=None,
            )
            if exc:
                record.update(status="error", error=exc)
            elif hit_count is None:
                # `_search` describes the failure in its first article.
                failure = (
                    articles[0] if articles and isinstance(articles[0], dict) else {}
                )
                record.update(
                    status="error",
                    error=failure.get("error") or "Europe PMC search failed",
                    status_code=failure.get("status_code"),
                    retryable=failure.get("retryable"),
                )
            else:
                record.update(
                    hit_count=hit_count,
                    returned=len(articles),
                    truncated=len(articles) < hit_count,
                )
                if record["truncated"]:
                    record["truncation_note"] = (
                        f"Returned the top {len(articles)} of {hit_count} records "
                        "matching this query in Europe PMC. This is a ranked slice, "
                        "not the full result set: an article absent here may still "
                        "match. Raise specific_page_size or broader_page_size, or "
                        "narrow the notation."
                    )
                hits[entry["query_id"]] = articles
            queries.append(record)
        return queries, hits

    # ------------------------------------------------------------------
    # articles: merge, read, report
    # ------------------------------------------------------------------

    def _lit_assemble(self, request, queries, hits):
        merged = {}
        for entry in request["plan"]:
            for record in hits.get(entry["query_id"], []):
                stable_id = _lit_stable_id(record)
                if stable_id is None:
                    continue
                tier = entry["tier"]
                article = merged.get(stable_id)
                if article is None:
                    article = self._lit_article(record, stable_id, tier)
                    article["_order"] = len(merged)
                    merged[stable_id] = article
                else:
                    if tier not in article["tiers"]:
                        article["tiers"].append(tier)
                    if _TIER_ORDER[tier] < _TIER_ORDER[article["primary_tier"]]:
                        article["primary_tier"] = tier
                article["matched_by"].append(
                    {"tier": tier, "query_id": entry["query_id"], "form": entry["form"]}
                )
                article["supplied_pmid"] = (
                    article["supplied_pmid"] or tier == "supplied_pmid"
                )
        ordered = sorted(
            merged.values(),
            key=lambda a: (_TIER_ORDER[a["primary_tier"]], a.pop("_order")),
        )
        bounds = request["bounds"]
        returned = ordered[: bounds["max_results"]]
        gaps = self._lit_scan(returned, request)

        failures = [q for q in queries if q["status"] == "error"]
        specific = [q for q in queries if q["tier"] == "specific"]
        failed_specific = [q for q in specific if q["status"] == "error"]
        specific_hits = sum(
            q["hit_count"] or 0 for q in specific if q["status"] == "ok"
        )
        pmid_articles = [a for a in returned if a["supplied_pmid"]]
        found = sum(1 for a in ordered if "specific" in a["tiers"])
        if specific_hits:
            outcome = "hits"
            note = (
                f"Europe PMC returned records for {sum(1 for q in specific if q['status'] == 'ok' and q['hit_count'])} "
                f"of {len(specific)} specific queries; {found} distinct articles were found. "
                "A hit means the gene term and the form occur in the same indexed "
                "record, not that the article reports this variant in this gene: "
                "check each one, starting with those whose full text was read."
            )
        elif failed_specific:
            outcome = "unknown"
            note = (
                f"{len(failed_specific)} of {len(specific)} specific queries failed "
                f"(see failures); the {len(specific) - len(failed_specific)} that "
                "succeeded returned 0 records, so absence is not established."
            )
        else:
            outcome = "no_hits"
            note = (
                f"Europe PMC returned 0 records for every specific query "
                f"({len(specific)} queries, gene terms AND variant forms). This is "
                "absence within Europe PMC's index for these search forms only: a "
                "report using other notation, or outside Europe PMC, would not be "
                "seen. It is not evidence that the variant is unreported."
            )
        if pmid_articles:
            note += (
                f" The {len(pmid_articles)} article(s) below with primary_tier "
                "supplied_pmid come from the supplied PMIDs, which are included "
                "whether or not a specific query matched them."
            )

        pmid_queries = [q for q in queries if q["tier"] == "supplied_pmid"]
        notes = []
        cut = len(ordered) - len(returned)
        search_truncated = any(q["truncated"] for q in queries)
        if search_truncated:
            short = [q for q in queries if q["truncated"]]
            notes.append(
                f"{len(short)} of {len(queries)} queries returned fewer records than "
                "Europe PMC matched (each has a truncation_note); the records left "
                "out are not in this result."
            )
        if cut:
            notes.append(
                f"{len(ordered)} candidates found; {len(returned)} returned (supplied "
                f"PMIDs first, then specific hits, then broader candidates); {cut} were "
                f"cut by max_results {bounds['max_results']}."
            )
        scan_truncated = any(a["fulltext"]["reason"] == "scan_budget" for a in returned)
        if scan_truncated:
            eligible = sum(1 for a in ordered if a["open_access"] or a.get("pmcid"))
            scanned = sum(1 for a in returned if a["fulltext"]["status"] == "scanned")
            notes.append(
                f"The full text was read for {scanned} of {eligible} candidates that "
                f"have one (max_fulltext_scans {bounds['max_fulltext_scans']}); the rest "
                "are in fulltext_gaps."
            )
        gaps = [
            {
                "stable_id": a["stable_id"],
                "pmid": a["pmid"],
                "pmcid": a["pmcid"],
                "title": a["title"],
                "status": a["fulltext"]["status"],
                "reason": a["fulltext"]["reason"],
                "note": a["fulltext"]["note"],
            }
            for a in returned
            if a["fulltext"]["status"] != "scanned"
        ]
        return {
            "gene": request["gene"],
            "gene_terms": request["terms"],
            "alias_note": request["alias_note"],
            "variant_forms": {
                "protein": request["forms"]["protein"],
                "coding": request["forms"]["coding"],
            },
            "input_notes": request["input_notes"],
            "search_status": "partial" if failures else "completed",
            "specific_search_outcome": outcome,
            "specific_search_note": note,
            "unresolved_pmids": [
                entry["id"]
                for entry, q in zip(request["pmids"], pmid_queries)
                if q["status"] == "ok" and q["hit_count"] == 0
            ],
            "counts": {
                "queries_planned": len(queries),
                "queries_succeeded": len(queries) - len(failures),
                "queries_failed": len(failures),
                "supplied_pmids": len(request["pmids"]),
                "supplied_pmids_found": sum(
                    1 for q in pmid_queries if q["status"] == "ok" and q["hit_count"]
                ),
                "specific_articles": sum(
                    1 for a in returned if a["primary_tier"] == "specific"
                ),
                "broader_articles": sum(
                    1 for a in returned if a["primary_tier"] == "broader_gene"
                ),
                "articles_returned": len(returned),
                "fulltext_scanned": sum(
                    1 for a in returned if a["fulltext"]["status"] == "scanned"
                ),
                "fulltext_variant_found": sum(
                    1 for a in returned if a["fulltext"]["outcome"] == "variant_found"
                ),
                "fulltext_gaps": len(gaps),
            },
            "articles": returned,
            "queries": queries,
            "failures": failures,
            "fulltext_gaps": gaps,
            "truncation": {
                "search_truncated": search_truncated,
                "fulltext_scan_truncated": scan_truncated,
                "notes": notes,
            },
            "bounded_inputs_note": request["bounded_inputs_note"],
            "scope_note": _LIT_SCOPE_NOTE,
        }

    def _lit_article(self, record, stable_id, tier):
        article = {
            key: record.get(key)
            for key in (
                "pmid",
                "pmcid",
                "doi",
                "title",
                "abstract",
                "authors",
                "journal",
                "year",
                "first_publication_date",
                "doi_url",
                "url",
                "source_db",
                "article_id",
                "fulltext_xml_url",
                "citations",
                "open_access",
                "keywords",
                "source",
            )
        }
        article.update(
            stable_id=stable_id,
            primary_tier=tier,
            tiers=[tier],
            supplied_pmid=False,
            matched_by=[],
            fulltext=_lit_fulltext(),
            evidence=[],
            _order=0,
        )
        return article

    def _lit_scan(self, returned, request):
        eligible = [a for a in returned if a["open_access"] or a.get("pmcid")]
        eligible_ids = {id(a) for a in eligible}
        budget = request["bounds"]["max_fulltext_scans"]
        # Open access first; within each, the order the articles are returned in.
        eligible.sort(key=lambda a: not a["open_access"])
        for article in eligible[budget:]:
            article["fulltext"].update(
                status="budget_exhausted",
                reason="scan_budget",
                note=(
                    f"Not read: max_fulltext_scans ({budget}) was reached before this "
                    "candidate, so a mention in its full text would not be seen."
                ),
            )
        for article in returned:
            if id(article) not in eligible_ids:
                article["fulltext"].update(
                    status="no_pmcid",
                    note=(
                        "The record is neither open access nor in PMC, so Europe PMC "
                        "has no full text to read for it; only its indexed title, "
                        "abstract and keywords were searched."
                    ),
                )
        to_scan = eligible[:budget]
        if to_scan:
            with ThreadPoolExecutor(
                max_workers=min(_LIT_WORKERS, len(to_scan))
            ) as pool:
                list(pool.map(lambda a: self._lit_scan_one(a, request), to_scan))

    def _lit_scan_one(self, article, request):
        info = article["fulltext"]
        try:
            self._lit_read_fulltext(article, info, request)
        except Exception as exc:  # one unreadable article is one gap, not a failed call
            info.update(
                status="fetch_failed",
                reason="exception",
                note=(
                    f"Reading the full text raised {type(exc).__name__}: {exc}. It has "
                    "not been read, so a mention there would not be seen."
                ),
            )

    def _lit_read_fulltext(self, article, info, request):
        pmcid = article.get("pmcid") or None
        pmcid_norm, _ = _normalize_pmcid(pmcid)
        url = article.get("fulltext_xml_url")
        if not url and pmcid_norm:
            url = f"{_EPMC_REST}/{pmcid_norm}/fullTextXML"
        if (
            not url
            and article["open_access"]
            and article["source_db"]
            and article["article_id"]
        ):
            url = f"{_EPMC_REST}/{article['source_db']}/{article['article_id']}/fullTextXML"
        fetch = _fetch_fulltext_with_trace(
            self.session,
            europe_fulltext_xml_url=url,
            pmcid=pmcid_norm or pmcid,
            timeout=_LIT_TIMEOUT,
        )
        info["retrieval_trace"] = fetch.get("trace") or []
        info["xml_url"] = fetch.get("url")
        name = pmcid or article["stable_id"]
        content = fetch.get("content")
        if not isinstance(content, str) or not content.strip():
            code = fetch.get("status_code")
            info.update(
                status="fetch_failed",
                reason=f"http_{code}" if isinstance(code, int) else "no_content",
                note=(
                    f"The full text of {name} could not be fetched (last HTTP status "
                    f"{code}); it has not been read, so a mention there would not be seen."
                ),
            )
            return
        if fetch.get("format") != "xml":
            info.update(
                status="html_only",
                reason="retrieved_as_html",
                note=(
                    f"The full text of {name} came back as an HTML page, which has no "
                    "reliable table, caption or section structure, so it was not scanned. "
                    "EuropePMC_get_fulltext can return its plain text."
                ),
            )
            return
        root, reason = _safe_jats_root(content)
        if root is None:
            note = {
                "entity_declarations_rejected": (
                    f"The full text of {name} declares XML entities, so it was not parsed; "
                    "it has not been read."
                ),
                "oversized": f"The full text of {name} is larger than {_LIT_XML_MAX_CHARS} characters and was not parsed.",
                "xml_parse_error": f"The full text of {name} is not well-formed XML and was not parsed; it has not been read.",
                "empty_document": f"The full text of {name} is empty.",
            }.get(reason)
            if reason == "not_jats":
                head = " ".join(content[:300].split())
                note = (
                    f"The document retrieved for {name} is not a JATS article (it has no "
                    f"<article> element), so nothing in it was read. It begins: {head}"
                )
            info.update(status="unparsed", reason=reason, note=note)
            return
        bounds = request["bounds"]
        units, unread = _jats_text_units(
            root, pmcid_norm or f"{article['source_db']}/{article['article_id']}"
        )
        evidence, found, forms = _scan_units_for_forms(
            units,
            request["specs"],
            window_chars=bounds["window_chars"],
            max_snippets=bounds["max_snippets_per_article"],
        )
        article["evidence"] = evidence
        info.update(
            status="scanned",
            outcome="variant_found" if found else "variant_not_found",
            source=fetch.get("source"),
            xml_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            matched_forms=forms,
            evidence_returned=len(evidence),
            evidence_found=found,
            unparsed_parts=unread,
            note=_LIT_SCAN_NOTE,
        )
