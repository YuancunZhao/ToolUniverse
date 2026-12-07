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
| `unavailable` | the deployment cannot answer. `reason` says which: `source_not_configured` (the setting is empty), `manifest_missing` (a configured path has no `manifest.json`, or does not exist), `callset_not_prepared` (the manifest has no entry for this callset), `source_file_missing` (the manifest names a file that is not there), `chrom_label_not_in_source`. AN is `null` | nothing |
| `mismatch` | release, dataset, assembly, provider or source URL differ; or the request contradicts itself (`variant_locus_mismatch`, `variant_response_mismatch`, `variant_assembly_mismatch`) | nothing; never substituted |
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

## When the deployment cannot answer

`source_not_configured` used to be the reason both when the setting had never
been made and when it pointed at a directory holding no manifest, and nothing
on the response said what a ready source had to be. The reasons are kept apart
now because they are fixed differently: one by setting a variable, one by
preparing — or correcting the path of — a directory, one by preparing the
missing callset, one by re-running the preparation over a file that changed.

| state of the deployment | per-callset `status` | `reason` | `data.diagnostics` | receipt |
|---|---|---|---|---|
| the setting is empty | `unavailable` | `source_not_configured` | a block | none |
| a path is configured and has no `manifest.json` (or does not exist) | `unavailable` | `manifest_missing` | a block | none |
| the directory is prepared, but not for this callset | `unavailable` | `callset_not_prepared` or `source_file_missing` | a block | none |
| the source is present but failed a check (integrity, provenance, identity) | `source_error` or `mismatch` | the check that failed | a block | none |
| a **validated** source has no row for the locus | `no_row` | — | `null` | yes — an authoritative absence |

`no_row` is not another kind of failure. It is a row outcome read from a
validated source and stored as a receipt; it never produces a diagnostics
block. Conversely an `unavailable` never produces a receipt, so a deployment
that cannot answer cannot leave a stored observation behind.

`data.diagnostics` is `null` whenever every requested callset answered from a
validated source. Otherwise it says why, and what the deployment needs:

```json
"diagnostics": {
  "ready": false,
  "setting": "TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR",
  "configured_path": null,
  "directory_exists": false,
  "expected": { "…": "what a ready source for THIS request must be: provider, release, dataset, assembly, and per callset the official file, source URL and size" },
  "callsets": {
    "exome":  { "status": "unavailable", "reason": "source_not_configured" },
    "genome": { "status": "unavailable", "reason": "source_not_configured" }
  },
  "actions": [ "Set TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR to a directory prepared with scripts/gnomad_prepare_all_sites_index.py for each callset (see docs/gnomad_all_sites_allele_number.md), then restart the server. …" ],
  "variant_locus_an_note": "…"
}
```

`actions` holds one line per distinct reason, naming the callsets it applies
to. `configured_path` and `directory_exists` separate "the variable points at
the wrong place" from "it was never set". The block carries no allele number
and is not a receipt. Nothing in it downloads or writes anything: the tool
reads only, at call time.

A mismatch about the request itself — a `variant_id` that disagrees with the
`chrom`/`pos` given beside it, or a gnomAD answer about another variant or
another assembly — is `mismatch` with its reason (`variant_locus_mismatch`,
`variant_response_mismatch`, `variant_assembly_mismatch`) and **no**
diagnostics block: there is nothing to redeploy.

## Check the deployment before the first lookup

```bash
python -c "import json; from tooluniverse.gnomad_allele_number import \
check_all_sites_source; print(json.dumps(check_all_sites_source(), indent=2))"
```

Reads, never writes. It validates the manifest and then **each callset on its
own** — identity, provenance, size, BGZF magic, head and tail digests, index —
so a deployment can see that exomes are ready while genomes are not. Pass
`directory=` to check a directory other than the configured one, and
`callsets=("exome",)` to check one.

`ready: true` means a lookup will be answered from the files. It carries no
allele number and is not a receipt. Each callset is validated again when a
lookup first uses it, so one damaged file does not silence the other callset.

## A sibling ALT's AN is corroboration, not a receipt

When a `variant_id` is requested, each callset entry has an `alternate` block
(`status`, `ac`, `an`) for **that** allele, as gnomAD's variant records report
it. Its `an` comes from gnomAD's variant API, which reports an AN on *variant
records* only.

- `alternate.an` is reported beside the all-sites AN and never in its place.
  The callset's `status` comes from the all-sites file.
- The `an` on **another** ALT's record at the same locus — a sibling allele,
  fetched separately, for example with `gnomad_get_variant` — only
  corroborates that the locus had called genotypes in that callset. It is
  never the target allele's AC, it says nothing about whether the target
  allele is absent, and no receipt is stored for it.

Illustration, public gnomAD API, 2026-12-07, `gnomad_r4`: `2-128318254-G-A`
answers with exome `AN=1423460, AC=0` and `genome: null`. For an allele at the
same locus that gnomAD does not have a record of, that AN says "1,423,460 exome
alleles were called at chr2:128318254" and nothing more. It is not the other
allele's AC, and it is not a stand-in for the all-sites receipt, which is the
only statement about the locus that this tool stores.

The same rule is repeated on every diagnostics block
(`variant_locus_an_note`).

To bind the allele first, and to see which assembly a lookup was made in, use
[`gnomad_get_variant`](gnomad_get_variant_request_provenance.md).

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
