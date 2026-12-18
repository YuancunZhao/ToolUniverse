Verbatim responses of
`https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=pubmed&retmode=json&retmax=3&term=...`,
each recorded on 2026-12-02 with HTTP 200. `count` and `idlist` are what the
index held that day and will drift; the tests read only `querytranslation`,
`warninglist`, `errorlist` and `ERROR`, which are what NCBI decided about the
query.

| file | term submitted | count | what NCBI did |
|---|---|---|---|
| `esearch_kmt2d_and_kabuki_hit.json` | `KMT2D AND Kabuki` | 342 | ran as asked |
| `esearch_valid_zero_nonkmt2d.json` | `aspirin[Title] AND kabuki[Title] AND telomere[Title] AND caffeine[Title] AND insulin[Title]` | 0 | ran as asked, nothing matched |
| `esearch_kmt2d_16342_zero.json` | `KMT2D 16342` | 0 | ran as asked, nothing matched |
| `esearch_kabuki_long_query_zero.json` | `Kabuki syndrome KMT2D Chinese cohort mutation spectrum` | 0 | ran as asked, nothing matched |
| `esearch_dropped_term_hits_remain.json` | `zzqxv nonsense term` | 638 | dropped `zzqxv`, answered `nonsense term` |
| `esearch_unknown_field_ignored.json` | `p53[NotARealField]` | 133681 | ignored the field tag, with `fieldsnotfound: []` |
| `esearch_unmatched_quote_ignored.json` | `BRCA1" AND p53` | 2245 | ignored the quote, reported only in `outputmessages` |
| `esearch_error_empty_term.json` | (empty) | none | error, `Empty term and query_key - nothing todo` |
| `esearch_error_invalid_db.json` | `p53`, `db=no_such_db` | none | error, `Invalid db name specified: no_such_db` |

Every zero-hit row shows `warninglist.outputmessages: ["No items found."]` with
`errorlist: null`, which is why that message alone must not be read as an
altered query. `esearch_dropped_term_hits_remain` is the misleading case:
`errorlist.phrasesnotfound` names the dropped term while hits remain, and
`querytranslation` no longer contains it. The unknown-field and unmatched-quote
rows are altered too, but NCBI reports the first with an empty `fieldsnotfound`
and the second only in `outputmessages`, so `querytranslation` is the one field
that shows either change.

The two error rows carry an `ERROR` key inside `esearchresult` and no `count`,
`idlist` or `querytranslation` at all. At commit 9b838151, `PubMed_search_articles`
read `ERROR` only at the top level of the response, where NCBI never puts it, so
it read `count` as its default and answered these as an ordinary empty search.

Not recorded as a fixture: `BRCA1 AND (` returned count 26379 with
`warninglist.outputmessages: ["AND", "("]` and `errorlist: null`. NCBI dropped
the stray operator and answered `BRCA1` alone, and nothing but `outputmessages`
says so.
