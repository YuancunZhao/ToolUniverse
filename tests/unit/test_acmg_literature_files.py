"""Local supplements are evidence leads, never independent patients."""

import json
from pathlib import Path

import pytest

from tooluniverse.cli import build_parser

pytestmark = pytest.mark.unit


def scan(path: Path, *terms):
    args = build_parser().parse_args(["scan-literature", str(path), *terms])
    args.func(args)


def test_reference_row_and_repeat_are_located_not_counted(tmp_path, capsys):
    from openpyxl import Workbook

    path = tmp_path / "supplement.xlsx"
    book = Workbook()
    book.active.title = "Table E1"
    book.active["A161"] = "p.Q197X"
    book.active["B161"] = "HLH"
    book.create_sheet("case list").append(["BIRC4", "c.589C > T"])
    book.save(path)
    scan(path, "Q197X", "c.589C>T")
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "parsed"
    assert [h["locator"] for h in report["matches"]] == ["Table E1!161", "case list!1"]
    assert "HLH" in report["matches"][0]["text"]
    assert len(report["sha256"]) == 64
    assert "patient_count" not in report


def test_star_is_literal_and_no_partial_codon(tmp_path, capsys):
    path = tmp_path / "caption.txt"
    path.write_text("Q1971* Q197H\nFig 2 p.Q197*\nQ197*2", encoding="utf-8")
    scan(path, "Q197*")
    assert [h["locator"] for h in json.loads(capsys.readouterr().out)["matches"]] == [
        "line 2"
    ]


def test_invalid_file_is_a_gap(tmp_path, capsys):
    path = tmp_path / "image.pdf"
    path.write_bytes(b"bad")
    with pytest.raises(SystemExit) as exc:
        scan(path, "Q197X")
    assert exc.value.code != 0
    assert json.loads(capsys.readouterr().out)["status"] == "unreadable"


def test_truncation_is_disclosed(tmp_path, capsys):
    path = tmp_path / "long.txt"
    path.write_text("Q197X\n" * 201)
    scan(path, "Q197X")
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "partial" and len(result["matches"]) <= 200
