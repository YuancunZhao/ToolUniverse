# gnomAD variant lookups carry their own request (`gnomad_get_variant`)

A gnomAD variant id is build-bound. `13-20189546-AC-A` is a GRCh38 id and
`13-20763685-AC-A` is the same allele's GRCh37 id, so the same lookup made in
two datasets is two different questions and "not found" means something
different in each. A receipt that names neither the dataset nor the assembly it
was asked in lets a caller read a miss in `gnomad_r2_1` (GRCh37) as absence
from GRCh38.

`gnomad_get_variant` therefore discloses the request on **every** receipt,
success and failure, after normalisation. The rest of the envelope — `status`,
`data`, the upstream error codes — is unchanged, and the tool's defaults are
unchanged.

## The `query` block

Top level, beside `status` and `data`:

```json
"query": {
  "variant_id": "13-20189546-AC-A",
  "dataset": "gnomad_r2_1",
  "reference_genome": "GRCh37",
  "dataset_release": null
}
```

| key | what it is |
|---|---|
| `variant_id` | the id as sent, whitespace-stripped. `null` only when none was supplied. |
| `dataset` | the dataset actually sent, including when it came from this tool's default (`gnomad_r3`). Omitting `dataset`, or passing `null`, means the default. An empty or whitespace-only string is refused (see [Normalisation](#normalisation)). |
| `reference_genome` | **a property of the request**: the assembly the dataset binds the lookup to. Stated only for a dataset id gnomAD is known to serve, spelled exactly; `null` for any other id. It is never read off a coordinate, never inferred from a family prefix, and never falls back to GRCh38. |
| `dataset_release` | always `null`. No exact release is asserted for this lookup (below). Never inferred from how the id is spelled. |

`reference_genome` says which assembly was *asked*, not which assembly the
returned data is in.

### No exact release is asserted

The `gnomad_r4` that the browser API serves is a rolling dataset, not the
frozen v4.1 release, so this module states no release for a lookup made
against it. `"4.1"` is pinned in two other places, where it is established by
the official all-sites files, and both are unchanged by this tool:

- the AF/FAF frequency receipts stored by `gnomad_get_variant_populations`;
- the allele-number receipts of
  [`gnomad_get_site_allele_number`](gnomad_all_sites_allele_number.md).

A reader who needs a release-pinned statement about a locus must take it from
one of those receipts, not from this tool's `query.dataset_release`.

## Which assembly a dataset binds the lookup to

The list below is gnomAD's `DatasetId` enum as the API served it on
2026-12-07, and the same list this tool's catalog entry gives as allowed
values. A test holds the two together.

| dataset id | `query.reference_genome` |
|---|---|
| `gnomad_r4`, `gnomad_r4_non_ukb` | GRCh38 |
| `gnomad_r3`, `gnomad_r3_controls_and_biobanks`, `gnomad_r3_non_cancer`, `gnomad_r3_non_neuro`, `gnomad_r3_non_topmed`, `gnomad_r3_non_v2` | GRCh38 |
| `gnomad_r2_1`, `gnomad_r2_1_controls`, `gnomad_r2_1_non_neuro`, `gnomad_r2_1_non_cancer`, `gnomad_r2_1_non_topmed` | GRCh37 |
| `exac` | GRCh37 |
| anything else | `null` |

"Anything else" is anything not on the list exactly as spelled: a typo
(`gnomad_r4_typo`), another case (`GNOMAD_R4`), or an id that belongs to a
neighbouring family (`gnomad_sv_r4`, `gnomad_r4_mito`). Such an id is sent as
given — gnomAD remains the authority on what is valid — and if gnomAD rejects
it, the receipt is `invalid_dataset` with `reference_genome: null`. If gnomAD
accepts it, because it is a dataset released since the list was recorded, the
receipt is a success with `reference_genome: null` on both `query` and `data`:
this module states no assembly for a dataset it does not know.

The same rule applies to the assembly echoed on `data`. It is the assembly
gnomAD itself states when the record carries one, else the assembly bound to a
known dataset id, else `null`. This tool's query does not ask gnomAD for the
record's own `reference_genome`, so in practice that is the known dataset's
assembly — and for an unknown dataset, `null` rather than a guess.

The other gnomAD tools keep their earlier disclosure, which falls back to
GRCh38 for a dataset it does not recognise. Withdrawing that fallback is part
of what this tool opts into.

## Measured: the same id in two datasets

Public gnomAD API, 2026-12-07:

| `variant_id` | `dataset` | `query.reference_genome` | answer |
|---|---|---|---|
| `13-20189546-AC-A` | `gnomad_r4` | GRCh38 | found |
| `13-20189546-AC-A` | `gnomad_r2_1` | GRCh37 | `not_found` |
| `13-20763685-AC-A` | `gnomad_r4` | GRCh38 | `not_found` |
| `13-20763685-AC-A` | `gnomad_r2_1` | GRCh37 | found |

The two misses have byte-identical upstream bodies. Only the `query` block
tells a reader that one is a GRCh38 miss and the other a GRCh37 miss.

## Failures

The upstream outcomes keep their meaning and their `error_code`:
`not_found` (gnomAD's own `Variant not found`), `empty_response`,
`rate_limited`, `transport_error`, `upstream_unavailable`, `http_error`,
`invalid_response`, `graphql_error`, `internal_error`. None of these becomes
another, and a not-found is still not an empty answer.

Three failures of the **caller** are named instead of passing for upstream
trouble. All three are `retryable: false`:

| `error_code` | was | when |
|---|---|---|
| `invalid_variant_id` | `graphql_error` | gnomAD answers `Invalid variant ID`; or no id was supplied at all, in which case nothing is sent |
| `invalid_dataset` | `upstream_unavailable`, `retryable: true` | the dataset is not a gnomAD dataset id — gnomAD rejects it, which it serves as HTTP 500 with a `$dataset` enum-coercion message in the body — or it was given as an empty string, which is refused here without a request |
| `variant_mismatch` | `success` | gnomAD answered about a different variant: the record's chrom/pos/ref/alt do not equal the request. `data` is `null` and `detail` names both variants, so no number can be read as the requested variant's |

Four ways a lookup can fail to produce numbers stay four different codes,
because each has a different remedy: `invalid_variant_id` (fix the id),
`invalid_dataset` (fix or omit the dataset), `transport_error` (retry) and
`not_found` (a fact about the assembly named in `query.reference_genome`).

Build is never guessed from a coordinate. An id that is valid in one assembly
and looked up in the other is gnomAD's `not_found`, with the `query` block
saying which assembly was asked.

## Normalisation

- `variant_id` and `dataset` are whitespace-stripped. ` 19-44908822-C-T ` and
  `" gnomad_r4 "` work; previously they were `Invalid variant ID` and an
  HTTP 500.
- A `dataset` that is omitted, or `null`, is the tool's default (`gnomad_r3`).
- A `dataset` that is given as an empty or whitespace-only string is refused
  as `invalid_dataset`, and nothing is sent. Previously it was sent as an
  empty string and came back as an HTTP 500 reported as a retryable outage.
  A caller who wrote `dataset=""` did not ask for the default, so the default
  is not substituted silently.

Nothing else is rewritten. Validity is decided by gnomAD, not by a list kept
here: every non-blank dataset id is sent as given, so a dataset gnomAD accepts
later is not refused by this tool. gnomAD's parser is lenient about spelling —
`chr19-44908822-C-T`, `19-44908822-c-t`, `19_44908822_C_T`, `019-44908822-C-T`
and `19-044908822-C-T` all resolve to `19-44908822-C-T` — and the lenient
comparison is used only to decide whether a returned record is the requested
variant.

A dataset that differs only in case (`GNOMAD_R4`) is **not** corrected: it is
sent as given and reported as `invalid_dataset`.

## What is not changed

- No input parameter was added. The default dataset is still `gnomad_r3`.
- No previously working input changes outcome.
- Only `gnomad_get_variant` opts in (its catalog entry sets
  `fields.request_provenance: "variant_dataset"`). Every other gnomAD tool
  returns exactly what it did, including the GRCh38 fallback in its
  dataset disclosure and the `"4.1"` pin on its frequency receipts.
- The upstream GraphQL query is unchanged, and so is the record it returns.
- The tool's `type` is unchanged, so the generated wrapper's signature does
  not change.

## One open cost: an invalid dataset still pays the shared retries

gnomAD serves a caller error as HTTP 500, and the shared gnomAD client retries
a 500. An `invalid_dataset` that gnomAD detects therefore costs three attempts
before it is reported, and the `retry` block on the response says so. A blank
`dataset` costs none, because it is refused before anything is sent. The retry
policy is shared by other gnomAD tools and was left alone here; not retrying a
500 whose body carries a GraphQL variable-coercion error is a change to make in
that shared client, for every caller at once.

## Where this is tested

`tests/unit/test_gnomad_get_variant_request_provenance.py` covers the block on
success and on each failure, the same id missed in `gnomad_r2_1` and in
`gnomad_r4`, the known-id list against the catalog, that no release is asserted
while the frequency and allele-number receipts keep theirs, the assembly rule
on `query` and on `data`, the three caller errors, the blank `dataset`, and
that tools which do not opt in are untouched. The measured answers above are
recorded replies, not test dependencies.
