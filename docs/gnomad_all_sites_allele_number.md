# gnomAD v4.1 all-sites allele numbers (`gnomad_get_site_allele_number`)

An ACMG frequency criterion (BA1, BS1, PM2) asks how often an allele occurs in
gnomAD. Its denominator is how many alleles gnomAD could have called at that
locus at all. gnomAD v4.1 publishes that denominator for every called site:

> "we have calculated allele number across all callable sites in the gnomAD
> exomes and genomes" ... "for any loci absent from these files, zero gnomAD
> samples had any kind of genotype call" ... "we do not display this
> information on the browser"
> — <https://gnomad.broadinstitute.org/news/2024-04-gnomad-v4-1/> (2024-04-19)

This tool reads those files from an opt-in local copy and reports, per callset
and separately for exomes and genomes, whether the locus was callable, with a
receipt that binds variant, release, assembly and callset exactly.

## What no remote route can do

| route | what it proves | what it cannot prove |
|---|---|---|
| browser GraphQL `variant { exome { an } genome { an } }` | AN at a **variant's** locus, for the callsets that carry the variant | anything about a non-variant locus; the browser does not display all-sites AN |
| remote `tabix` on the per-chromosome sites or joint VCF (`.tbi` published) | AN at **variant sites** (`AN_joint`, `AN`) | anything about a locus with no variant record |
| all-sites TSV `gnomad.{exomes,genomes}.v4.1.allele_number_all_sites.tsv.bgz` | AN at **every** called site | a per-call remote lookup: no `.tbi` is published (checked 2026-11-30 and 2026-12-01), and the files are 1,149,738,480 B and 12,012,641,029 B |

So there is no bounded upstream route for an arbitrary locus, and this tool
does not download anything per call. A per-deployment prepared copy is the
supported input. If a bounded upstream route is ever proven, record the exact
commands and the verified release before adding it as an equivalent source.

## Setup (once per deployment)

```bash
# 1. Download the official objects.
BASE=https://storage.googleapis.com/gcp-public-data--gnomad/release/4.1/tsv
DL=/path/to/downloads
curl -fL --retry 5 -o "$DL/gnomad.exomes.v4.1.allele_number_all_sites.tsv.bgz" \
    "$BASE/exomes/gnomad.exomes.v4.1.allele_number_all_sites.tsv.bgz"
curl -fL --retry 5 -o "$DL/gnomad.genomes.v4.1.allele_number_all_sites.tsv.bgz" \
    "$BASE/genomes/gnomad.genomes.v4.1.allele_number_all_sites.tsv.bgz"

# 2. Index them (stdlib only; streams each file once and hashes it).
OUT=/path/to/gnomad-all-sites
python scripts/gnomad_prepare_all_sites_index.py --callset exome \
    --file "$DL/gnomad.exomes.v4.1.allele_number_all_sites.tsv.bgz" --out-dir "$OUT"
python scripts/gnomad_prepare_all_sites_index.py --callset genome \
    --file "$DL/gnomad.genomes.v4.1.allele_number_all_sites.tsv.bgz" --out-dir "$OUT"

# 3. Opt in.
export TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR="$OUT"
```

The preparation writes `<file>.tui.tsv` (one checkpoint per BGZF block: the
first data row that starts in it, with its chromosome, position and virtual
offset) and `manifest.json`. A locus lookup is then a seek plus one or two
64 KiB blocks. The manifest is `kind: "official"` only when the file's size and
MD5 equal the public listing's (`ee71ce1ccfa5c1d9dd86e1ee1b1d11e2` exomes,
`7101516dd79d48d10c28fa548b22884a` genomes); anything else needs `--fixture`
and is labelled `kind: "fixture"` on every receipt, so it can never pass for
the real data.

Before the first lookup of each callset the tool checks: the manifest's
provider, release, dataset and assembly against the request; the official
source URL and the official MD5 declaration; that the data and index files are
regular files (no symlinks); the data size; the BGZF magic; the head and tail
64 KiB digests against the index; and the index digest against the manifest.
The full SHA-256 is computed at preparation and recorded, not re-hashed per call.

A tiny labelled fixture for tests and dry runs is committed at
`tests/fixtures/gnomad/all_sites_v4_1/` (about 5 KB, `kind: "fixture"`).

## Reading the result

```python
from tooluniverse import ToolUniverse
tu = ToolUniverse(); tu.load_tools()
result = tu.run_one_function({"name": "gnomad_get_site_allele_number",
                              "arguments": {"chrom": "1", "pos": 55039909}})
```

Per callset, `an_status` is what the all-sites file said and `status` is the
summary you should reason on:

| `status` | means | is evidence of |
|---|---|---|
| `verified_positive_an` | a row with AN > 0 (no variant requested, or an indel/MNV, or the allele lookup failed) | the site was callable |
| `covered_no_alternate` | SNV only: AN > 0 **and** the allele is verified absent from that callset (`ac_zero`, `absent_from_callset`, or gnomAD's own `Variant not found`) | a meaningful absence |
| `alternate_observed` | AN > 0 and AC > 0 | the allele is present |
| `zero_denominator` | an explicit `AN=0` row (region flags explain why) | no calls at the site |
| `no_row` | the locus is absent from the file: per the release note zero samples had any genotype call there | no calls at the site |
| `unavailable` | no source configured, the chromosome label is not in the source, the file is missing | nothing |
| `mismatch` | release, dataset, assembly, provider, source URL or variant/locus identity differ | nothing; never substituted |
| `transport_error` | the variant lookup hit a rate limit or network failure; the local AN is still reported | nothing about the allele |
| `source_error` | the configured source failed an integrity check | nothing |

`alternate.status` carries the allele dimension on its own (`observed`,
`ac_zero`, `absent_from_callset`, `not_found`, `not_requested`,
`transport_error`, `unavailable`, `mismatch`), so a verified AN with a failed
allele lookup is readable as such.

Two limits are written into the result rather than left to the reader:

- **Indels.** The all-sites AN is per single base. For an indel or a
  multi-base allele `detectability.status` is `uncertain`, `covered_no_alternate`
  is never issued, and the site AN must not be read as proof the indel was
  callable.
- **No cross-filling.** Exome and genome results come from separate files and
  are never derived from one another; `joint` is rejected (there is no joint
  all-sites file); a variant-locus AN from the GraphQL API is reported in
  `variant_lookup` and `alternate.an` but never used as the all-sites AN.

**None of these statuses is PM2 evidence by itself.** `pm2_note` says so on
every response. Apply the applicable rule (Released CSpec or ACMG/AMP) to the
verified observation.

## Receipts

Each callset with a row outcome stores a content-addressed receipt in the
frequency-observation store (`TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR`), with
`observation_kind="allele_number"` and the same binding keys as the AF/FAF
receipts: `variant_id`, `locus`, `dataset`, `dataset_release`,
`reference_genome`, `callset`, plus `an`, `an_status`, `alternate_status`,
`source` (official URL, file digests, manifest kind) and the row. The lookup
time is on the response (`queried_at`), never in the receipt, so the same fact
always resolves to the same id.

Bind a receipt with `evaluate_allele_number_observation(expectation, receipt)`:
dataset, release, assembly and callset must equal the expectation and a
variant id or locus, when expected, must equal it too, or the result is
`mismatch` with the reason. An allele-number receipt passed to the frequency
evaluator is refused (`observation_kind_mismatch`) and is never scored. The
ACMG calculator does not consume these receipts; availability is not automatic
PM2.

## Rate limits (all gnomAD tools)

Every gnomAD GraphQL call now retries a bounded number of times (3 attempts) on
HTTP 408/429/500/502/503/504 and on connection errors and timeouts, honouring
`Retry-After` as delay-seconds or HTTP-date, capped at 30 s per wait. An
exhausted rate limit returns `error_code="rate_limited"`, `retryable=true` and
a `retry` block beside the existing `status/error/url/status_code/detail/data`
fields; a network failure returns `error_code="transport_error"`. Neither is
ever an empty answer or a not-found; gnomAD's own `Variant not found` is
`error_code="not_found"` and is not retried.
