# Full-Text & Supplementary Retrieval Strategy

Use the full text when an abstract omits sample sizes, assay parameters, negative results, or other details needed for verification.

**Contract**: a table with no readable rows, an inaccessible file, or an absent cross-reference is a property of the copy you retrieved, not evidence that the finding does not exist.

## First: read the query PubMed actually ran

PubMed can expand untagged search terms through Automatic Term Mapping. It may also drop unmatched terms or ignore unknown field tags. `PubMed_search_articles` preserves the text you submitted in `metadata.query` and, whenever NCBI supplies a nonblank `querytranslation`, puts the query PubMed really ran in `metadata.executed_query`.

```python
r = PubMed_search_articles(query="aspirin[Title] AND kabuki[Title] AND telomere[Title] AND caffeine[Title] AND insulin[Title]", limit=5)
# The recorded response had total: 0 and all five title constraints in executed_query.
```

- For an empty result, compare `executed_query` with `metadata.query` to see the constraints PubMed actually applied.
- If PubMed dropped a term, `metadata.query_not_executed_as_submitted` is `true` and `metadata.warning` names it.
- A failed search returns `status: error` with PubMed's reason. Never read that as `total: 0`.
- `total: 0` means "this query matched nothing". Retry with fewer concepts, explicit `OR`, or Europe PMC before writing "no studies exist".

## Tier 1: one-call snippets (fastest)

```python
EuropePMC_search_articles(
    query="...",
    limit=30,
    require_has_ft=True,
    extract_terms_from_fulltext=["sample size", "randomized", "adverse event"],
)
```

Hits where snippet extraction succeeds gain `fulltext_snippets`, `fulltext_snippets_count`, `fulltext_snippets_source`, and `fulltext_snippets_retrieval_trace`. Good for checking a handful of terms across many OA papers. It covers OA full text only and returns no sections, tables or supplements.

An upstream failure (such as HTTP 503) or malformed search body returns top-level `status: "error"` with `retryable` (and `status_code`/`reason` when HTTP failed) and no `data` list — never a manufactured publication row. Only `status: "success"` with `data: []` and `metadata.total_results: 0` is a genuine empty search.

## Tier 2: structured full text (evidence you will quote)

```python
EuropePMC_get_full_text(pmcid="PMC10220040")
```

The default returns title, sections, figure captions, table captions and references (`max_section_chars` truncates long sections with a marker). Tables and figures keep their `id`, `label` and caption, which is how you learn what can be read.

### Reading one table

```python
EuropePMC_get_full_text(pmcid="PMC10220040", table_id="Tab3", row_limit=50)
```

- `table_id` accepts the id (`Tab3`, `T1`) or a label (`Table 3`) when it is unique. An unknown id returns `status: error` plus `available_tables`, a list of `(id, label, kind)`.
- `row_offset` counts body rows from 0, `row_limit` defaults to 100 (max 500), and `next_row_offset` is `null` on the last page. Row numbers in the output count from 1 and stay fixed across pages.
- Headers, footnotes, spans and `max_cell_chars` truncation are reported alongside the rows. Empty first-column cells on continuation rows are preserved, so values do not shift left.
- `kind: "table"` means real `<table>` markup. `kind` `graphic`, `media` or `link` means the table is published only as an image or file: there are no rows to read from the XML, and that is not a table with no data. The result carries the table's locator, and `warning` says where the file is.

### Reading the supplement manifest

```python
EuropePMC_get_full_text(pmcid="PMC10220040", include_supplements=True)
```

`data.supplementary_materials[]` describes every file the article XML declares:

- `label`, `caption`, `media_type`, `id`
- `href` (the upstream file name from `<media>`/`<graphic>`) and `link_kind`
- `file_url`, when upstream gives a direct URL `download_file` can fetch
- `archive_url` + `archive_member`, when upstream gives only a file name: Europe PMC's archive of the article's files, plus the member name inside it
- `cited_as` and `citation_count`: the body `<xref>` labels bound to this file, in first-use order

The manifest reads the XML and fetches nothing. Verify the member by listing the downloaded archive. The `cited_as` field is empty for a file no `<xref>` points at. PMC10220040 names "Supplementary Table 14" once in prose without an `<xref>`, so no file reference for it exists in the XML - do not report that table's contents from the article alone.

## Tier 3: fetch the locator or use transport-agnostic fallbacks

Do not assume the client harness provides a literal local `Read` tool or can access files written on the MCP server's filesystem (such as server-side `/tmp/...` paths or `_full_result_file`). Choose the retrieval path that matches your active transport:

1. **Bounded retrieval & pagination first (works on every transport)**:
   - Keep responses under transport caps with `max_section_chars`, `limit`, `extract_terms_from_fulltext`, and `EuropePMC_get_fulltext_snippets`.
   - Page through structured XML tables with `table_id`, `row_offset`, and `row_limit` (follow `next_row_offset` until `null`) rather than fetching an unpaginated dump.
2. **Direct URI / provider fallbacks when server paths are not locally readable**:
   - When the manifest exposes a direct HTTPS `file_url`, pass that HTTPS URI directly to `convert_to_markdown(uri=file_url)` (no shared filesystem needed).
   - Otherwise use provider/source fallbacks: `EuropePMC_get_fulltext_snippets`, `SemanticScholar_get_pdf_snippets`, `ArXiv_get_pdf_snippets`, or the publisher DOI page via `get_webpage_text_from_url`.
3. **Co-located local download (only when the client and tool runtime share a writable workspace)**:
   ```python
   download_file(url=archive_url, output_path="<writable-dir>/PMC10220040.zip", timeout=120)
   ```
   `timeout` is bounded (1-300 seconds, default 30). For an archive, list members before extracting (e.g., `zipfile` or `unzip -l`), select `archive_member`, and parse it with a format-appropriate reader (`convert_to_markdown` for PDF/DOCX/XLSX or a structured parser for CSV/TSV).

An HTTP error, timeout, unreachable host, HTML challenge body, archive missing the named member, or a transport that cannot open a downloaded archive means this route did not retrieve the file. Preserve the article manifest and provenance, record an **explicit evidence gap** (the locator, exact failure or transport limit, and which table/supplement remains unverified), and try the publisher page via the DOI if available. If the publisher requires institutional access, record that limit.

Other full-text routes:

- `EuropePMC_get_fulltext(pmcid="PMC1234567")` returns the article as extracted plain text (the raw XML/HTML with `output_format="raw"`), from the first of four sources that answers, with a `retrieval_trace` of every route tried. `article_id` identifies an article only beside `source_db`; on its own the call is an error.
- `EuropePMC_get_fulltext_snippets(pmcid="PMC1234567", terms=["..."])` returns bounded snippets plus the source that served them.
- `SemanticScholar_get_pdf_snippets(open_access_pdf_url="...", terms=["..."])` and `ArXiv_get_pdf_snippets(arxiv_id="...", terms=["..."])` cover OA PDFs and preprints.

## Choosing a route

| Need | Start | Fallback |
|------|-------|----------|
| Is there literature at all? | `PubMed_search_articles`, read `executed_query` | `EuropePMC_search_articles` (relevance-ranked, full text) |
| Sample size, methods, protocol | Tier 1 snippets | `EuropePMC_get_full_text` section text |
| A specific table's values | `table_id` on `EuropePMC_get_full_text` | `download_file(file_url or archive_url)` then convert |
| A supplementary table | `include_supplements=True` | download the archive, list members, open the member |
| Not in PMC (preprint/OA PDF) | `SemanticScholar_get_pdf_snippets` / `ArXiv_get_pdf_snippets` | abstract only; record the limit |

## Best practices

- Quote the section or table that carries the claim, and state when you could not open it.
- A table published as an image or file has no XML rows; fetch and convert it instead of reporting "no data".
- Do not infer a supplement's contents from its label or from the manifest alone.
- Keep provenance when the evidence will be cited. A successful `EuropePMC_get_full_text` read carries `metadata.source` and `metadata.format`; `metadata.xml_sha256` is reported on table and supplement reads only, so a plain section read has no content hash to quote. `retrieval_trace` is a top-level key of `EuropePMC_get_fulltext` and `EuropePMC_get_fulltext_snippets` whenever they fetched, and of a `EuropePMC_get_full_text` call only when it failed after fetching.
- Never claim absence from a zero result, an unfetched file, or a missing `<xref>`.
