import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Sequence, Tuple
from .base_rest_tool import BaseRESTTool
from .http_utils import redact_url_secrets, request_with_retry
from .ncbi_eutils_tool import esearch_query_disclosure
from .provider_rate_limit import enforce_provider_rate_limit
from .tool_registry import register_tool
from .utils import hoist_error


def _clean_doi(value: Any) -> str:
    """Normalize a raw DOI string: drop any display prefix and trailing dot."""
    text = str(value or "").strip()
    if text[:4].lower() == "doi:":
        text = text[4:].strip()
    return text.rstrip(".")


def _doi_from_articleids(articleids: Any) -> str:
    """Pull the DOI out of an esummary ``articleids`` list.

    This is the structured, canonical location: NCBI stores a bare
    ``{"idtype": "doi", "value": "10.x/y"}`` entry with no display prefix
    and no other identifier mixed in.
    """
    for aid in articleids or []:
        if isinstance(aid, dict) and aid.get("idtype") == "doi":
            doi = _clean_doi(aid.get("value"))
            if doi:
                return doi
    return ""


def _doi_from_elocationid(elocationid: Any) -> str:
    """Pull the DOI out of an esummary ``elocationid`` display string.

    Handles ``"doi: 10.1234/abc"`` and the mixed preprint form
    ``"pii: 2026.02.14.705936. doi: 10.64898/2026.02.14.705936"``.
    """
    text = str(elocationid or "")
    lowered = text.lower()
    if "doi:" not in lowered:
        return ""
    # Take the first token after "doi:" that contains '/' (valid DOI structure).
    doi_part = text[lowered.index("doi:") + 4 :].strip()
    for token in doi_part.split():
        if "/" in token:
            return token.rstrip(".")
    return ""


def _extract_doi(article_data: dict[str, Any]) -> str:
    """Extract the DOI from a PubMed esummary record.

    Fix-R25: the DOI used to be parsed *only* out of ``elocationid``, which
    NCBI leaves empty for essentially every record published before ~2008 --
    so ``doi``/``doi_url`` came back null for the whole older literature even
    though the DOI was sitting in ``articleids`` in the very same response
    (confirmed live for PMIDs 15720521, 17354009, 15500562, 14765742,
    14627096, 5794093). ``articleids`` is preferred over ``elocationid``
    because it is the structured field: it is populated for both old and new
    records, its value needs no parsing, and it can never be confused with the
    ``pii`` that NCBI packs into the same ``elocationid`` display string.
    ``elocationid`` is kept as a fallback for records that carry one but no
    ``doi`` articleid.
    """
    return _doi_from_articleids(
        article_data.get("articleids")
    ) or _doi_from_elocationid(article_data.get("elocationid"))


# --------------------------------------------------------------------------- #
# What `term` PubMed_search_articles sends for `query`
# --------------------------------------------------------------------------- #

# Known synonyms of single bare words, for `query_mode: auto`. Deliberately
# small, and two kinds of word only: inflections of the same word
# (truncating / truncated / truncation) and a name the literature changed
# ("variant" was "mutation" before the terminology moved). Nothing here is a
# broader or narrower concept -- nonsense and frameshift are TYPES of
# truncating variant, not other words for it, and are left out on purpose.
# Every key is one word and every synonym is one word; a multi-word or
# hyphenated concept is never grouped (see `build_effective_query`).
_SYNONYM_GROUPS: Dict[str, Tuple[str, ...]] = {
    "truncating": ("truncated", "truncation"),
    "truncated": ("truncating", "truncation"),
    "truncation": ("truncating", "truncated"),
    "variant": ("variants", "mutation", "mutations"),
    "variants": ("variant", "mutation", "mutations"),
    "mutation": ("mutations", "variant", "variants"),
    "mutations": ("mutation", "variant", "variants"),
    "pathogenic": ("pathogenicity",),
    "pathogenicity": ("pathogenic",),
    "phenotype": ("phenotypes", "phenotypic"),
    "phenotypes": ("phenotype", "phenotypic"),
    "phenotypic": ("phenotype", "phenotypes"),
    "allele": ("alleles", "allelic"),
    "alleles": ("allele", "allelic"),
    "allelic": ("allele", "alleles"),
    "haploinsufficiency": ("haploinsufficient",),
    "haploinsufficient": ("haploinsufficiency",),
    "disease": ("diseases", "disorder", "disorders"),
    "diseases": ("disease", "disorder", "disorders"),
    "disorder": ("disorders", "disease", "diseases"),
    "disorders": ("disorder", "disease", "diseases"),
}

_BOOLEAN_WORDS = frozenset({"AND", "OR", "NOT"})
# A bare word: letters, digits, a hyphen or an apostrophe.
_BARE_WORD = re.compile(r"[\w'\-]+")
# A quoted phrase as the caller wrote it, kept whole when text around it is
# rewritten.
_QUOTED_PHRASE = re.compile(r'("[^"]*")')
# A `[field]` tag, with the space before it.
_FIELD_TAG = re.compile(r"\s*\[[^\[\]]*\]")
_EXPLICIT_AND = re.compile(r"\s+AND\s+")
_OR_OR_NOT = re.compile(r"\s+(?:OR|NOT)\s+")
_MAX_SUGGESTIONS = 4


def is_simple_query(query: str) -> bool:
    """True when `query` is nothing but whitespace-separated bare words.

    Such a query carries no PubMed syntax to preserve: no quoted phrase,
    Boolean operator, field tag, wildcard, range or proximity operator.
    PubMed ANDs every word. Anything else is syntax whose meaning a rewrite
    could change, so it is never eligible for synonym grouping.
    """
    words = query.split()
    return bool(words) and all(
        _BARE_WORD.fullmatch(word) and word.upper() not in _BOOLEAN_WORDS
        for word in words
    )


def _group_known_synonyms(query: str) -> str:
    """Each known bare word becomes `(word OR synonym ...)`, in place.

    The original word stays the first alternative of its group, so every
    group matches at least what the bare word matched and the grouped query
    can only widen the result, never empty it.
    """
    grouped = []
    for word in query.split():
        synonyms = _SYNONYM_GROUPS.get(word.lower())
        if synonyms:
            grouped.append("(" + " OR ".join((word, *synonyms)) + ")")
        else:
            grouped.append(word.replace("-", " "))
    return " ".join(grouped)


def build_effective_query(query: Any, query_mode: Any = None) -> str:
    """The `term` PubMed_search_articles sends to esearch for `query`.

    `exact` sends the text untouched, hyphens included.

    `auto` (the default) groups each known bare word of a plain keyword
    query with its synonyms (`_SYNONYM_GROUPS`). A query carrying any PubMed
    syntax -- a quoted phrase, a Boolean operator, a `[field]` tag -- is
    passed through intact, including hyphens. No quote is ever removed and no
    operator or field is ever added, dropped or moved.

    Whatever is sent is reported beside the submitted text as
    `metadata.effective_query`, so a rewrite is never silent.
    """
    if not isinstance(query, str):
        raise ValueError(f"query must be a string, got {type(query).__name__}")
    if query_mode is None or (isinstance(query_mode, str) and not query_mode.strip()):
        mode = "auto"
    elif isinstance(query_mode, str) and query_mode.strip().lower() in (
        "auto",
        "exact",
    ):
        mode = query_mode.strip().lower()
    else:
        # Never fall back to a mode the caller did not choose: an unreadable
        # `query_mode` with a rewritten query is a silent downgrade.
        raise ValueError(f"query_mode must be 'auto' or 'exact', got {query_mode!r}")
    if mode == "exact":
        return query
    if is_simple_query(query):
        return _group_known_synonyms(query)
    return query


def _shorter_conjunctions(text: str) -> List[str]:
    """`text` keeping only its leading concepts, longest first.

    Only an all-AND query is shortened: every dropped concept widens it. A
    query with OR or NOT is left alone, because dropping a concept from one
    is not reliably a widening.
    """
    stripped = text.strip()
    if _OR_OR_NOT.search(stripped):
        return []
    if _EXPLICIT_AND.search(stripped):
        concepts, joiner, plain = _EXPLICIT_AND.split(stripped), " AND ", False
    elif is_simple_query(stripped):
        concepts, joiner, plain = stripped.split(), " ", True
    else:
        return []
    shorter = []
    if len(concepts) >= 3:
        shorter.append(joiner.join(concepts[:2]))
    if len(concepts) >= 4:
        shorter.append(joiner.join(concepts[:3]))
    # A two-word plain query is already the shortest form of its relationship,
    # so its first word alone is a last resort -- and by its own result says
    # whether that word matches anything at all.
    if plain and len(concepts) == 2:
        shorter.append(concepts[0])
    return shorter


def _without_phrases(query: str, phrases: Sequence[str]) -> str:
    """`query` minus each phrase in `phrases`, with the conjunction they
    left dangling removed."""
    remainder = query
    for phrase in phrases:
        remainder = remainder.replace(phrase, " ")
    remainder = " ".join(remainder.split())
    remainder = re.sub(r"\b(AND|OR)(?:\s+(?:AND|OR))+\b", r"\1", remainder)
    return re.sub(r"^(?:AND|OR)\s+|\s+(?:AND|OR)$", "", remainder).strip()


def suggest_relaxed_queries(
    query: str,
    quoted_phrases_not_found: Sequence[str] = (),
    hits_remain: bool = False,
) -> List[str]:
    """Broader queries to try when a search came back over-constrained.

    Each suggestion drops one kind of constraint from `query`, most specific
    first: a quoted phrase PubMed could not match becomes bare words, a
    `[field]` tag is removed so all fields are searched, and an all-AND query
    keeps only its leading concepts.

    A quoted phrase PubMed rejected is handled first, because it is the
    constraint the index has already named. It is never suggested on its own
    or kept while other concepts are dropped. With `hits_remain` PubMed has
    already answered the query without that phrase, so unquoting it is the
    only relaxation left to offer; with nothing found, PubMed has already run
    the rest of the query and got nothing, so the rest is shortened instead
    of offered again as it stands.
    """
    suggestions: List[str] = []
    seen = set()

    def add(candidate: str) -> None:
        text = " ".join(candidate.split())
        if text and text.lower() not in seen and text.lower() != query.lower():
            seen.add(text.lower())
            suggestions.append(text)

    def add_structural(text: str) -> None:
        untagged, n_tags = _FIELD_TAG.subn("", text)
        if n_tags:
            add(untagged)
        for shorter in _shorter_conjunctions(text):
            add(shorter)

    phrases = [
        phrase for phrase in quoted_phrases_not_found if phrase and phrase in query
    ]
    if phrases:
        unquoted = query
        for phrase in phrases:
            unquoted = unquoted.replace(phrase, phrase.strip('"'))
        add(unquoted)
        if not hits_remain:
            remainder = _without_phrases(query, phrases)
            if remainder:
                add_structural(remainder)
        return suggestions[:_MAX_SUGGESTIONS]

    add_structural(query)
    return suggestions[:_MAX_SUGGESTIONS]


@register_tool("PubMedRESTTool")
class PubMedRESTTool(BaseRESTTool):
    """Generic REST tool for PubMed E-utilities (efetch, elink).

    Implements rate limiting per NCBI guidelines:
    - Without API key: 3 requests/second
    - With API key: 10 requests/second

    API key is resolved from the active request, with NCBI_API_KEY as the
    local environment fallback.
    Get your free key at: https://www.ncbi.nlm.nih.gov/account/
    """

    def __init__(self, tool_config):
        super().__init__(tool_config)

    @property
    def default_api_key(self) -> str:
        """Resolve the NCBI API key for the active request."""
        return self.credential("NCBI_API_KEY") or ""

    def _get_param_mapping(self) -> Dict[str, str]:
        """Map PubMed E-utilities parameter names."""
        return {
            "limit": "retmax",  # limit -> retmax for E-utilities
        }

    def _enforce_rate_limit(self, api_key: str) -> None:
        """Enforce NCBI quotas independently for each user credential."""
        enforce_provider_rate_limit("ncbi", api_key, 10.0 if api_key else 3.0)

    def _build_params(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Build E-utilities parameters with special handling."""
        params = {}

        # Start with default params from config (db, dbfrom, cmd, linkname, retmode, rettype)
        for key in ["db", "dbfrom", "cmd", "linkname", "retmode", "rettype"]:
            if key in self.tool_config["fields"]:
                params[key] = self.tool_config["fields"][key]

        # Handle PMID as 'id' parameter (for efetch, elink)
        # PMIDs can be passed as integer or string, coerce to string for API
        if "pmid" in args:
            pmid = args["pmid"]
            if isinstance(pmid, int):
                pmid = str(pmid)
            elif not isinstance(pmid, str):
                raise ValueError(
                    f"pmid must be string or integer, got {type(pmid).__name__}"
                )
            params["id"] = pmid.strip()

        # Handle query as 'term' parameter (for esearch). What is sent is
        # decided by `build_effective_query`: Fix-R9C-1 -- NCBI's automatic
        # term-mapping treats a hyphenated compound (e.g. "CYP3A5-guided") as
        # a literal [All Fields] phrase rather than decomposing it into
        # individual words, confirmed via raw E-utils curl to zero out an
        # otherwise-matching multi-keyword AND query (0 results for
        # "CYP3A5-guided tacrolimus dosing kidney transplant" vs. 38 with the
        # hyphen replaced by a space, and "COVID-19" unaffected) -- plus the
        # `query_mode` synonym grouping.
        if "query" in args:
            params["term"] = build_effective_query(
                args["query"], args.get("query_mode")
            )

        # Add API key from environment variable
        if self.default_api_key:
            params["api_key"] = self.default_api_key

        # Handle limit/max_results — accept max_results as alias for limit.
        # Use `is not None` so limit=0 is honoured (0 is falsy but valid).
        limit_val = (
            args.get("limit")
            if args.get("limit") is not None
            else args.get("max_results")
        )
        if limit_val is not None:
            params["retmax"] = max(0, int(limit_val))

        # Forward date-range parameters for esearch.
        # Fix-R16E-1: NCBI's esearch silently ignores mindate/maxdate
        # entirely unless BOTH are present -- confirmed live that
        # mindate alone (an open-ended "from this date on" range, the
        # natural way a caller would use it) returns the exact same
        # unfiltered count as no date params at all, while mindate+maxdate
        # together correctly filters. Backfill whichever bound is missing
        # with a placeholder outside PubMed's real date range so an
        # open-ended query still filters as the caller intends. Also
        # confirmed omitting datetype (even with both dates set) silently
        # changes NCBI's filter basis from publication date to Entrez
        # date, so default it to "pdat" per this tool's own documented
        # default whenever any date bound is supplied.
        for date_key in ("mindate", "maxdate", "datetype"):
            if date_key in args and args[date_key]:
                params[date_key] = args[date_key]
        if "mindate" in params or "maxdate" in params:
            params.setdefault("mindate", "1000")
            params.setdefault("maxdate", "3000")
            params.setdefault("datetype", "pdat")

        # Forward sort parameter for esearch
        # Valid values: pub_date, Author, JournalName, relevance
        if "sort" in args and args["sort"]:
            params["sort"] = args["sort"]

        # Set retmode to json for elink and esearch (easier parsing)
        endpoint = self.tool_config["fields"]["endpoint"]
        if "retmode" not in params and ("elink" in endpoint or "esearch" in endpoint):
            params["retmode"] = "json"

        return params

    def _fetch_summaries(self, pmid_list: list) -> Dict[str, Any]:
        """Fetch article summaries for a list of PMIDs using esummary.

        Args:
            pmid_list: List of PubMed IDs

        Returns:
            Dict with article summaries or error
        """
        if not pmid_list:
            return {"status": "success", "data": []}

        def parse_article(pmid: str, article_data: Dict[str, Any]) -> Dict[str, Any]:
            # Extract author list. esummary returns the complete author list, so
            # the full count is always known even though only the first 5 names
            # are echoed back here (kept at 5 to bound the payload size). Report
            # `author_count` / `authors_truncated` alongside so a caller building
            # a bibliography can tell "this article really has 5 authors" apart
            # from "we cut the list short" -- otherwise the two are
            # byte-indistinguishable. Use PubMed_get_article for the full list.
            all_authors = [
                author.get("name", "") for author in article_data.get("authors", [])
            ]
            authors = all_authors[:5]  # Limit to first 5 authors

            # Extract article info
            pub_date = article_data.get("pubdate", "")
            pub_year = pub_date.split()[0] if pub_date else ""

            doi = _extract_doi(article_data) or None

            journal = article_data.get(
                "fulljournalname", article_data.get("source", "")
            )
            journal = journal or None

            # Check for PMC ID
            pmcid = ""
            for aid in article_data.get("articleids", []):
                if aid.get("idtype") == "pmc":
                    raw_val = aid["value"]
                    # NCBI esummary returns PMC IDs already prefixed (e.g. "PMC12948714").
                    # Avoid double-prefixing to "PMCPMC12948714".
                    pmcid = raw_val if raw_val.startswith("PMC") else f"PMC{raw_val}"
                    break
            pmcid = pmcid or None

            return {
                "pmid": pmid,
                "title": article_data.get("title", ""),
                "authors": authors,
                "author_count": len(all_authors),
                "authors_truncated": len(all_authors) > 5,
                "journal": journal,
                "pub_date": pub_date,
                "pub_year": pub_year,
                "doi": doi,
                "pmcid": pmcid,
                "article_type": ", ".join(article_data.get("pubtype", [])),
                "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                "doi_url": f"https://doi.org/{doi}" if doi else None,
                "pmc_url": (
                    f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}/"
                    if pmcid
                    else None
                ),
            }

        try:
            api_key = self.default_api_key
            base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
            summary_url = f"{base}/esummary.fcgi"

            articles = []
            failed_pmids = []
            warnings = []

            # Batch fetch first, then isolate failures.
            chunk_size = 100
            for chunk_start in range(0, len(pmid_list), chunk_size):
                chunk = pmid_list[chunk_start : chunk_start + chunk_size]
                self._enforce_rate_limit(api_key)
                params = {
                    "db": "pubmed",
                    "id": ",".join(chunk),
                    "retmode": "json",
                }
                if api_key:
                    params["api_key"] = api_key

                response = request_with_retry(
                    self.session,
                    "GET",
                    summary_url,
                    params=params,
                    timeout=self.timeout,
                    max_attempts=3,
                )

                if response.status_code != 200:
                    warnings.append(
                        f"Batch summary fetch failed (HTTP {response.status_code}) for {len(chunk)} PMIDs"
                    )
                    failed_pmids.extend(chunk)
                    continue

                try:
                    data = response.json()
                except ValueError:
                    warnings.append(
                        f"Batch summary fetch returned invalid JSON for {len(chunk)} PMIDs"
                    )
                    failed_pmids.extend(chunk)
                    continue

                if "error" in data:
                    warnings.append(
                        f"NCBI API error on batch summary fetch: {data.get('error')}"
                    )
                    failed_pmids.extend(chunk)
                    continue

                result = data.get("result", {})
                for pmid in chunk:
                    article_data = result.get(pmid)
                    if article_data:
                        articles.append(parse_article(pmid, article_data))
                    else:
                        failed_pmids.append(pmid)

            # Retry failures one-by-one to isolate transient per-ID issues.
            retry_failed_pmids = []
            for pmid in failed_pmids:
                self._enforce_rate_limit(api_key)
                params = {"db": "pubmed", "id": pmid, "retmode": "json"}
                if api_key:
                    params["api_key"] = api_key

                try:
                    response = request_with_retry(
                        self.session,
                        "GET",
                        summary_url,
                        params=params,
                        timeout=self.timeout,
                        max_attempts=2,
                    )
                except Exception as error:
                    retry_failed_pmids.append((pmid, str(error)))
                    continue

                if response.status_code != 200:
                    retry_failed_pmids.append((pmid, f"HTTP {response.status_code}"))
                    continue

                try:
                    data = response.json()
                    article_data = data.get("result", {}).get(pmid)
                    if article_data:
                        articles.append(parse_article(pmid, article_data))
                    else:
                        retry_failed_pmids.append((pmid, "summary missing for PMID"))
                except Exception as error:
                    retry_failed_pmids.append((pmid, str(error)))

            if retry_failed_pmids:
                warnings.append(
                    f"Failed to fetch summaries for {len(retry_failed_pmids)} PMIDs after per-ID retry"
                )

            if not articles:
                error_msg = (
                    warnings[0] if warnings else "Failed to fetch article summaries"
                )
                return {"status": "error", "error": error_msg}

            result = {"status": "success", "data": articles}
            if warnings:
                result["warning"] = "; ".join(warnings)
            return result

        except Exception as e:
            return {
                "status": "error",
                "error": f"Failed to fetch article summaries: {str(e)}",
            }

    def _parse_efetch_xml(self, response) -> Dict[str, Any]:
        """Parse PubMed efetch XML into structured article data."""
        try:
            root = ET.fromstring(response.text)
        except ET.ParseError:
            return {
                "status": "success",
                "data": response.text,
                "url": redact_url_secrets(response.url),
            }

        def _text(el, path, default=""):
            found = el.find(path) if el is not None else None
            return found.text if found is not None and found.text else default

        def _itertext(el, path):
            found = el.find(path) if el is not None else None
            return "".join(found.itertext()) if found is not None else ""

        def _parse_article(article_el):
            cit = article_el.find("MedlineCitation")
            art = cit.find("Article") if cit is not None else None
            if cit is None or art is None:
                return None

            pmid = _text(cit, "PMID")
            title = _itertext(art, "ArticleTitle")

            # Abstract: join labeled sections
            abstract_parts = []
            for at in art.findall("Abstract/AbstractText") or []:
                label, text = at.get("Label", ""), "".join(at.itertext()).strip()
                if text:
                    abstract_parts.append(f"{label}: {text}" if label else text)
            abstract = " ".join(abstract_parts)

            # Complete author list, including consortium/collective authors.
            authors = []
            for au in art.findall("AuthorList/Author") or []:
                last, fore = au.findtext("LastName", ""), au.findtext("ForeName", "")
                collective = au.findtext("CollectiveName", "")
                name = (f"{last} {fore}".strip() if last else fore) or collective
                if not name:
                    continue
                entry = {"name": name}
                affiliations = [
                    "".join(aff.itertext()).strip()
                    for aff in au.findall("AffiliationInfo/Affiliation")
                    if "".join(aff.itertext()).strip()
                ]
                if affiliations:
                    entry["affiliation"] = affiliations[0]
                    entry["affiliations"] = affiliations
                authors.append(entry)

            journal_el = art.find("Journal")
            journal = _text(journal_el, "Title") or _text(journal_el, "ISOAbbreviation")

            # Fix-R25: same root cause as the esummary path -- older records
            # (verified live for PMID 15720521) carry no <ELocationID> at all
            # while still listing the DOI in <PubmedData><ArticleIdList>.
            # Unlike esummary's free-text `elocationid`, the XML ELocationID is
            # explicitly typed (EIdType="doi") and needs no parsing, so it stays
            # the primary source here and ArticleIdList is added as a fallback.
            doi = _clean_doi(
                next(
                    (
                        eid.text
                        for eid in art.findall("ELocationID")
                        if eid.get("EIdType") == "doi" and eid.text
                    ),
                    "",
                )
            ) or _clean_doi(
                next(
                    (
                        aid.text
                        for aid in article_el.findall(".//ArticleIdList/ArticleId")
                        if aid.get("IdType") == "doi" and aid.text
                    ),
                    "",
                )
            )

            pd = art.find(".//PubDate")
            pub_year = _text(pd, "Year")
            pub_date = " ".join(
                filter(None, [pub_year, _text(pd, "Month"), _text(pd, "Day")])
            )

            mesh = [
                d.text
                for d in cit.findall("MeshHeadingList/MeshHeading/DescriptorName")
                if d.text
            ]
            pub_types = [pt.text for pt in art.findall(".//PublicationType") if pt.text]

            return {
                "pmid": pmid,
                "title": title,
                "abstract": abstract or None,
                "authors": authors,
                "author_count": len(authors),
                "journal": journal or None,
                "pub_date": pub_date,
                "pub_year": pub_year,
                "doi": doi or None,
                "doi_url": f"https://doi.org/{doi}" if doi else None,
                "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                "mesh_terms": mesh or None,
                "publication_types": pub_types or None,
            }

        articles = [
            a
            for a in (_parse_article(el) for el in root.findall(".//PubmedArticle"))
            if a
        ]
        data = articles[0] if len(articles) == 1 else articles
        result = {
            "status": "success",
            "data": data,
            "url": redact_url_secrets(response.url),
        }
        if len(articles) != 1:
            result["count"] = len(articles)
        return result

    @staticmethod
    def _search_warning_metadata(esearch_result: dict) -> dict:
        """Surface NCBI's own report that it did not run the query as asked.

        Fix-54A-1: this parsing was PubMed-only, but every eutils database
        behaves identically -- measured across fourteen of them -- and twelve
        other modules here parse esearch responses without reading either
        disclosure container. The logic now lives in one place,
        :func:`~tooluniverse.ncbi_eutils_tool.esearch_query_disclosure`, which
        carries the measurements; this method stays as PubMed's entry point.

        The sweep is NOT complete. Six modules were wired (medgen, sra,
        ncbi_sra, ncbi_nucleotide, epigenomics' four GEO searches, and this
        one). Still unwired, all confirmed to parse ``esearchresult`` and build
        their own payload, all with a measured database in that table:
        ``clinvar_tool``, ``dbsnp_tool``, ``pmc_tool``, ``geo_tool``,
        ``unified_guideline_tools``, ``clinical_society_tools`` and
        ``icite_tool``. ``pmc_tool`` and ``icite_tool`` return a bare list with
        nowhere to put the disclosure, so wiring them is a response-shape
        change rather than an additive one.

        Note this method splats its result flat into ``metadata`` while the six
        new sites nest it under a ``query_disclosure`` key. One helper, two
        shapes; unifying them would change PubMed's published response.

        PubMed is also the one caller that asks the helper for
        ``executed_query`` on a search NCBI did not alter. PubMed rewrites the
        most and discloses the least: Automatic Term Mapping turns every bare
        word into a `[Supplementary Concept]` clause, and a `[field]` tag it
        does not know is dropped with ``fieldsnotfound`` left empty. With the
        opt-in off, the executed query reached the caller only when a term was
        dropped, so an ordinary hit and every empty search reported the
        submitted text alone (measured live, 2026-12-02; the fixtures are under
        ``tests/fixtures/pubmed_esearch``). The other five consumers keep the
        default and their published shapes.
        """
        return esearch_query_disclosure(
            esearch_result, source="PubMed", always_report_executed_query=True
        )

    @staticmethod
    def _article_search_metadata(
        arguments: Dict[str, Any],
        effective_query: Any,
        esearch_result: Dict[str, Any],
        search_warnings: Dict[str, Any],
        *,
        count: int,
        total: int,
    ) -> Dict[str, Any]:
        """Metadata of an article search, with the same keys on every path.

        Alongside the keys that were already published, a search always
        carries: `submitted_query` (the text as given), `effective_query` (the
        `term` actually sent), `executed_query` (what NCBI wrote down as having
        run, or null when it wrote none), `warnings` (a list; the singular
        `warning` is kept beside it), `suggested_queries` (broader queries to
        try) and `possible_overconstraint`.

        `possible_overconstraint` is true when the query found nothing or when
        NCBI could not match a quoted phrase in it. A zero is a statement about
        the query, not about the literature: PubMed ANDs every term, so the
        five-word query that starts a variant assessment matches nothing where
        its first two words do. The flag and the suggestions say so instead of
        leaving a bare `total: 0` to be read as "no such literature".
        """
        submitted = arguments.get("query")
        quoted_not_found = search_warnings.get("quoted_phrases_not_found") or []
        zero = total == 0

        warnings: List[str] = []
        if search_warnings.get("warning"):
            warnings.append(search_warnings["warning"])
        suggestions: List[str] = []
        if zero:
            suggestions = suggest_relaxed_queries(str(submitted))
            note = (
                "PubMed returned no articles for this query, which may be "
                "over-constrained: PubMed ANDs every term, so a long or highly "
                "specific query can match nothing even where relevant "
                "literature exists. Read this as no match for the QUERY, not "
                "as absence of literature."
            )
            if suggestions:
                note += " Broader queries to try: " + "; ".join(
                    repr(query) for query in suggestions
                )
            warnings.append(note)
            if arguments.get("mindate") or arguments.get("maxdate"):
                warnings.append(
                    "A date range was applied (mindate="
                    f"{arguments.get('mindate')!r}, maxdate="
                    f"{arguments.get('maxdate')!r}), which narrows the search "
                    "further; try again without it."
                )
        elif quoted_not_found:
            suggestions = suggest_relaxed_queries(
                str(submitted), quoted_not_found, hits_remain=True
            )
            warnings.append(
                "The quoted phrase(s) "
                + ", ".join(repr(phrase) for phrase in quoted_not_found)
                + " were too restrictive for the index: PubMed dropped them, "
                "so these results answer a broader query than the one "
                "submitted."
            )

        return {
            "count": count,
            "total": total,
            "query": submitted,
            "source": "PubMed",
            **search_warnings,
            "submitted_query": submitted,
            "effective_query": effective_query,
            # The disclosure helper adds this only when NCBI wrote one; here
            # the key is always present and null says it wrote none.
            "executed_query": search_warnings.get("executed_query"),
            "warnings": warnings,
            "suggested_queries": suggestions,
            "possible_overconstraint": zero or bool(quoted_not_found),
        }

    def _fetch_abstracts(self, pmid_list: list[str]) -> Dict[str, str]:
        """Best-effort abstract fetch via efetch XML for a list of PMIDs."""
        pmids = [str(p).strip() for p in (pmid_list or []) if str(p).strip()]
        if not pmids:
            return {}

        api_key = self.default_api_key
        base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
        url = f"{base}/efetch.fcgi"

        # Batch efetch; keep payload bounded.
        self._enforce_rate_limit(api_key)
        params: Dict[str, Any] = {
            "db": "pubmed",
            "id": ",".join(pmids[:200]),
            "retmode": "xml",
        }
        if api_key:
            params["api_key"] = api_key

        resp = request_with_retry(
            self.session,
            "GET",
            url,
            params=params,
            timeout=self.timeout,
            max_attempts=3,
        )
        if resp.status_code != 200:
            return {}

        try:
            root = ET.fromstring(resp.text)
        except ET.ParseError:
            return {}

        abstracts: Dict[str, str] = {}
        for pubmed_article in root.findall(".//PubmedArticle"):
            pmid_el = pubmed_article.find(".//MedlineCitation/PMID")
            pmid = (pmid_el.text or "").strip() if pmid_el is not None else ""
            if not pmid:
                continue
            parts: list[str] = []
            for at in pubmed_article.findall(
                ".//MedlineCitation/Article/Abstract/AbstractText"
            ):
                # PubMed AbstractText often contains inline tags (e.g. <i/>).
                # Using itertext() avoids truncating at the first child element.
                text = " ".join("".join(at.itertext()).split())
                if text:
                    parts.append(text)
            if parts:
                abstracts[pmid] = "\n".join(parts)
        return abstracts

    def run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        PubMed E-utilities need special handling for direct endpoint URLs.
        Enforces NCBI rate limits to prevent API errors.
        """
        url = None
        try:
            # Enforce rate limiting before making request
            api_key = self.default_api_key
            self._enforce_rate_limit(api_key)

            endpoint = self.tool_config["fields"]["endpoint"]
            params = self._build_params(arguments)

            response = request_with_retry(
                self.session,
                "GET",
                endpoint,
                params=params,
                timeout=self.timeout,
                max_attempts=3,
            )

            if response.status_code != 200:
                return {
                    "status": "error",
                    "error": "PubMed API error",
                    "url": redact_url_secrets(response.url),
                    "status_code": response.status_code,
                    "detail": redact_url_secrets((response.text or "")[:500]),
                }

            # Try JSON first (elink, esearch)
            try:
                data = response.json()

                # Check for API errors in response
                if "ERROR" in data:
                    error_msg = data.get("ERROR", "Unknown API error")
                    return hoist_error(
                        f"NCBI API error: {error_msg[:200]}",
                        url=redact_url_secrets(response.url),
                    )

                # For esearch responses, extract ID list and fetch summaries
                if "esearchresult" in data:
                    esearch_result = data.get("esearchresult", {})

                    # NCBI reports a failed search INSIDE esearchresult, as
                    # {"ERROR": "..."} with no count, idlist or querytranslation
                    # beside it. The top-level "ERROR" check above never sees it,
                    # so `count` read as its default and an empty term, or any
                    # other server-side failure, came back as an ordinary
                    # `total: 0` search. Recorded live on 2026-12-02:
                    #   {"esearchresult": {"ERROR": "Empty term and query_key -
                    #    nothing todo"}}  ->  status success, data [], total 0.
                    upstream_error = (
                        esearch_result.get("ERROR")
                        if isinstance(esearch_result, dict)
                        else None
                    )
                    if isinstance(upstream_error, str) and upstream_error.strip():
                        return hoist_error(
                            f"NCBI API error: {upstream_error.strip()[:200]}",
                            url=redact_url_secrets(response.url),
                        )
                    id_list = esearch_result.get("idlist", [])

                    # If this is a search request (has 'query' in arguments),
                    # fetch article summaries and return the standard envelope.
                    if "query" in arguments:
                        # NCBI reports quoted phrases it could not match; that
                        # report must reach the caller or the answer looks like
                        # it came from the query they actually submitted.
                        search_warnings = self._search_warning_metadata(esearch_result)

                        # A search that matched nothing must still return the
                        # same {status, data, metadata} envelope as a search
                        # that matched — otherwise zero-hit queries fall through
                        # to the bare-id-list path below and consumers that read
                        # result["status"] hit a KeyError.
                        if not id_list:
                            return {
                                "status": "success",
                                "data": [],
                                "metadata": self._article_search_metadata(
                                    arguments,
                                    params.get("term"),
                                    esearch_result,
                                    search_warnings,
                                    count=0,
                                    total=int(esearch_result.get("count", 0)),
                                ),
                            }

                        summary_result = self._fetch_summaries(id_list)

                        if summary_result["status"] == "error":
                            # Preserve stable return type: always return a list of
                            # article-shaped objects. If summaries fail entirely,
                            # return minimal stubs with PMID + URL so downstream
                            # agents can still act on the result.
                            import logging

                            _logger = logging.getLogger(__name__)
                            _logger.warning(
                                f"Failed to fetch article summaries: "
                                f"{summary_result.get('error')}"
                            )
                            limit = arguments.get("limit")
                            try:
                                limit = int(limit) if limit is not None else None
                            except (TypeError, ValueError):
                                limit = None

                            stub_items = [
                                {
                                    "pmid": str(pmid),
                                    "title": None,
                                    "authors": [],
                                    "journal": None,
                                    "pub_date": None,
                                    "pub_year": None,
                                    "doi": None,
                                    "pmcid": None,
                                    "article_type": None,
                                    "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                                    "partial": True,
                                    "warning": summary_result.get(
                                        "error", "Failed to fetch summaries"
                                    ),
                                }
                                for pmid in id_list
                            ]
                            return stub_items[:limit] if limit else stub_items

                        articles = summary_result["data"]
                        warning = summary_result.get("warning")
                        if warning:
                            for a in articles:
                                if isinstance(a, dict):
                                    a["partial"] = True
                                    a["warning"] = warning

                        include_abstract = bool(
                            arguments.get("include_abstract", False)
                        )
                        if include_abstract and articles:
                            pmids = [
                                str(a.get("pmid")).strip()
                                for a in articles
                                if isinstance(a, dict) and a.get("pmid")
                            ]
                            abstract_map = self._fetch_abstracts(pmids)
                            if abstract_map:
                                for a in articles:
                                    if not isinstance(a, dict):
                                        continue
                                    pmid = str(a.get("pmid") or "").strip()
                                    if pmid and abstract_map.get(pmid):
                                        a["abstract"] = abstract_map.get(pmid)
                                        a["abstract_source"] = "PubMed"
                            else:
                                for a in articles:
                                    if isinstance(a, dict) and "abstract" not in a:
                                        a["abstract"] = None
                                        a["abstract_source"] = None

                        return {
                            "status": "success",
                            "data": articles,
                            "metadata": self._article_search_metadata(
                                arguments,
                                params.get("term"),
                                esearch_result,
                                search_warnings,
                                count=len(articles),
                                total=int(esearch_result.get("count", len(articles))),
                            ),
                        }

                    # Return just IDs for non-search requests (as list)
                    return id_list

                # For elink responses with LinkOut URLs (llinks command)
                if "linksets" in data:
                    linksets = data.get("linksets", [])
                    # Check for empty linksets with errors
                    if not linksets or (linksets and len(linksets) == 0):
                        return {
                            "status": "success",
                            "data": [],
                            "count": 0,
                            "url": redact_url_secrets(response.url),
                        }

                    if linksets and len(linksets) > 0:
                        linkset = linksets[0]
                        # Extract linked IDs
                        if "linksetdbs" in linkset:
                            linksetdbs = linkset.get("linksetdbs", [])
                            if linksetdbs and len(linksetdbs) > 0:
                                links = linksetdbs[0].get("links", [])
                                try:
                                    limit = (
                                        int(arguments.get("limit"))
                                        if arguments.get("limit") is not None
                                        else None
                                    )
                                except (TypeError, ValueError):
                                    limit = None
                                if limit is not None:
                                    links = links[:limit]

                                # Enrich with article metadata
                                pmids = [
                                    str(lk["id"] if isinstance(lk, dict) else lk)
                                    for lk in links
                                ]
                                scores = {
                                    str(lk["id"]): lk.get("score")
                                    for lk in links
                                    if isinstance(lk, dict)
                                }
                                summary = self._fetch_summaries(pmids)
                                if summary.get("status") == "success" and summary.get(
                                    "data"
                                ):
                                    for item in summary["data"]:
                                        score = (
                                            scores.get(str(item.get("pmid", "")))
                                            if isinstance(item, dict)
                                            else None
                                        )
                                        if score is not None:
                                            item["relevance_score"] = score
                                    links = summary["data"]
                                return {
                                    "status": "success",
                                    "data": links,
                                    "count": len(links),
                                    "url": redact_url_secrets(response.url),
                                }
                        # Extract LinkOut URLs (idurllist)
                        elif "idurllist" in linkset:
                            return {
                                "status": "success",
                                "data": linkset.get("idurllist", {}),
                                "url": redact_url_secrets(response.url),
                            }
                        else:
                            # Linkset exists but no linksetdbs or idurllist = no results
                            return {
                                "status": "success",
                                "data": [],
                                "count": 0,
                                "url": redact_url_secrets(response.url),
                            }

                # For elink responses with LinkOut URLs (llinks returns direct idurllist)
                if "idurllist" in data:
                    return {
                        "status": "success",
                        "data": data.get("idurllist", []),
                        "url": redact_url_secrets(response.url),
                    }

                return {
                    "status": "success",
                    "data": data,
                    "url": redact_url_secrets(response.url),
                }
            except Exception:
                # For XML responses (efetch), parse into structured data
                return self._parse_efetch_xml(response)

        except Exception as e:
            return {
                "status": "error",
                "error": redact_url_secrets(f"PubMed API error: {str(e)}"),
                "url": url,
            }
