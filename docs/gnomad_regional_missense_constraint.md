# gnomAD regional missense constraint (`gnomad_get_regional_missense_constraint`)

The regional missense constraint (MCR) method cuts a transcript's coding
sequence into regions and publishes, for each one, the ratio of observed to
expected missense variants (OE). `ACMG_assess_regional_missense_constraint`
scores one such published ratio against a calibration. This tool finds the
record for one base: the published OE, the region's coordinates and the source
link, bound to a gene, a transcript, an assembly and a release.

It adds nothing to the record. In particular it does not decide whether a
region is significantly depleted: the chi-square columns the sources publish
are returned as they came, and that assessment belongs to the caller.

## Two sources, two shapes

| release | assembly | source | names a transcript? | numbers |
|---|---|---|---|---|
| 4.1.1 | GRCh38 | two objects in a public bucket: `gnomad_v4.1.1_non_outlier_mcrs.tsv`, read for the record, and `gnomad_v4.1.1_all_mcrs.tsv`, read only to tell a transcript that has outlier regions from an absent one | an unversioned Ensembl stable ID; there is no gene column | five-significant-digit text, e.g. `1.7989e-01` |
| 2.1.1 | GRCh37 | the browser's GraphQL API, `Gene.gnomad_v2_regional_missense_constraint` | no: one record per gene | full-precision floats |

Both are at `https://storage.googleapis.com/gcp-public-data--gnomad/papers/2026-rmc/`
and `https://gnomad.broadinstitute.org/api`.

Because neither source ties its record to the gene and versioned transcript the
caller names, the tool verifies that tie against the provider's gene model,
which it reads through the same GraphQL client:

* **4.1.1.** The GRCh38 gene model must confirm the gene symbol, that the
  table's transcript belongs to that gene, its version and its chromosome.
* **2.1.1.** The provider publishes the record on the gene and its pipeline
  attaches it to the gene's Ensembl canonical transcript on GRCh37. The tool
  accepts a transcript only when it is that canonical transcript, at the
  version the provider gives.

In both releases the base must also lie in a coding exon of that transcript,
and exactly one published region must hold it.

## What is refused

* **No liftover, no substitution.** A release is read only on its own
  assembly; 2.1.1 on GRCh38, or 4.1.1 on GRCh37, is an error.
* **A gene-level OE is never used in place of a regional one.** For a gene
  that was searched and has no regional record, the browser's MCR track draws
  one transcript-wide region from the gene's constraint summary. This tool
  reports that case as `no_region` with the reason `no_rmc_evidence`.
* **An outlier transcript is not assessed.** A transcript with outlier regions
  is absent from the non-outlier table. Its published row is returned with the
  status `outlier_only`, without an OE.
* **A changed table is not assessed.** The `2026_v3` calibration applies to
  the non-outlier table as published. A 4.1.1 table whose MD5 and size are not
  the ones inspected on 2026-12-07 is reported with the reason
  `table_differs_from_inspected_snapshot` and its OE is withheld.
* **An unverified mapping is not assessed.** When any check above fails, the
  published row is still returned, with the status `mapping_unverified` and no
  OE.

## Coordinates

Region intervals are **one-based, inclusive genomic intervals that include
introns**, in both releases. They tile the coding sequence of the transcript
(the stop codon excluded), so a base can lie inside an interval and outside
every coding exon. Such a base is returned as `mapping_unverified`, with the
check `coding_position` marked as failed. This is why the tool asks for a
transcript: the interval alone cannot place a base in the protein.

The tool takes the assembly on trust. It cannot recognise a coordinate from the
other assembly. At TNNC1 the two assemblies differ by about 34 kb, and the
GRCh37 position 52488019 declared as GRCh38 returns `no_region`; at a gene
where the assemblies differ by a few bases it could land in a region. Declare
the assembly the coordinate is in.

## Reading the result

A call returns `{status, data, url}`, or an error envelope.

```python
from tooluniverse import ToolUniverse

tu = ToolUniverse()
tu.load_tools()  # once the tool's catalog is in the default configuration
result = tu.run_one_function({
    "name": "gnomad_get_regional_missense_constraint",
    "arguments": {
        "release": "4.1.1",
        "reference_genome": "GRCh38",
        "gene": "TNNC1",
        "transcript": "ENST00000232975.8",
        "chrom": "chr3",
        "position": 52452498,
    },
})
if result["status"] != "success":
    print(result["reason"], result["error"], "retryable:", result.get("retryable"))
else:
    data = result["data"]
    print(data["query_status"], data["reason"], "eligible:", data["eligible"])
```

`data.query_status` and `data.reason` say what was found. `data.eligible` is
true only when `oe` and `oe_source` are present, and they are present only in
the first row of this table.

| `query_status` | `reason` | means | `oe`, `oe_source` |
|---|---|---|---|
| `matched` | `region_matched` | one published region holds the base and every mapping check passed | supplied |
| `matched` | `table_differs_from_inspected_snapshot` | 4.1.1: the table is not the one inspected on 2026-12-07 | withheld |
| `matched` | `oe_not_supplied` | 2.1.1: the provider publishes no OE for this region; nothing is derived from its counts | withheld |
| `no_region` | `position_outside_regions` | the transcript has regions, and none holds this base | none |
| `no_region` | `transcript_absent` | 4.1.1: the transcript is in neither table | none |
| `no_region` | `gene_not_found` | the provider holds no gene of that symbol | none |
| `no_region` | `no_rmc_evidence` | 2.1.1: the gene was searched and has no regional record | none |
| `no_region` | `rmc_not_available` | 2.1.1: no record, or it did not pass the provider's QC | none |
| `ambiguous` | `overlapping_regions` | more than one region holds the base; none is selected | withheld |
| `outlier_only` | `transcript_has_outlier_regions` | 4.1.1: the transcript is in the all-regions table only | withheld |
| `mapping_unverified` | `mapping_checks_failed` | a region holds the base, but a check failed; `data.mapping.checks` lists each with its expected and received values and where each was read | withheld |
| `mapping_unverified` | `gene_not_found` | 4.1.1: the table holds the transcript, the provider holds no gene of that symbol | withheld |

A failed call has `status: "error"` and a `reason` of `source_unavailable`,
`release_assembly_mismatch`, `invalid_input` or `source_integrity_failed`.
A release on the wrong assembly and a malformed argument carry `expected` and
`received`. A source that could not be read also carries `error_code`
(`rate_limited`, `upstream_unavailable`, `http_error` or `transport_error`)
and `retryable`, which says whether it is worth calling again. A rate limit or
a network failure is never reported as `no_region`.

The rest of `data`:

* `oe` is the published ratio as a number. `oe_raw` is the same value as the
  source printed it: the table's text, or the provider's float. `oe` is never
  recomputed from the observed and expected counts.
* `oe_source` is the record the assessor expects, already in its shape:
  `dataset`, `version`, `assembly`, `metric`, `region_id`, `url`, `transcript`,
  `chrom`, `start`, `end` and `region_count`.
* `rows` holds the published row or rows that cover the base, unmodified.
* `region` gives the matched interval with the chromosome as the assessor
  spells it (`chr3`) and as the source published it (`chr3` in the table,
  `3` from the API).
* `query` repeats the request. `query.chrom` is the chromosome with the `chr`
  prefix, whichever way it was given; `chrom_as_requested` keeps the caller's
  spelling.
* `provenance` identifies the source: for the table its URL, generation, MD5,
  SHA-256, size and whether it is the inspected one; for the API the gene page
  and the field path; and for both the release, the assembly, the coordinate
  convention and the retrieval time.
* `provenance.cache` says how each input was obtained: `hit`, `miss` or
  `not_used`.

### Handing the record to the assessor

`oe` and `oe_source` go to `ACMG_assess_regional_missense_constraint` as they
are. Use `query.chrom` for the variant's chromosome: the source tool accepts
`3` or `chr3`, the assessor accepts only the prefixed form and answers
`invalid_variant_position` for the other.

```python
from tooluniverse.acmg_regional_missense_constraint import (
    assess_regional_missense_constraint,
)

assessment = assess_regional_missense_constraint({
    "gene": data["query"]["gene"],
    "transcript": data["query"]["transcript"],
    "consequence": "missense_variant",
    "variant_position": {
        "chrom": data["query"]["chrom"],
        "position": data["query"]["position"],
        "reference_genome": data["query"]["reference_genome"],
    },
    "oe": data["oe"],
    "oe_source": data["oe_source"],
    "calibration": "2026_v3",  # "2024_pm1" for release 2.1.1
})
```

The remaining assessor arguments are the caller's own sourced facts, which
this tool does not supply: `missense_mechanism`, `depletion_evidence`,
`hotspot_or_critical_domain_evidence` and `cspec`.

`variant_position.reference_genome` is optional. When it is present and differs
from `oe_source.assembly`, the assessor answers `needs_review` with the reason
`variant_assembly_mismatch` and does not go on to ask whether the base lies in
the region. Any value other than `GRCh37` or `GRCh38` is
`invalid_variant_position`. A caller that omits it gets the same answers as
before. The assessor's catalog entry has to list the field before the framework
will pass it through.

A matched record is not evidence. Whether the OE supports a criterion depends
on the calibration and on the caller's facts.

## Fetching, verification and caching

**The tables.** A fetch is bounded: a 30 s timeout per attempt and a refusal to
read more than 8 MiB (the tables are 3.5 MB and 3.8 MB). A body is checked
against the object's own headers before anything is parsed: its length against
`x-goog-stored-content-length` and its MD5 against `x-goog-hash`. A body that
fails is discarded unread and reported as `source_integrity_failed`. The result
carries the MD5 and a SHA-256 computed over the body.

The inspected fingerprints, from 2026-12-07:

| table | bytes | MD5 | generation |
|---|---|---|---|
| `gnomad_v4.1.1_non_outlier_mcrs.tsv` | 3,537,434 | `1f1a0df2299f4806be065ae0da38c94d` | `1776297633020810` |
| `gnomad_v4.1.1_all_mcrs.tsv` | 3,825,578 | `ea37039d177bb8d3355f8a750c4a384f` | `1776297635296587` |

**The cache.** A verified table is kept in memory for the process and, under
`TOOLUNIVERSE_MCR_CACHE_DIR` (default `~/.tooluniverse/mcr_source`), on disk as
`<release>/<table>.<generation>.<md5>.tsv`. The name is the table's identity: a
copy is used only while its bytes still hash to the MD5 in its name, and a new
generation of the object replaces it.

The disk copy saves the download, not the request. A new process makes one
conditional request (`If-None-Match`) that must answer `304` for the stored
copy to be used. If the object store cannot be reached, the result is
`source_unavailable` even when a copy is on disk.

| switch | default | off means |
|---|---|---|
| `TOOLUNIVERSE_CACHE_ENABLED` | on | no in-memory table; every call revalidates and re-parses |
| `TOOLUNIVERSE_CACHE_PERSIST` | on | no disk copy is written or read |

**The gene model.** One GraphQL document per gene and assembly is kept in
memory for ten minutes, so looking up several bases of one gene does not ask
the browser API once per base.

**Failures are never cached.** A transient failure returns
`status: "error"`, so that neither this tool nor the framework's result cache
keeps it.

## Rate limits

Both releases use the gnomAD browser API, for the gene model, and share the
retry policy of the other gnomAD tools: three attempts on HTTP
408/429/500/502/503/504 and on connection errors and timeouts, with
`Retry-After` honoured up to 30 s per wait. An exhausted rate limit is
`status: "error"` with `retryable: true`.

The API does answer bursts with HTTP 429. On 2026-12-07, with 25 s between
calls, two of three GRCh37 lookups came back as retryable errors after the
tool's own retries, and each succeeded on a call made 75 s later. With 45 s
between calls none failed, and one took 31 s and succeeded within a single
call.

## Source layout, as inspected on 2026-12-07

For anyone re-checking the tool against the data:

* The non-outlier table has 37,385 rows for 17,841 transcripts; the all-regions
  table 40,435 rows for 19,367 transcripts. A transcript that has an outlier
  region is absent from the first entirely.
* The columns are `transcript, n_total_transcript_regions, chr, region_start,
  region_end, region_obs, region_exp, region_oe, region_oe_chisq,
  region_oe_chisq_p, is_high_coverage`. Chromosomes are `chr1` to `chr22`,
  `chrX` and `chrY`.
* Regions of one transcript never overlap. 215 transcripts have one or two
  internal gaps, of 80 bp to 246 kb, where a base belongs to no region.
* `region_oe` equals `region_obs / region_exp` to five significant digits.
