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

Neither source ties its record to the gene and versioned transcript the
caller names, so the tool verifies that tie against the annotation the record
was built on. The two releases were built on different annotations, and one
proof cannot stand in for the other:

* **4.1.1** was built on NCBI's MANE Select v0.95, which NCBI still publishes
  as two objects of that one release. Its summary pairs the gene with the
  versioned transcript, the MANE status and the chromosome; its GTF gives the
  same transcript the coding model. The table's unversioned ID is tied to a
  gene only through them. Both objects are pinned by the length and the
  SHA-256 of the official download of 2026-12-07, so a copy that hashes to its
  pin is that object and needs no request.
* **2.1.1** is published on the gene, and the provider's pipeline attaches it
  to the gene's Ensembl canonical transcript on GRCh37. The provider's GRCh37
  gene model carries that attachment, so the tool accepts a transcript only
  when it is that canonical transcript, at the version the provider gives.

In both releases the base must also lie in a coding exon of that transcript,
and exactly one published region must hold it.

The provider's **current** GRCh38 gene model is not the annotation the 4.1.1
table was built on, so it decides nothing for that release. Once the
release-pinned checks have settled a 4.1.1 mapping the tool asks that model
once, and reports what it said in `data.mapping.current_model` as `agrees`,
`differs` or `unavailable`. The historical check and the current one are
never merged: the first lives in `data.mapping.checks` and
`data.mapping.historical`, the second in `data.mapping.current_model`.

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
* **A transcript the release does not name is not assessed.** About 4% of the
  4.1.1 table's transcripts are not MANE Select v0.95: the method falls back
  to the Ensembl canonical transcript for them, and the table does not say
  which gene they belong to. Nothing published ties such a transcript to a
  gene, so its row is returned with the reason `transcript_not_in_mane_v0_95`
  and no OE. The provider's current gene model cannot stand in for the
  release: it is not the record the table was built on, and it is not asked
  for these rows. To have one assessed, the caller has to supply the exact
  transcript assignment the table used, the GENCODE v39 model as VEP v105
  applied it to gnomAD 4.1.1, showing this gene, this transcript version and
  that the base is coding in it.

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
| `no_region` | `gene_not_found` | 2.1.1: the provider holds no gene of that symbol | none |
| `no_region` | `no_rmc_evidence` | 2.1.1: the gene was searched and has no regional record | none |
| `no_region` | `rmc_not_available` | 2.1.1: no record, or it did not pass the provider's QC | none |
| `ambiguous` | `overlapping_regions` | more than one region holds the base; none is selected | withheld |
| `outlier_only` | `transcript_has_outlier_regions` | 4.1.1: the transcript is in the all-regions table only | withheld |
| `mapping_unverified` | `mapping_checks_failed` | a region holds the base, but a check failed; `data.mapping.checks` lists each with its expected and received values and where each was read | withheld |
| `mapping_unverified` | `transcript_not_in_mane_v0_95` | 4.1.1: the table holds the transcript, and the release it was built on does not name it | withheld |

A failed call has `status: "error"` and a `reason` of `source_unavailable`,
`release_assembly_mismatch`, `invalid_input` or `source_integrity_failed`.
A release on the wrong assembly and a malformed argument carry `expected` and
`received`. A source that could not be read also carries `error_code`
(`rate_limited`, `upstream_unavailable`, `http_error` or `transport_error`)
and `retryable`, which says whether it is worth calling again. A rate limit or
a network failure is never reported as `no_region`. `component` names the
source: `mcr_table`, `outlier_table`, `mane_summary`, `mane_gtf` or
`rmc_source`. When a 4.1.1 row had already been read before a later source
failed, it is disclosed in `rows`.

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
* `provenance.cache` says how each input was obtained. `table`, `mane` and
  `gene` are each `hit`, `miss` or `not_used`; `gene` can also be
  `unavailable`, when the current model was asked only to corroborate and
  could not be read. For 2.1.1 the first two are `not_used`.
* `mapping` says whether the record was tied to the caller's gene and
  transcript. `status` is `verified`, `unverified` or `not_evaluated`, and
  `checks` holds the comparisons that decided it, each with `expected`,
  `received`, `passed` and the `source` it was read from. For 4.1.1 those
  sources are the table and the two release-pinned objects, and nothing else.
  Two blocks are kept apart from these checks:
  * `historical` is the release-pinned evidence for 4.1.1: the name
    `NCBI MANE Select v0.95`, each object's URL, SHA-256 and length, the
    summary's row for the transcript (gene IDs, symbol, versioned transcript,
    MANE status, chromosome, span and strand), the gene ID and name the GTF
    gives it, and its coding intervals. It is `null` for 2.1.1.
  * `current_model` is what the provider's current GRCh38 gene model said:
    its `status`, the gene identity it gave, its own five checks and an
    `error` when it is `unavailable`. It is `null` for 2.1.1 and for every
    4.1.1 mapping that was not verified, including a transcript the release
    does not name.

```python
mapping = data["mapping"]
pinned = mapping["historical"]
if pinned is not None and pinned["ensembl_nuc"] is not None:
    print(pinned["name"], pinned["ensembl_nuc"], pinned["cds"])

current = mapping["current_model"]
if current is not None and current["status"] == "differs":
    # Reported for information only: eligibility was fixed before this was read.
    print([check["name"] for check in current["checks"] if not check["passed"]])
```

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

**The pinned release objects.** The two MANE Select v0.95 objects are read
under the same attempt count, bounded to 4 MiB for the summary and 16 MiB for
the GTF, and each may expand only to 32 MiB and 512 MiB once decompressed.
NCBI publishes no checksum file for a release, so the pin is the tool's own
record of the official download: nothing is parsed until the body has the
pinned length and the pinned SHA-256. A body that fails either is discarded
unread as `source_integrity_failed`, with `expected` and `received` naming
the length or the digest that differed. A body that passes both and still is
not laid out as published, a renamed summary column or a GTF record without
nine fields, is refused the same way.

| object | bytes | SHA-256 |
|---|---|---|
| `MANE.GRCh38.v0.95.summary.txt.gz` | 1,064,795 | `0fcd097f0facfbedb00d559a015bf440e2d23e0a1ad2e4c6bcea72371e701ddd` |
| `MANE.GRCh38.v0.95.select_ensembl_genomic.gtf.gz` | 7,353,338 | `2a28eb97c7977b36957ac2b009d9987ccaabf30c0f0628492322650c66852bf8` |

They are served from
`https://ftp.ncbi.nlm.nih.gov/refseq/MANE/MANE_human/release_0.95/`, whose
`README_versions.txt` names the releases behind them: MANE 0.95, RefSeq
109.20210514 and Ensembl 105. Both are required for a 4.1.1 mapping. The
summary is read first, and the GTF is not requested unless the summary names
the transcript. One that cannot be read is `source_unavailable`, with the
component `mane_summary` or `mane_gtf`, and the row already read is disclosed
in `rows`; neither is ever replaced by the provider's current model.

**The cache.** A verified table is kept in memory for the process and, under
`TOOLUNIVERSE_MCR_CACHE_DIR` (default `~/.tooluniverse/mcr_source`), on disk as
`<release>/<table>.<generation>.<md5>.tsv`. The name is the table's identity: a
copy is used only while its bytes still hash to the MD5 in its name, and a new
generation of the object replaces it.

The disk copy saves the download, not the request. A new process makes one
conditional request (`If-None-Match`) that must answer `304` for the stored
copy to be used. If the object store cannot be reached, the result is
`source_unavailable` even when a copy is on disk.

The pinned objects are kept the same way, on disk as
`<release>/mane_v0.95/<object>.<sha256>.gz`. Their pin is a digest of the
official object, so for them the copy does save the request: one that hashes
to its pin is used without asking NCBI, and one that does not is deleted and
fetched again. The first lookup on a new machine downloads about 8.4 MB
besides the tables.

| switch | default | off means |
|---|---|---|
| `TOOLUNIVERSE_CACHE_ENABLED` | on | nothing in memory: every call re-reads the table and the pinned objects, from disk when persistence is on |
| `TOOLUNIVERSE_CACHE_PERSIST` | on | no disk copy is written or read |

**The gene model.** A gene document that was read is kept in memory for ten
minutes, so looking up several bases of one gene does not ask the browser API
once per base. For 2.1.1 the document is required and is fetched with the
family's retry policy. For 4.1.1 it is asked for once, after the mapping is
settled, in a single attempt with a 10 s timeout. One that cannot be read is
not an error and is not remembered: it is reported as
`current_model.status: "unavailable"`, with `provenance.cache.gene` set to
`unavailable`, and the next lookup asks again.

**Failures are never cached.** A transient failure returns
`status: "error"`, so that neither this tool nor the framework's result cache
keeps it.

## Rate limits

The 2.1.1 record is read from the gnomAD browser API, which shares the retry
policy of the other gnomAD tools: three attempts on HTTP
408/429/500/502/503/504 and on connection errors and timeouts, with
`Retry-After` honoured up to 30 s per wait. An exhausted rate limit is
`status: "error"` with `retryable: true`. The tables and the release objects
are plain downloads and use the same attempt count and status set.

A 4.1.1 result never depends on the browser API. Its one request there, for
the current gene model, is a single attempt with a 10 s timeout, so a lookup
that is already answered does not wait on a retry.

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
* 17,063 of the non-outlier table's 17,841 transcripts are MANE Select v0.95
  transcripts. The other 778 (4.4%) are not, and the tool answers
  `transcript_not_in_mane_v0_95` for each of them.

The release the table was built on, re-read on 2026-12-07:

* The MANE v0.95 summary has 18,640 rows, one per transcript: 18,584 MANE
  Select and 56 MANE Plus Clinical, in fourteen tab-delimited columns. Its
  transcript IDs carry their versions and its chromosomes do not carry the
  `chr` prefix (`2`).
* The GTF has 18,640 transcript records, with versioned IDs, and 187,990 CDS
  records. Its chromosomes do carry the prefix (`chr2`).
* Every MANE Select transcript of the summary is in the GTF with the same
  Ensembl gene ID, chromosome, span and strand. For 20 of them the GTF's
  `gene_name` is not the summary's symbol (`EEF1AKNMT` against `METTL13`,
  `FAM207A` against `SLX9`). That is why the tool compares the gene IDs and
  reports the names without comparing them.
* A region's bounds need not fall on codon boundaries. At HS6ST1
  (`ENST00000259241.7`, minus strand, two coding exons) the boundary between
  the regions `128318237-128318301` and `128318302-128318350` falls inside
  codon 88, and the region `128268511-128318236` spans the whole intron. A
  base belongs to the one region whose bounds hold it, and must still be
  coding.
