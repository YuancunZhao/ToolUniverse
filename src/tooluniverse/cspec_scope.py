"""Version-bound scope of a CSpec rule set.

A rule set states its scope in the title of its own panel on the version-bound
official page (``#ruleSet-<id> .panel-title .title-text``). That title -- bound
to the exact version the page displays -- is the only scope evidence used here.
A VCEP label, the word "mitochondrial" elsewhere in a document, or the
unversioned page never is: GN014 and GN015 share one VCEP label ("Mitochondrial
Disease Nuclear and Mitochondrial Expert Panel") and GN014's POLG rule set says
"Disease: Mitochondrial disease", yet only GN015's rule set is titled
"Rules for Mitochondrial Genes".

Only an exact registered statement maps to a scope class. Any other title is
"no registered scope", which leaves the candidate on the ordinary
page-verification path; a page that cannot be fetched or does not display the
requested version is an error, which callers must treat as unknown scope.
"""

import re
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup


MITOCHONDRIAL_SCOPE = "mitochondrial_reference_genome_genes"

# Exact rule-set panel title -> scope class. Verified against the version-bound
# pages on 2026-11-20 and 2026-12-01 (GN015 ?version=1.0 and ?version=1.0.0
# both display this title on rule set 135641398).
SCOPE_STATEMENTS = {
    "Rules for Mitochondrial Genes": MITOCHONDRIAL_SCOPE,
}


def scope_class(statement: Any) -> Optional[str]:
    """Scope class of an exact rule-set panel title, or None."""
    if not isinstance(statement, str):
        return None
    return SCOPE_STATEMENTS.get(" ".join(statement.split()))


_TAG = re.compile(r"</?[A-Za-z][^>]*>")


def has_markup(text: Any) -> bool:
    """True for a page that carries HTML tags.

    Rule text itself contains ``<`` and ``>`` (``p<0.05``, ``odds ratio >2``),
    so their mere presence says nothing about markup.
    """
    return isinstance(text, str) and _TAG.search(text) is not None


def page_displayed_version(page_text: str) -> Tuple[Optional[str], Optional[str]]:
    """Version a document page displays, read the way the provider renders it."""
    if not isinstance(page_text, str) or not page_text.strip():
        return None, "official page is empty"
    if has_markup(page_text):
        containers = BeautifulSoup(page_text, "html.parser").select(
            "span.prop-value.version"
        )
        if containers:
            if len(containers) != 1:
                return None, "official page must have one version container"
            label = containers[0].select_one(".prop")
            value = containers[0].select_one(".value")
            if (
                label is None
                or label.get_text(" ", strip=True) != "Version"
                or value is None
            ):
                return None, "official page version container is malformed"
            shown = value.get_text(" ", strip=True)
            if not shown:
                return None, "official page version container is empty"
            return shown, None
        # This module is a leaf (the rule and material readers import it),
        # so the visible text is extracted here rather than pulled from the
        # combination module, which imports them.
        page_text = BeautifulSoup(page_text, "html.parser").get_text(" ", strip=True)
    tokens = re.findall(
        r"\bVersion\s*:\s*([0-9]+(?:\.[0-9]+)*)", page_text, re.IGNORECASE
    )
    if len(tokens) != 1:
        return None, "official page must state exactly one version"
    return tokens[0], None


def rule_set_title(
    page_text: str, rule_set_id: str
) -> Tuple[Optional[str], Optional[str]]:
    """Panel title of one rule-set container on a document page."""
    if not has_markup(page_text):
        return None, "official page has no rule-set container markup"
    soup = BeautifulSoup(page_text, "html.parser")
    containers = soup.find_all(id=f"ruleSet-{rule_set_id}")
    if len(containers) != 1:
        return (
            None,
            f"official page must have exactly one rule-set container for "
            f"{rule_set_id} (found {len(containers)})",
        )
    titles = containers[0].select(".panel-title .title-text")
    if len(titles) != 1:
        return None, "rule-set container has no single panel title"
    title = " ".join(titles[0].get_text(" ", strip=True).split())
    if not title:
        return None, "rule-set panel title is empty"
    return title, None


def version_bound_page_url(page_url: str, spec_id: str, version: str) -> Optional[str]:
    """Error when ``page_url`` is not the version-bound address of (spec, version)."""
    if not isinstance(page_url, str) or not page_url.strip():
        return "official page URL is missing"
    parsed = urlparse(page_url)
    if not parsed.path.rstrip("/").endswith(f"/{spec_id}"):
        return "official page URL does not match the specification id"
    if parse_qs(parsed.query).get("version") != [version]:
        return f"official page URL is not bound to the requested version ({version!r})"
    return None


def text_scope_statement(page_text: str) -> Tuple[Optional[str], Optional[str]]:
    """Scope statement of a page that carries no markup (a text rendering).

    Without containers a title cannot be attributed to one rule set, so only
    an exact registered statement standing alone on a line counts, and only
    when the page carries exactly one such statement.
    """
    found = []
    for line in page_text.splitlines():
        statement = " ".join(line.split())
        if statement in SCOPE_STATEMENTS and statement not in found:
            found.append(statement)
    if len(found) > 1:
        return None, "text page carries more than one registered scope statement"
    return (found[0], None) if found else (None, None)


def verify_rule_set_scope(
    page_text: str,
    page_url: str,
    spec_id: str,
    version: str,
    rule_set_id: str,
    page_sha256: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read one rule set's scope from a version-bound page.

    Returns ``(record, None)`` when the rule-set panel title is a registered
    scope statement displayed under exactly ``version``; ``(None, None)`` when
    the page is valid but carries no registered statement (no known scope: the
    caller must verify the candidate by its page content); and
    ``(None, error)`` when the page cannot serve as scope evidence at all.
    """
    if not isinstance(version, str) or not version.strip():
        return None, "Released specification has no exact string version"
    error = version_bound_page_url(page_url, spec_id, version)
    if error:
        return None, error
    shown, error = page_displayed_version(page_text)
    if error:
        return None, error
    if shown != version:
        return (
            None,
            f"official page displays version {shown!r}, not the requested {version!r}",
        )
    if has_markup(page_text):
        title, error = rule_set_title(page_text, rule_set_id)
    else:
        title, error = text_scope_statement(page_text)
    if error:
        return None, error
    scope = scope_class(title)
    if scope is None:
        return None, None
    return (
        {
            "specification_id": spec_id,
            "version": version,
            "rule_set_id": rule_set_id,
            "scope": scope,
            "scope_statement": title,
            "page_url": page_url,
            "displayed_version": shown,
            "page_sha256": page_sha256,
        },
        None,
    )


def gene_in_scope(
    scope: str, gene: str, members: Dict[str, frozenset]
) -> Optional[bool]:
    """None when the scope class has no member list; else membership (exact)."""
    known = members.get(scope)
    if known is None:
        return None
    return str(gene).strip().upper() in known
