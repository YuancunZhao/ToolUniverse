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
| `dataset` | the dataset actually sent, including when it came from this tool's default (`gnomad_r3`). An empty or whitespace-only `dataset` means "not supplied" and resolves to that default. |
| `reference_genome` | **a property of the request**: the assembly the dataset binds the lookup to. `null` for a dataset that is not recognised. It is never read off a coordinate and never falls back to GRCh38. |
| `dataset_release` | `"4.1"` for `gnomad_r4` only — the one release pinned independently of this tool (see [the all-sites allele number doc](gnomad_all_sites_allele_number.md)). `null` for every other dataset, including `gnomad_r4_non_ukb`. Never inferred from how the id is spelled. |

`reference_genome` says which assembly was *asked*, not which assembly the
returned data is in. On success the record's own `reference_genome` field, and
the provenance on the frequency receipts, still describe the data.

## Which assembly a dataset binds the lookup to

| dataset | `query.reference_genome` | `query.dataset_release` |
|---|---|---|
| `gnomad_r4`, `gnomad_r4_non_ukb` | GRCh38 | `"4.1"` for `gnomad_r4`, `null` for `gnomad_r4_non_ukb` |
| `gnomad_r3`, `gnomad_r3_non_ukb` | GRCh38 | `null` |
| `gnomad_r2_1`, `gnomad_r2_1_non_ukb`, `gnomad_r2_1_controls` | GRCh37 | `null` |
| `exac` | GRCh37 | `null` |
| `gnomad_sv_r4` | GRCh38 | `null` |
| `gnomad_sv_r2_1`, `gnomad_sv_r2_1_controls` | GRCh37 | `null` |
| `gnomad_r4_mito`, `gnomad_r3_mito`, `gnomad_r4_non_ukb_mito` | GRCh38 | `null` |
| anything else | `null` | `null` |

An unrecognised dataset does not produce a guessed assembly. It produces
`null` and an `invalid_dataset` error (below).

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

Three failures of the **caller** are now named instead of passing for upstream
trouble. All three are `retryable: false`:

| `error_code` | was | when |
|---|---|---|
| `invalid_variant_id` | `graphql_error` | gnomAD answers `Invalid variant ID`; or no id was supplied at all, in which case nothing is sent |
| `invalid_dataset` | `upstream_unavailable`, `retryable: true` | the dataset is not a gnomAD dataset id. gnomAD serves this as HTTP 500 with a `$dataset` enum-coercion message in the body |
| `variant_mismatch` | `success` | gnomAD answered about a different variant: the record's chrom/pos/ref/alt do not equal the request. `data` is `null` and `detail` names both variants, so no number can be read as the requested variant's |

Build is never guessed from a coordinate. An id that is valid in one assembly
and looked up in the other is gnomAD's `not_found`, with the `query` block
saying which assembly was asked.

## Normalisation

Only two things are normalised, and neither changes what a well-formed request
does:

- `variant_id` and `dataset` are whitespace-stripped. ` 19-44908822-C-T ` and
  `" gnomad_r4 "` work; previously they were `Invalid variant ID` and an
  HTTP 500.
- An empty or whitespace-only `dataset` means the default. Previously it was
  an HTTP 500.

Validity is decided by gnomAD, not by a list kept here. A dataset or id form
gnomAD accepts later is not refused by this tool. gnomAD's parser is lenient
about spelling — `chr19-44908822-C-T`, `19-44908822-c-t`,
`19_44908822_C_T`, `019-44908822-C-T` and `19-044908822-C-T` all resolve to
`19-44908822-C-T` — and the lenient comparison is used only to decide whether
a returned record is the requested variant.

A dataset that differs only in case (`GNOMAD_R4`) is **not** corrected: it is
sent as given and reported as `invalid_dataset`.

## What is not changed

- No input parameter was added. The default dataset is still `gnomad_r3`.
- No previously working input changes outcome.
- Only `gnomad_get_variant` opts in (its catalog entry sets
  `fields.request_provenance: "variant_dataset"`). Every other gnomAD tool
  returns exactly what it did.
- The tool's `type` is unchanged, so the generated wrapper's signature does
  not change.

## One open cost: an invalid dataset still pays the shared retries

gnomAD serves a caller error as HTTP 500, and the shared gnomAD client retries
a 500. An `invalid_dataset` therefore costs three attempts before it is
reported, and the `retry` block on the response says so. The retry policy is
shared by other gnomAD tools and was left alone here; not retrying a 500 whose
body carries a GraphQL variable-coercion error is a change to make in that
shared client, for every caller at once.

## Where this is tested

`tests/unit/test_gnomad_get_variant_request_provenance.py` covers the block on
success and on each failure, the same id missed in `gnomad_r2_1` and in
`gnomad_r4`, the three caller errors, normalisation, and that tools which do
not opt in are untouched. The measured answers above are recorded replies, not
test dependencies.
