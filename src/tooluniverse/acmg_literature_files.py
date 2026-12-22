"""Locate variant strings in a local paper or supplement. No network or scoring."""

import csv
import hashlib
import io
import json
from pathlib import Path
import re
import unicodedata
from zipfile import ZipFile


def _rows(blob, suffix, gaps):
    if suffix == ".pdf":
        import pdfplumber

        with pdfplumber.open(io.BytesIO(blob)) as pdf:
            for page in pdf.pages:
                where = f"page {page.page_number}"
                text = page.extract_text() or ""
                if not text.strip() or page.images:
                    gaps.append(
                        f"{where}: inspect images and non-text content manually"
                    )
                for n, line in enumerate(text.splitlines(), 1):
                    yield f"{where}, line {n}", line
                page.close()
    elif suffix == ".xlsx":
        from openpyxl import load_workbook

        with ZipFile(io.BytesIO(blob)) as z:
            if sum(i.file_size for i in z.infolist()) > 128 * 1024**2:
                raise ValueError("Expanded workbook exceeds 128 MiB")
            if any(p.startswith("xl/media/") for p in z.namelist()):
                gaps.append("Check embedded images manually")
        book = load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
        try:
            for sheet in book.worksheets:
                sheet.reset_dimensions()
                for n, row in enumerate(sheet.values, 1):
                    yield (
                        f"{sheet.title}!{n}",
                        "\t".join("" if cell is None else str(cell) for cell in row),
                    )
        finally:
            book.close()
    elif suffix in (".csv", ".tsv", ".txt"):
        text = io.StringIO(blob.decode("utf-8-sig"))
        if suffix == ".txt":
            for n, line in enumerate(text, 1):
                yield f"line {n}", line.strip()
        else:
            reader = csv.reader(text, delimiter="," if suffix == ".csv" else "\t")
            for n, row in enumerate(reader, 1):
                yield f"record {n}", "\t".join(row)
    else:
        raise ValueError("Expected PDF, XLSX, CSV, TSV or UTF-8 TXT")


def scan(path, terms):
    """Bound all output and disclose incomplete extraction, including zero matches."""
    if not path.is_file() or path.stat().st_size > 32 * 1024**2:
        raise ValueError("Expected a regular file up to 32 MiB")
    blob = path.read_bytes()
    aliases = [unicodedata.normalize("NFKC", t).strip() for t in terms]
    if not 1 <= len(aliases) <= 64 or any(not 1 <= len(t) <= 128 for t in aliases):
        raise ValueError("Supply 1 to 64 nonempty literal terms up to 128 characters")
    patterns = [re.escape(t).replace(">", r"\s*>\s*") for t in aliases]
    find = re.compile(r"(?<![a-z0-9])(?:" + "|".join(patterns) + r")(?![a-z0-9])", re.I)
    matches, gaps = [], []
    seen_text = False
    for n, (locator, row) in enumerate(_rows(blob, path.suffix.lower(), gaps), 1):
        if n > 200_000:
            gaps.append("Row limit reached")
            break
        row = unicodedata.normalize("NFKC", row)
        seen_text |= bool(row.strip())
        hit = find.search(row)
        if not hit:
            continue
        if len(matches) >= 100:
            gaps.append("Match limit reached")
            break
        lo, hi = max(0, hit.start() - 220), hit.end() + 220
        matches.append(
            dict(locator=locator, text=row[lo:hi], clipped=lo > 0 or hi < len(row))
        )
    if not seen_text:
        gaps.append("No readable text")
    return dict(
        status="partial" if gaps else "parsed",
        sha256=hashlib.sha256(blob).hexdigest(),
        matches=matches,
        gaps=gaps[:25],
        gap_count=len(gaps),
        scope="Text leads only. Inspect source rows and images. A miss cannot exclude a report.",
    )


def cmd_scan_literature(args):
    try:
        result = scan(Path(args.file), args.terms)
    except Exception as exc:
        print(json.dumps(dict(status="unreadable", error=str(exc))))
        raise SystemExit(1) from exc
    print(json.dumps(result, ensure_ascii=False))
