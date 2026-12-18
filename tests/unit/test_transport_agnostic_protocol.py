"""Offline protocol tests for transport-agnostic retrieval and an independent article fixture.

Verifies three contracts without network access or local host file-read assumptions:

1. Bounded transport delivery: when an MCP payload exceeds ``MAX_RESPONSE_CHARS`` and
   server-side file persistence is disabled (or inaccessible to a remote client),
   ``_truncate_response`` still returns valid bounded JSON with ``_truncated: true``
   and no ``_full_result_file`` pointer that a remote harness cannot read.
2. Independent literature fixture (non-KMT2D / non-P3EGS, synthetic oncology RCT JATS):
   bounded section truncation (``max_section_chars``), multi-page XML table pagination
   (``row_offset``/``row_limit``/``next_row_offset``), graphic-only table warning, and
   unreachable attachment failure (``ConnectionError``) preserving the manifest and
   reporting an actionable error rather than silent empty success.
3. Canonical and bundled skill docs (``skills/``, ``plugin/skills/``,
   ``plugins/tooluniverse/skills/``) document transport-agnostic bounded retrieval and
   Europe PMC's top-level error envelope without assuming a literal local ``Read`` tool
   or shared server filesystem.
"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

from tooluniverse import europe_pmc_tool
from tooluniverse.europe_pmc_tool import EuropePMCStructuredFullTextTool
from tooluniverse.file_download_tool import FileDownloadTool
from tooluniverse.smcp import MAX_RESPONSE_CHARS, _truncate_response

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]

# Independent non-KMT2D, non-P3EGS JATS fixture (BRCA1/PARP inhibitor phase-3
# trial). The article is invented. ``INDEPENDENT_PMCID`` is only the key the
# mocked HTTP layer answers for: it is a real, unrelated PMC article, and nothing
# below describes it. No request leaves the process.
INDEPENDENT_PMCID = "PMC9999001"
INDEPENDENT_JATS_XML = (
    """<?xml version="1.0" encoding="UTF-8"?>
<article xmlns:xlink="http://www.w3.org/1999/xlink">
  <front>
    <article-meta>
      <title-group>
        <article-title>Randomized Trial of Talazoparib in BRCA1-Mutated Breast Cancer</article-title>
      </title-group>
      <abstract>
        <p>Phase 3 randomized controlled trial evaluating progression-free survival.</p>
      </abstract>
    </article-meta>
  </front>
  <body>
    <sec>
      <title>Methods</title>
      <p>Patients with germline BRCA1 pathogenic variants were randomized 2:1 to talazoparib or chemotherapy. """
    + ("Protocol detail sentence. " * 60)
    + """</p>
    </sec>
    <sec>
      <title>Results</title>
      <p>Subgroup progression-free survival outcomes appear in Table 1, Kaplan-Meier summary in Table 2, and full subgroup counts in <xref rid="SUPP1" ref-type="supplementary-material">Supplementary Table S1</xref>.</p>
      <table-wrap id="T1">
        <label>Table 1</label>
        <caption><p>Subgroup progression-free survival hazard ratios</p></caption>
        <table>
          <thead>
            <tr><th>Subgroup</th><th>Events</th><th>HR</th><th>95% CI</th></tr>
          </thead>
          <tbody>
            <tr><td>Overall ITT</td><td>269</td><td>0.54</td><td>0.41-0.71</td></tr>
            <tr><td>BRCA1 carrier</td><td>132</td><td>0.59</td><td>0.39-0.90</td></tr>
            <tr><td>Triple-negative</td><td>110</td><td>0.60</td><td>0.41-0.87</td></tr>
            <tr><td>HR-positive</td><td>159</td><td>0.47</td><td>0.32-0.71</td></tr>
            <tr><td>Prior platinum</td><td>48</td><td>0.76</td><td>0.40-1.45</td></tr>
          </tbody>
        </table>
      </table-wrap>
      <table-wrap id="T2">
        <label>Table 2</label>
        <caption><p>Adverse events grade 3 or higher (image-only table)</p></caption>
        <graphic xlink:href="oncology-trial-t2.png"/>
      </table-wrap>
      <supplementary-material id="SUPP1" content-type="local-data">
        <label>Supplementary Table S1</label>
        <caption><p>Site-level enrollment and subgroup outcomes</p></caption>
        <media xlink:href="https://cdn.example.org/trials/oncology-s1.pdf" mimetype="application" mime-subtype="pdf"/>
      </supplementary-material>
    </sec>
  </body>
</article>
"""
)


class _FakeResponse:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text
        self.content = text.encode("utf-8")
        self.headers = {"Content-Type": "application/xml"}
        self.url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/{INDEPENDENT_PMCID}/fullTextXML"


def _run_independent(arguments: dict) -> dict:
    """Run ``EuropePMC_get_full_text`` against the independent JATS fixture."""
    tool = EuropePMCStructuredFullTextTool({"name": "EuropePMC_get_full_text"})
    with patch.object(
        europe_pmc_tool,
        "request_with_retry",
        return_value=_FakeResponse(200, INDEPENDENT_JATS_XML),
    ):
        return tool.run({"pmcid": INDEPENDENT_PMCID, **arguments})


def test_truncated_mcp_payload_without_local_file_is_still_bounded_valid_json():
    """Remote clients without server filesystem access get bounded JSON and no dead file path."""
    oversized = {
        "status": "success",
        "data": [{"id": i, "summary": "evidence " * 40} for i in range(600)],
    }
    serialized = json.dumps(oversized, ensure_ascii=False)
    assert len(serialized) > MAX_RESPONSE_CHARS

    bounded = _truncate_response(
        oversized, serialized, MAX_RESPONSE_CHARS, persist_full_result=False
    )
    parsed = json.loads(bounded)

    assert len(bounded) <= MAX_RESPONSE_CHARS
    assert parsed["_truncated"] is True
    assert "_full_result_file" not in parsed
    assert parsed["_data_showing"] >= 1
    assert parsed["_data_total"] == 600


def test_independent_article_supports_bounded_sections_and_table_pagination():
    """Bounded section reads and multi-page table iteration work without local files."""
    # ``max_section_chars`` declares a minimum of 1000; a smaller value is out of
    # contract, so the bound is asked for at the smallest value the schema allows.
    whole = _run_independent({})
    summary = _run_independent({"max_section_chars": 1000})
    assert summary["status"] == "success"
    methods = summary["data"]["sections"]["methods"]
    assert len(whole["data"]["sections"]["methods"]) > 1000, (
        "the fixture must be long enough to cut"
    )
    assert len(methods) <= 1030
    assert methods.rstrip().endswith("[truncated]")
    assert summary["data"]["table_count"] == 2

    page1 = _run_independent({"table_id": "T1", "row_offset": 0, "row_limit": 2})
    page2 = _run_independent({"table_id": "T1", "row_offset": 2, "row_limit": 2})
    page3 = _run_independent({"table_id": "T1", "row_offset": 4, "row_limit": 2})

    t1 = page1["data"]["table"]
    t2 = page2["data"]["table"]
    t3 = page3["data"]["table"]
    assert t1["row_count"] == 5 and t1["returned"] == 2 and t1["next_row_offset"] == 2
    assert t2["returned"] == 2 and t2["next_row_offset"] == 4
    assert t3["returned"] == 1 and t3["next_row_offset"] is None
    assert [r["row"] for r in t1["rows"] + t2["rows"] + t3["rows"]] == [1, 2, 3, 4, 5]
    assert t1["rows"][1]["cells"][0] == "BRCA1 carrier"
    assert t3["rows"][0]["cells"][0] == "Prior platinum"


def test_independent_article_image_table_and_unreachable_attachment_preserve_gaps(
    tmp_path,
):
    """Graphic-only tables warn explicitly and unreachable attachments preserve the manifest."""
    graphic = _run_independent({"table_id": "T2"})
    assert graphic["status"] == "success"
    assert graphic["data"]["table"]["kind"] == "graphic"
    assert graphic["data"]["table"]["rows"] is None
    assert "warning" in graphic and "image" in graphic["warning"].lower()

    manifest_resp = _run_independent({"include_supplements": True})
    assert manifest_resp["status"] == "success"
    items = manifest_resp["data"]["supplementary_materials"]
    assert len(items) == 1
    item = items[0]
    assert item["file_url"] == "https://cdn.example.org/trials/oncology-s1.pdf"
    assert item["cited_as"] == ["Supplementary Table S1"]

    downloader = FileDownloadTool({"name": "download_file"})
    with patch(
        "tooluniverse.file_download_tool.requests.get",
        side_effect=requests.ConnectionError("DNS lookup failed"),
    ):
        failure = downloader.run(
            {
                "url": item["file_url"],
                "output_path": str(tmp_path / "oncology-s1.pdf"),
                "timeout": 10,
            }
        )

    assert failure["status"] == "error"
    assert "DNS lookup failed" in failure["error"] or "Connection" in failure["error"]
    assert item["file_url"] == "https://cdn.example.org/trials/oncology-s1.pdf"


@pytest.mark.parametrize(
    "root",
    [
        REPO_ROOT / "skills",
        REPO_ROOT / "plugin" / "skills",
        REPO_ROOT / "plugins" / "tooluniverse" / "skills",
    ],
)
def test_skill_docs_stay_transport_agnostic_and_cover_europepmc_errors(root):
    """Canonical and both bundled copies forbid assuming a local Read tool or shared FS."""
    fulltext = (
        root / "tooluniverse-literature-deep-research" / "FULLTEXT_STRATEGY.md"
    ).read_text(encoding="utf-8")
    mcp_cfg = (root / "setup-tooluniverse" / "MCP_CONFIG.md").read_text(
        encoding="utf-8"
    )

    assert 'status: "error"' in fulltext
    assert "Do not assume" in fulltext and "Read" in fulltext
    assert "explicit evidence gap" in fulltext
    assert "Do not assume" in mcp_cfg or "do not assume" in mcp_cfg
    assert "explicit evidence gap" in mcp_cfg
