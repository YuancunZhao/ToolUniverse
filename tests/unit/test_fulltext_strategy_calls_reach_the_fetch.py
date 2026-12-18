"""Every call FULLTEXT_STRATEGY.md shows for the two Europe PMC full-text tools
gets past the tool's own argument checks.

Defect this covers
------------------
The strategy's "Other full-text routes" bullets read::

    - `EuropePMC_get_fulltext(article_id="PMC1234567")` returns raw XML ...
    - `EuropePMC_get_fulltext_snippets(article_id="PMC1234567", terms=["..."])` ...

Both tools read ``article_id`` only beside ``source_db``, so each call as
written answered ``status: error`` -- "Provide ``pmcid``, or ``fulltext_xml_url``,
or (``source_db`` + ``article_id``)" -- and made no request. The bullets were
written in 7625a690, a month after the tools began requiring the pair, and
stood in all three copies.

Why no earlier guard saw it
---------------------------
``scripts/check_skill_tool_calls.py`` reads ``tools.NAME(...)`` and
``tu run NAME '{json}'``; these are bare calls. A schema check would have
passed them anyway: ``article_id`` is declared, and ``terms`` is the only
required argument. That one of two declared arguments identifies nothing on
its own is something only the tool knows, so each call is run against the real
tool with the HTTP layer mocked and has to reach the fetch.

Scope
-----
The canonical file and both bundled copies, for the two tools whose whole job
is one fetch. No request leaves the process.
"""

import ast
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from tooluniverse import europe_pmc_tool
from tooluniverse.default_config import default_tool_files
from tooluniverse.europe_pmc_tool import (
    EuropePMCFullTextFetchTool,
    EuropePMCFullTextSnippetsTool,
)
from tooluniverse.utils import read_json_list

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
ROOTS = (
    ROOT / "skills",
    ROOT / "plugin" / "skills",
    ROOT / "plugins" / "tooluniverse" / "skills",
)
STRATEGY = Path("tooluniverse-literature-deep-research") / "FULLTEXT_STRATEGY.md"
TOOLS = {
    "EuropePMC_get_fulltext": EuropePMCFullTextFetchTool,
    "EuropePMC_get_fulltext_snippets": EuropePMCFullTextSnippetsTool,
}

# The bullet as it stood until now. It is the guard's negative control.
OLD_BULLET = (
    '- `EuropePMC_get_fulltext(article_id="PMC1234567")` returns raw XML with '
    "deterministic fallbacks and a `retrieval_trace`."
)

# A fenced block, or an inline span: the two places the strategy writes a call.
_SNIPPET = re.compile(r"```[^\n]*\n(.*?)```|`([^`\n]+)`", re.S)

ARTICLE = (
    ROOT / "tests" / "fixtures" / "europe_pmc" / "PMC10220040_fullTextXML.xml"
).read_text(encoding="utf-8")


class _Article:
    """The recorded article, served by whichever route is asked."""

    status_code = 200
    text = ARTICLE
    url = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC10220040/fullTextXML"
    headers = {"content-type": "application/xml"}


def _value(node):
    """The argument a documented call passes."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_value(item) for item in node.elts]
    pytest.fail(
        "a documented argument that is not a literal; give it a value here: "
        f"{ast.dump(node)[:120]}"
    )


def _documented_calls(text):
    """``[(tool name, arguments)]`` for every call of ``TOOLS`` the text shows."""
    calls = []
    for fenced, inline in _SNIPPET.findall(text):
        source = fenced.strip() if fenced else f"({inline})"
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue  # prose that happens to sit in a code span
        for node in ast.walk(tree):
            called = isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            if called and node.func.id in TOOLS:
                arguments = {kw.arg: _value(kw.value) for kw in node.keywords}
                calls.append((node.func.id, arguments))
    return calls


def _refused(name, arguments):
    """Whether the tool turns this call away before it fetches anything."""
    config = next(
        tool
        for tool in read_json_list(default_tool_files["EuropePMC"])
        if tool["name"] == name
    )
    with patch.object(
        europe_pmc_tool, "request_with_retry", return_value=_Article()
    ) as http:
        result = TOOLS[name](config).run(arguments)
    # Both tools put the trace on every result that fetched, and on no other.
    return http.call_count == 0 or "retrieval_trace" not in result, result


def test_the_check_refuses_the_call_the_strategy_used_to_show():
    """The negative control: on the old bullet the guard fails, by this measure."""
    calls = _documented_calls(OLD_BULLET)

    assert calls == [("EuropePMC_get_fulltext", {"article_id": "PMC1234567"})]
    refused, result = _refused(*calls[0])
    assert refused, result
    assert result["status"] == "error" and "source_db" in result["error"]


def test_a_call_that_identifies_its_article_is_not_refused():
    """The same call with the argument the tool reads alone is not refused, so
    the control above is refused for the reason it says and no other."""
    refused, result = _refused("EuropePMC_get_fulltext", {"pmcid": "PMC1234567"})

    assert not refused, result
    assert result["status"] == "success"


@pytest.mark.parametrize("root", ROOTS, ids=["skills", "plugin", "plugins"])
def test_each_documented_fulltext_call_reaches_the_fetch(root):
    """A call the tool refuses before fetching is not a route a reader can take."""
    calls = _documented_calls((root / STRATEGY).read_text(encoding="utf-8"))

    assert {name for name, _ in calls} == set(TOOLS), (
        "the strategy no longer shows a call for each of these tools"
    )
    refused = [
        (name, arguments, result)
        for name, arguments in calls
        for refused, result in [_refused(name, arguments)]
        if refused
    ]
    assert not refused, f"documented calls the tool refuses before fetching: {refused}"
