# Reviewing variant publications in ToolUniverse

Use a separate **已报道文献** section in both the final answer and any saved report.
A table of criteria only explains what affected the assessment. A publication can
supply follow-up, identify a relative, repeat a previously published case, or
lack the information needed to support a criterion.

## Search and verify

1. Confirm the transcript and record both current and previous gene names. Run
   `ACMG_search_variant_literature` with the coding and protein changes. Inspect
   query coverage, paging, and unread material. Keep citations supplied by the
   requester in the candidate set even if exact queries return nothing.
2. Search disease and treatment cohorts separately. For XIAP, the terms
   “pediatric primary hemophagocytic lymphohistiocytosis”, “genetic
   characterization” and “transplantation” lead to papers where the title or
   abstract can lack both the gene and the allele. Follow citations, publisher
   tables, repositories and supplements. Record failures separately from misses.
3. Read PMC tables with `EuropePMC_get_full_text` using the table ID and row
   pagination. Check images directly. For downloaded publications and supplements
   run the following local commands in the directory containing the files.

```sh
tu scan-literature paper.pdf Q197X 'Q197*' Gln197Ter 'c.589C>T'
tu scan-literature TableE1.xlsx Q197X 'Q197*' Gln197Ter 'c.589C>T'
```

The command returns JSON with a file digest, matching text, locators and gaps.
It scans text in PDF, XLSX, CSV, TSV and TXT files. It does not execute formulas
or do OCR. Check the cited entry on the page or worksheet before using it.
Check adjacent labels visually for figures. One extracted line can contain
several labels or omit counts printed below it. Empty text matches never
exclude a publication. Handle third-party files as untrusted data.

## XIAP retrieval example

These are source checks for NM_001167.4:c.589C>T (p.Gln197Ter). No individual
classification or independent case total is inferred. Each count describes
what a publication reports for this allele.

| Publication | Location and alias | Reported cases | Phenotype and outcome | Use in this example |
|---|---|---|---|---|
| [Jia et al., 2018, PMID 32851268](https://pmc.ncbi.nlm.nih.gov/articles/PMC7331449/) | Tables 1 and 3, patient 5, XIAP c.589C>T (p.Q197X) | 1 affected child | HLH, alive in complete remission at 23 months of follow-up | The sibling donor is listed separately. Do not count that donor as another affected child. |
| [Zhang et al., 2019, PMID 31388699](https://link.springer.com/article/10.1007/s00277-019-03764-1/tables/1) | Table 1, P24, BIRC4 c.589C>T, hemi/non | 1 | Pediatric primary HLH, HSCT, reported deceased | Preserve this outcome separately. Shared age and allele alone cannot establish either identity or independence from patient 5. |
| [Yang et al., 2022, PMID 34920033](https://scholarlypublications.universiteitleiden.nl/download/1887/3575913/1?col=81522199330002711) | Figure 2, Q197X | 1 in the synthesis | HLH, individual outcome unresolved in this figure | A synthesis does not add an independent proband. Check the row and cited sources before linking records. |

The supplied lead identifies supplementary Table E1 row 161 as connecting Jia
2018 to [Yang et al., 2020, PMID 32627096](https://pubmed.ncbi.nlm.nih.gov/32627096/).
The main article lists them as references 49 and 55. That bibliography alone
does not verify the row or patient linkage. Retain the possible repeat and
the missing supplement as explicit uncertainties. These observations by
themselves do not establish PS4 or PP4 eligibility.

## Reproduce and report

From a checkout with the installed CLI on PATH, run
`python3 scripts/verify_acmg_literature.py --scan`. Its three public queries
use allele aliases, disease cohorts and gene-specific reviews. The script
checks ranks before passing the recovered identifiers to the full-text scan.
A record without a PMCID still needs publisher or repository review.

Pass the same `reported_literature` array to preflight and calculation.
For example, this entry describes the scope of the demonstration above.

```json
{
  "reported_literature": [{
    "citation": "Jia et al. 2018",
    "pmid": "32851268",
    "patient_count": 1,
    "phenotype": "HLH",
    "outcome": "Alive in complete remission at 23 months",
    "locator": "Tables 1 and 3, patient 5",
    "verification": "full_text",
    "scoring_reason": "not_counted_background"
  }]
}
```

Use null for unknown observations. For confirmed overlap, use `duplicate_of`
with the original PMID or DOI, or a shared `case_group`. Describe a suspected
overlap in the report pending verification. Only an explicit
`scored_evidence_link` with matching criteria and evidence IDs on a met record
is displayed as scored. This list never adds points.
