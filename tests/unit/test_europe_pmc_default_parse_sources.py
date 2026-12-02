"""EuropePMC_get_full_text must read the article from every source it has, and
must not hand back something else as an empty article.

The tool fetches one article from up to four places in turn: Europe PMC
fullTextXML, the PMC OAI-PMH host, PMC efetch, PMC HTML. The parser looked
elements up by bare name -- ``root.find(".//body")``, ``root.iter("table-wrap")``
-- which is right for the first and third. Measured on 2026-12-02, the second
has moved behind a 301 to ``pmc.ncbi.nlm.nih.gov/api/oai/v1/mh/`` and now
returns the article with a JATS namespace on every tag::

    <article xmlns="https://jats.nlm.nih.gov/ns/archiving/1.4/" ...>

All 2007 elements of that response were in a namespace, 1995 of them in the
JATS one, and the bare-name lookups find none of them. For an article served
from that source the tool returned ``title: None, sections: {}, tables: [],
figures: [], references: []`` with ``status: success``.

The second case is a page that is not an article at all. An error page or a
challenge served with HTTP 200 can be well-formed XML, so parsing succeeds and
the same empty article comes back -- with ``title: null``, which the tool's own
schema rejects.

Both are pinned against the recorded article, whose default output is digested
in ``PMC10220040_default_output_digest.json`` from the code before this change.
The OAI document is built from the recorded article and the ``<article>`` start
tag of the real OAI-PMH response for it. All tests run offline.
"""

import hashlib
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from tooluniverse import europe_pmc_tool
from tooluniverse.default_config import default_tool_files
from tooluniverse.europe_pmc_tool import EuropePMCStructuredFullTextTool
from tooluniverse.utils import read_json_list

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "europe_pmc"
P3EGS = (FIXTURES / "PMC10220040_fullTextXML.xml").read_text(encoding="utf-8")
DIGEST = json.loads(
    (FIXTURES / "PMC10220040_default_output_digest.json").read_text(encoding="utf-8")
)

P3EGS_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC10220040/fullTextXML"

# The <article> start tag of the OAI-PMH response for this article
# (https://pmc.ncbi.nlm.nih.gov/api/oai/v1/mh/?verb=GetRecord&metadataPrefix=pmc&
# identifier=oai:pubmedcentral.nih.gov:10220040, recorded 2026-12-02). Its
# default namespace is what puts every tag of the article into one.
_OAI_ARTICLE_OPEN = (
    '<article xmlns="https://jats.nlm.nih.gov/ns/archiving/1.4/" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    'xmlns:mml="http://www.w3.org/1998/Math/MathML" '
    'xmlns:xlink="http://www.w3.org/1999/xlink" '
    'xmlns:ali="http://www.niso.org/schemas/ali/1.0/" '
    "xsi:schemaLocation="
    '"https://jats.nlm.nih.gov/ns/archiving/1.4/ '
    'https://jats.nlm.nih.gov/archiving/1.4/xsd/JATS-archivearticle1-4.xsd" '
    'article-type="research-article" xml:lang="en" dtd-version="1.4">'
)
OAI_P3EGS = (
    '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
    "<GetRecord><record><metadata>"
    + re.sub(r"\A\s*<!DOCTYPE[^>]*>", "", P3EGS, count=1).replace(
        '<article article-type="research-article"', _OAI_ARTICLE_OPEN, 1
    )
    + "</metadata></record></GetRecord></OAI-PMH>"
)
assert _OAI_ARTICLE_OPEN in OAI_P3EGS and "<!DOCTYPE" not in OAI_P3EGS


class _Resp:
    def __init__(self, text=P3EGS):
        self.status_code = 200
        self.text = text
        self.url = P3EGS_URL
        self.headers = {"content-type": "application/xml"}


def _run(arguments, xml=P3EGS):
    tool = EuropePMCStructuredFullTextTool(
        next(
            t
            for t in read_json_list(default_tool_files["EuropePMC"])
            if t["name"] == "EuropePMC_get_full_text"
        )
    )
    with patch.object(europe_pmc_tool, "request_with_retry", return_value=_Resp(xml)):
        return tool.run(arguments)


def _digest(result):
    """The default output in the form the digest records it."""
    data = result["data"]

    def entry(text):
        return {"len": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()}

    return {
        "envelope_keys": sorted(result),
        "data_keys": sorted(data),
        "metadata": result["metadata"],
        "title": data["title"],
        "abstract": entry(data["abstract"]),
        "sections": {
            key: (
                entry(value)
                if isinstance(value, str)
                else [{"title": e["title"], **entry(e["text"])} for e in value]
            )
            for key, value in data["sections"].items()
        },
        "figures": data["figures"],
        "tables": data["tables"],
        "reference_count": data["reference_count"],
        "references_digest": entry(json.dumps(data["references"], ensure_ascii=False)),
        "figure_count": data["figure_count"],
        "table_count": data["table_count"],
    }


_RECORDED = {k: v for k, v in DIGEST.items() if k != "_note"}


def test_the_default_output_is_what_it_was_before():
    """Europe PMC fullTextXML has no namespace, so this is the old lookup."""
    result = _run({"pmcid": "PMC10220040"})

    assert result["status"] == "success"
    assert _digest(result) == _RECORDED


def test_the_recorded_article_is_parsed_the_same_from_the_oai_host():
    result = _run({"pmcid": "PMC10220040"}, xml=OAI_P3EGS)

    assert result["status"] == "success"
    assert _digest(result) == _RECORDED
    assert result["data"]["table_count"] == 3


def test_every_tag_of_the_oai_document_is_in_a_namespace():
    """Otherwise the test above would prove nothing about namespaced input."""
    import xml.etree.ElementTree as ET

    tags = [el.tag for el in ET.fromstring(OAI_P3EGS).iter()]

    assert len(tags) > 1900
    assert all(tag.startswith("{") for tag in tags)


def test_an_article_inside_the_efetch_wrapper_is_parsed_too():
    """The third source wraps the article in <pmc-articleset>, with no
    namespace. The lookup by local name must keep reading that as before."""
    body = re.sub(r"\A\s*<!DOCTYPE[^>]*>", "", P3EGS, count=1)
    wrapped = "<pmc-articleset>" + body + "</pmc-articleset>"

    result = _run({"pmcid": "PMC10220040"}, xml=wrapped)

    assert _digest(result) == _RECORDED


def test_a_page_that_is_not_an_article_is_an_error_not_an_empty_one():
    """A plain HTML page is well-formed XML. Parsing it gave an article with
    no title, sections, tables or references, as a success."""
    result = _run(
        {"pmcid": "PMC10220040"},
        xml="<html><body><h1>Just a moment...</h1></body></html>",
    )

    assert result["status"] == "error"
    assert "not a JATS article" in result["error"]
    assert "Just a moment" in result["error"]
    assert "data" not in result


def test_an_article_that_does_not_parse_is_still_an_error():
    """What the tool already did, kept as it was."""
    result = _run(
        {"pmcid": "PMC10220040"},
        xml="<article><body><p>an unescaped & breaks this</p></body></article>",
    )

    assert result["status"] == "error"
    assert "XML parse error" in result["error"]
    assert "data" not in result
