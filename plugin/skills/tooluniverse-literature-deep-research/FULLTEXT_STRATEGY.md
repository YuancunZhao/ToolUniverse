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

## Tier 3: fetch the locator and inspect it

```python
download_file(url=archive_url, output_path="/tmp/PMC10220040.zip", timeout=120)
```

`timeout` is bounded (1-300 seconds, default 30). For an archive, list members before extracting (`unzip -l`, or Python `zipfile`), take `archive_member`, then open the extracted file with the reader its type needs: `convert_to_markdown(uri="file:///tmp/41525_2023_353_MOESM1_ESM.pdf")` for a PDF or DOCX, a plain read for text or CSV. A `file_url` is usually a PDF and can be downloaded directly.

An HTTP error, an HTML challenge body, or an archive without the named member means this route did not get the file. Record the exact failure and try the publisher page via the DOI. If the publisher requires institutional access, record that limit.

Other full-text routes:

- `EuropePMC_get_fulltext(article_id="PMC1234567")` returns raw XML with deterministic fallbacks and a `retrieval_trace`.
- `EuropePMC_get_fulltext_snippets(article_id="PMC1234567", terms=["..."])` returns bounded snippets plus the source that served them.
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
- Keep provenance (`metadata.source`, `retrieval_trace`, `xml_sha256`) when the evidence will be cited.
- Never claim absence from a zero result, an unfetched file, or a missing `<xref>`.
