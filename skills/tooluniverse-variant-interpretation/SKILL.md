---
name: tooluniverse-variant-interpretation
description: Clinical variant interpretation from raw variant calls to ACMG-classified recommendations with structural impact analysis. Use for VUS classification, pathogenicity assessment with cited criteria, structure-based variant impact (AlphaFold/PDB), non-coding/regulatory variant effect prediction with sequence deep-learning models (AlphaGenome, Enformer, Borzoi, ChromBPNet, Evo 2), and producing clinical-grade variant reports for return of results or molecular tumor boards. Use this whenever a user asks about a variant's significance, an intronic/promoter/enhancer/UTR non-coding variant's functional impact, or needs ACMG classification — even if they don't say "ACMG".
disable-model-invocation: true
---

# Clinical Variant Interpreter

Systematic variant interpretation using ToolUniverse - from raw variant calls to ACMG-classified clinical recommendations with structural impact analysis.

## Triggers

Use this skill when users:
- Ask about variant interpretation, classification, or pathogenicity
- Have VCF data needing clinical annotation
- Need ACMG classification for variants
- Want structural impact analysis for missense variants

## Key Principles

1. **ACMG-Guided** - Follow ACMG/AMP 2015 guidelines with explicit evidence codes
2. **Structural Evidence** - Use AlphaFold2 for novel structural impact analysis
3. **Population Context** - gnomAD frequencies with ancestry-specific data
4. **Actionable Output** - Clear recommendations, not just classifications
5. **English-first queries** - Always use English terms in tool calls; respond in user's language

---

## LOOK UP, DON'T GUESS

When asked about a variant's significance, query ClinVar/gnomAD/CIViC FIRST. Never classify a variant without checking databases. When you're not sure about a fact, your first instinct should be to SEARCH for it using tools, not to reason harder from memory.

---

## Workflow Overview

```
Phase 1: VARIANT IDENTITY        → Normalize HGVS, map gene/transcript/consequence, resolve ClinGen CA ID
Phase 2: CLINICAL DATABASES       → ClinVar, gnomAD, OMIM, ClinGen, COSMIC, SpliceAI
Phase 2.5: REGULATORY CONTEXT     → ChIPAtlas/ENCODE annotation + DL variant-effect (AlphaGenome/Enformer/Borzoi/ChromBPNet/Evo2) (non-coding only)
Phase 3: COMPUTATIONAL PREDICTIONS → CADD, AlphaMissense, EVE, SIFT/PolyPhen
Phase 4: STRUCTURAL ANALYSIS      → PDB/AlphaFold2, domains, functional sites (VUS/novel)
Phase 4.5: EXPRESSION CONTEXT     → CELLxGENE, GTEx tissue expression
Phase 5: LITERATURE EVIDENCE      → PubMed, EuropePMC, BioRxiv, MedRxiv
Phase 6: ACMG CLASSIFICATION      → Evidence codes, classification, recommendations
```

---

## Phase 1: Variant Identity

Tools: `MyVariant_query_variants`, `EnsemblVar_get_variant_consequences`, `NCBIGene_search`, `VariantValidator_gene2transcripts`, `VariantValidator_validate_variant`, `Tark_get_mane_transcripts`, `Tark_get_transcript`, `ClinGenAllele_lookup_hgvs`, `ClinGenAllele_get_allele`

**VariantValidator_gene2transcripts**: Look up MANE Select and MANE Plus Clinical transcripts for a gene. Use this to identify the correct canonical transcript before variant annotation.
- Parameters: `gene_symbol` (e.g. "TP53"), `transcript_set` ("mane" | "refseq" | "ensembl" | "all"), `genome_build` ("GRCh38" default)
- Returns: Array of `{current_symbol, transcripts: [{reference, annotations: {mane_select, mane_plus_clinical}}]}`
- Aliases: `gene` and `gene_name` also accepted for `gene_symbol`

**Tark_get_mane_transcripts**: Lightweight MANE Select / MANE Plus Clinical lookup from Ensembl Tark with the ENST↔RefSeq pairing (e.g. `gene="BRCA2"` → ENST00000380152.8 / NM_000059.4). Use as a quick cross-check of the canonical transcript namespace alongside VariantValidator, or to translate an ENST↔NM accession. `Tark_get_transcript` (param `stable_id`, e.g. "ENST00000380152") returns the archived transcript record (assembly, biotype, coordinates, per-release versions) when you need to resolve a specific transcript version.

**VariantValidator_validate_variant**: Validate HGVS variant descriptions and get normalized notation with genomic/transcript/protein consequences.
- Parameters: `genome_build` ("GRCh37" | "GRCh38"), `variant_description` (HGVS, e.g. "NM_007294.4:c.5266dup"), `select_transcripts` (transcript or "all")
- Returns: Validated HGVS, protein consequence, genomic coordinates, gene IDs

**ClinGenAllele_lookup_hgvs** / **ClinGenAllele_get_allele**: Resolve a genomic (`NC_*`), coding (`NM_*`), or protein (`NP_*`) HGVS expression to the ClinGen Allele Registry's canonical allele ID (CA ID) and get its cross-references to ClinVar, dbSNP, COSMIC, and gnomAD in one call — verified live, `NM_000546.6:c.743G>A` (TP53 p.Arg248Gln) resolves to `CA000387` with `ClinVarVariations`, `dbSNP`, and `COSMIC` IDs attached. Use `ClinGenAllele_get_allele(ca_id=...)` to re-fetch the same record by CA ID once you have it (e.g. from a ClinVar record that already cites one). Useful as a fast identity-canonicalization step when a variant needs to be matched across databases that key on different accessions — no API key required. **Coordinate gotcha**: `genomic_alleles[].start`/`end` are 0-based interbase (half-open), NOT the 1-based position used by HGVS `g.`/VCF/gnomAD — add 1 to `start` to get the HGVS genomic position; each row's `coordinate_system` field states this explicitly.

Capture: HGVS notation (c. and p.), gene symbol, canonical transcript (MANE Select via VariantValidator), consequence type, amino acid change, exon/intron location.

## Phase 2: Clinical Databases

Tools: `ClinVar_search_variants`, `gnomad_search_variants`, `gnomad_get_variant`, `OMIM_search`, `OMIM_get_entry`, `ClinGen_search_gene_validity`, `ClinGen_search_dosage_sensitivity`, `ClinGen_search_actionability`, `COSMIC_search_mutations`, `COSMIC_get_mutations_by_gene`, `DisGeNET_search_gene`, `DisGeNET_get_vda`, `SpliceAI_predict_splice`, `SpliceAI_get_max_delta`, `civic_get_variants_by_gene`, `civic_search_evidence_items`, `civic_search_assertions`. If the opt-in Folklore MCP is connected (`folklore_*`, needs `FOLKLORE_MCP_URL`), it adds public GRCh38 germline variant evidence with source-linked literature — accepts no patient/phenotype/family data, and like everything above, its output requires qualified professional review, not a diagnosis on its own.

> **gnomAD two-step workflow**: `gnomad_search_variants` only accepts rsIDs or variant IDs (not gene names). Search by rsID first, then use the returned `variant_id` with `gnomad_get_variant` to get population allele frequencies.
>
> **CIViC**: Use `civic_search_genes(query="<gene_symbol>")` to find the CIViC gene ID dynamically (do NOT rely on a hardcoded lookup table). Then use `civic_get_variants_by_gene(gene_id=<id>)` and `civic_search_evidence_items` for actionability details. If `civic_search_genes` returns no results, the gene may not be curated in CIViC — note this gap.
>
> **OncoKB note**: Demo mode only supports BRAF, TP53, ROS1. For other genes, set `ONCOKB_API_TOKEN` environment variable.

Use SpliceAI for: intronic variants near splice sites, synonymous variants, exonic variants near splice junctions.

See `CODE_PATTERNS.md` for implementation details.

## Phase 2.5: Regulatory Context (Non-Coding Only)

Apply for intronic (non-splice), promoter, UTR, or intergenic variants near disease genes.

**Annotation — what regulatory element is here:** `ChIPAtlas_enrichment_analysis`, `ChIPAtlas_get_peak_data`, `ENCODE_search_experiments`, `ENCODE_get_experiment`. These tell you whether the variant falls in a known TF-binding peak, enhancer, or open-chromatin region.

**Prediction — what the variant *does* to regulation:** annotation says an element is present, not whether this specific allele disrupts it. Sequence-based deep-learning models answer that directly: they read the reference and alternate DNA windows and predict the change in regulatory signal. This is what turns "the variant is in an enhancer" into "the variant is predicted to reduce accessibility/expression in the relevant tissue" for non-coding loci, where SIFT/PolyPhen/AlphaMissense do not apply. The deltas are raw prediction magnitudes; whether they count as functional or computational evidence is decided in the unified ACMG skill.

| Tool | Predicts | Context | Access |
|---|---|---|---|
| `AlphaGenome_atlas_lookup_variant` | Precomputed AVI_SCORE (unified AlphaGenome + AlphaMissense impact score) + per-track scores for a known SNV — no live model run | genome-wide precomputed | hosted API — needs `ALPHA_GENOME_API_KEY` (same key, higher query rate) |
| `AlphaGenome_score_variant` | Δ across RNA-seq / ATAC / CAGE / splice tracks (frontier accuracy, single-base) | up to 1 Mb | hosted API — needs `ALPHA_GENOME_API_KEY` |
| `run_enformer_variant_effect` | Δ across 5,313 human tracks (expression, chromatin, TF binding) | 196 kb | remote MCP server |
| `run_borzoi_variant_effect` | Δ in RNA-seq coverage (expression / polyA / splicing emphasis) | 524 kb | remote MCP server |
| `run_chrombpnet_variant_effect` | Δ in chromatin accessibility (ATAC / DNase), base-resolution | ~2 kb | remote MCP server |
| `Evo2_score_variant` | Genome-foundation-model delta log-likelihood; covers coding **and** non-coding | up to 1 Mb | hosted NIM — needs `NVIDIA_API_KEY` |

**Reading the score:** these return Δ (alt − ref) effect sizes, *not* calibrated pathogenicity probabilities. Record the deltas per tissue-relevant track as raw facts; whether they support or oppose pathogenicity is decided in the unified ACMG skill -- no direct code mapping is applied here. Rank or calibrate against known regulatory variants rather than applying an absolute cutoff. `AlphaGenome_atlas_lookup_variant`'s AVI_SCORE differs in form -- it is a precomputed unified impact score (fusing AlphaGenome's regulatory signal with AlphaMissense's coding model) rather than a per-track Δ -- but it is still not a clinically calibrated pathogenicity probability: record it as a raw prediction fact, corroborate it with other evidence, and let the unified ACMG skill decide its weight.

**Which to pick:** for a known single-nucleotide variant, check `AlphaGenome_atlas_lookup_variant` first — it's a precomputed database lookup (much cheaper than a live call) covering all ~9B possible human SNVs. For indels, or when you need the full per-track breakdown or a custom sequence, fall back to `AlphaGenome_score_variant` (broadest live readout, longest context, frontier accuracy); `run_enformer_variant_effect` / `run_borzoi_variant_effect` are the named, self-hostable equivalents (Enformer for general regulation, Borzoi when expression/splicing is the question); `run_chrombpnet_variant_effect` when the hypothesis is specifically chromatin accessibility; `Evo2_score_variant` as a sequence-only check that also works on coding variants. If no key/server is provisioned, fall back to the ChIPAtlas/ENCODE annotation above and note the predictive gap rather than guessing.

**Inputs:** `AlphaGenome_atlas_lookup_variant`/`AlphaGenome_score_variant` both take `chromosome` + `position` + `reference_bases`/`alternate_bases` (Atlas additionally takes `scorers`, default `["AVI_SCORE"]`; score_variant takes `output_type`/`sequence_length`); `Evo2_score_variant` takes a DNA window as `sequence` + `position` + `alternate` (point substitution) or `ref_sequence`/`alt_sequence`, plus optional `model` (`evo2-40b` default, `evo2-7b` faster); the Enformer/Borzoi/ChromBPNet remote tools take the variant locus and score the change over their output tracks.

## Phase 2.9: Short-Circuit Check

Before a fresh assessment, check whether the variant already has an expert
panel classification in ClinVar. Use `MyVariant_query_variants` with the
rsID or HGVS notation — the `clinvar` field includes clinical
significance, review status, and RCV records. Two distinct requests:

- **The user asks what expert conclusions exist**: retrieve and cite them
  directly with attribution (source, review status, date) — this is
  reporting someone else's answer, not classifying.
- **The user asks for this workflow's (re-)evaluation**: still enter the
  unified ACMG flow in
  `tooluniverse-acmg-variant-classification`; existing expert conclusions
  are context attributed alongside the calculator's result, never a
  substitute for it.

## Phase 3: Computational Predictions

**Primary approach:** `MyVariant_query_variants` with `fields=dbnsfp,clinvar,cadd,gnomad_genome` retrieves 15+ predictor scores (SIFT, PolyPhen, CADD, REVEL, AlphaMissense, MetaRNN, FATHMM, GERP, PhyloP, etc.) in a single call. This is usually sufficient.

**REVEL/AlphaMissense fallback**: If `MyVariant_query_variants` returns no `dbnsfp` block, use the dedicated tool:
1. **`MyVariant_get_pathogenicity_scores`** (PREFERRED FALLBACK) — returns REVEL, AlphaMissense, SIFT, PolyPhen2, MetaRNN, GERP, PhyloP, and more in a single call with pre-configured dbnsfp fields. Input: `variant_id` (rsID or HGVS genomic).
2. `CADD_get_variant_score` (PHRED 0-99) — works for most variants
3. `AlphaMissense_get_variant_score` (0-1, needs UniProt ID) — missense only
4. `EVE_get_variant_score` (0-1) — missense only
5. `EnsemblVEP_annotate_hgvs` (VEP with colocated variants) — includes SIFT/PolyPhen
6. If REVEL is still unavailable, note this as a limitation and record the raw CADD / SIFT / PolyPhen scores as material. REVEL absence does not prevent evidence collection.

Code assignment: NEVER by predictor agreement. The ACMG code and strength come from a pre-specified calibrated tool under the unified ACMG skill's SVI_REFERENCE.md; concordance among uncalibrated predictors is context, not evidence.

See `ACMG_CLASSIFICATION.md` for thresholds.

## Phase 4: Structural Analysis (VUS/Novel Missense)

Tools: `PDBe_get_uniprot_mappings`, `NvidiaNIM_alphafold2` *(requires NVIDIA_API_KEY env var; free key at build.nvidia.com)*, `alphafold_get_prediction` (param: `qualifier`, e.g., UniProt accession), `InterPro_get_protein_domains`, `UniProt_get_function_by_accession`

Workflow: Get structure -> map residue -> assess domain/functional site -> predict destabilization.

> **AlphaFold size limitation**: Very large proteins (>2,700 aa, e.g., BRCA2 at 3,418 aa) may not have AlphaFold predictions via the standard API. Fall back to published structural studies or `PDBe_get_uniprot_mappings` for experimental structures.

## Phase 4.2: Mechanism of Effect (VUS missense, ESMC-6B SAE)

AlphaMissense / REVEL / CADD give a pathogenicity score but no mechanism. When you need to answer "**how** does this variant disrupt protein function" — e.g. for VUS write-ups, clinical reports, or to triangulate a discordant predictor consensus — use the ESMC-6B Sparse Autoencoder to identify which interpretable protein-language-model features the mutation disrupts.

**One-call mechanism summary** (recommended starting point):
```python
mech = tu.tools.ESM_explain_variant_mechanism(
    sequence=wt_aa_sequence,   # full reference protein sequence
    position=600,              # 1-indexed
    ref_aa="V",
    alt_aa="E",
    top_k_features=5,          # describe top 5 lost + top 5 gained
)
# mech["data"]["mechanism_summary"] e.g.:
#   "Disrupted feature categories (lost): catalytic=2, ligand-binding=1;
#    Induced feature categories (gained): structural-stability=1"
```

Returns `mechanism_summary`, per-feature lost/gained tables, and category aggregates. Use the category aggregate to support or qualify the pathogenicity verdict in the report:
- `catalytic` / `ligand-binding` / `ptm` lost → record as mechanistic context for the unified assessment
- `secondary-structure` / `structural-stability` gained on a stable WT region → mechanistic basis for "destabilizing" claim
- No interpretable change at top-K → does not weaken AlphaMissense alone, but flag for caution

**When you have a saturation question** (e.g. "score all 19 substitutions at residue 600 to find the most disruptive"): use `ESM_score_variant_sae_batch` — 1 Forge call for the reference + 1 per variant, instead of 2 per variant.

**When the region is what matters** (e.g. "what's the SAE signature of the kinase activation loop, residues 754-771"): use `ESM_get_region_sae_features` then `ESM_describe_sae_feature` on the top hits.

**Requires**: `ESM_API_KEY` env var (free non-commercial token at https://forge.evolutionaryscale.ai) and `pip install 'esm @ git+https://github.com/evolutionaryscale/esm@ee891c52'` (SAE support is on an unmerged feature branch — PyPI esm 3.2.x does NOT include SAEConfig). License: EvolutionaryScale Cambrian Inference License — non-commercial use only.

## Phase 4.5: Expression Context

Tools: `CELLxGENE_get_expression_data`, `CELLxGENE_get_cell_metadata`, `GTEx_get_median_gene_expression`

Confirms gene expression in disease-relevant tissues; record expression breadth as raw context -- phenotype-specificity assessment (PP4) happens in the unified ACMG skill.

## Phase 5: Literature Evidence

Use `ACMG_search_variant_literature` with gene aliases and coding and
protein synonyms. Follow the specialist workflow for cohort searches,
figure and table review, supplementary files and duplicate patients.
Always show 已报道文献 in the final answer and report. Preserve every
`reported_literature` record even when the paper contributed no points.
Explain the reason, unresolved coverage and any overlap between sources.

Tools: `PubMed_search_articles`, `EuropePMC_search_articles`, `BioRxiv_list_recent_preprints`, `MedRxiv_get_preprint`, `openalex_search_works`, `SemanticScholar_search_papers`

Always flag preprints as NOT peer-reviewed.

## Phase 6: ACMG Classification (germline small variants -> single unified flow)

For any germline small variant, classification runs in the
`tooluniverse-acmg-variant-classification` skill -- one flow shared by every
entry point: confirm variant and scope -> query and confirm the applicable
ClinGen CSpec (`ClinGen_resolve_cspec`, including same-version official
materials) -> collect and validate facts -> evaluate all 28
criteria (per that skill's `SVI_REFERENCE.md`) -> check dependencies and
double counting -> call `ACMG_calculate_classification` -> present its output
verbatim. Use `ACMG_assess_ps4_lrcalc` for sourced case-control carrier counts before the initial 28-item calculation; use `ACMG_recalculate_classification` only for complete per-criterion replacements in an already valid request. Do not compute classifications, point totals, or thresholds inline
here. PP5/BP6 are retired; ClinVar/VCEP conclusions are attributed separately
and never scored. When a specification pauses the calculator
(`needs_review`), report the reasons -- never silently fall back to generic
classification.

### Gene-Specific Population Frequency Thresholds

Record ancestry-specific allele frequencies and disease prevalence as raw
facts. BS1/BA1/PM2 thresholds are gene- and disease-specific and are
decided in the unified ACMG skill (disease-aware maximum credible
frequency, Whiffin 2017 framework) -- no fixed cutoff or heuristic is
applied at collection time.


### Handling Conflicting Evidence: Functional vs Epidemiological

When a biochemical assay shows damage but population/epidemiological data
shows no disease association, record both sides as facts and let the
unified ACMG skill weigh them under the applicable specification:

1. **Functional side**: the assay's result, study subjects, sample size,
   statistical outcome, and validation quality (known pathogenic AND
   benign controls, replication) -- raw material for PS3/BS3 under the SVI
   validation framework.
2. **Epidemiological side**: cohort/case-control design, population,
   sample size, and association statistics, recorded as returned.
3. **The conflict itself**: state the two results side by side (assay X
   shows [result]; study Y with N cases found [result]). Which line of
   evidence prevails for classification is decided by the unified ACMG
   skill per the applicable specification -- this skill records, it does
   not rank.
4. **Hypomorphic variants**: a genuine partial reduction of function is
   biological context worth recording; it is not itself a classification
   decision.

### CSpec and VCEP Specifications Take Precedence

Applicable Released CSpec specifications override the generic rules for
their genes, and their candidate adjudication flow (including
unresolved-scope candidates and material completeness) is maintained ONCE
in the unified ACMG skill -- see its `SKILL.md` step 2. This skill's job
ends at collecting the specification material and handing off through
`ClinGen_resolve_cspec(gene=..., mondo_id=..., inheritance_id=...)`. Apply the
specialist's field map. Use `released_spec_found` for a resolved receipt or
`no_released_spec` with `specification: null` for a verified `no_applicable_spec`
receipt. Carry `resolution_id` and `combination_method` into `rule_context`,
and `scene.gene`, `scene.mondo_id` and `scene.inheritance_id` into
`variant_context.gene`, `.disease` and `.inheritance_mode`. For a resolved
receipt, fill `specification.id`, `.version` and `.source_url` from `spec_id`,
`version` and `sources.official_page`. Use the same-version official VCEP
label for `specification.vcep`. Check `rule_set_id` against the calculator's
`resolution.rule_set_id` when returned. Stop formal classification when the
resolver cannot establish the applicable specification.

### Predictor Use

Record raw predictor results as returned. Tool selection and calibrated
thresholds follow the unified ACMG skill's `SVI_REFERENCE.md` (one
pre-specified tool, chosen before seeing results) -- do not change the
assessment plan after seeing scores, and do not decide PP3/BP4 here.

### Tool Failure Fallbacks

If a primary tool fails, use these alternatives:
- **ClinVar_search_variants returns 0 results**: Use `MyVariant_query_variants` with rsID or HGVS — the `clinvar` field in MyVariant is more reliable for variant lookup than NCBI Entrez search
- **gnomad_search_variants fails**: Use `EnsemblVEP_annotate_hgvs` which includes gnomAD frequency via colocated variants
- **CADD_get_variant_score fails**: CADD PHRED is also available in the `dbnsfp` block from MyVariant
- **AlphaFold prediction unavailable** (large proteins >2700aa): Use `PDBe_get_uniprot_mappings` for experimental structures

---

## Special Scenarios

**Novel Missense VUS**: collect same-residue variants, structure, and domain context as raw facts; PM5/PM1/PP3 are assessed in the unified ACMG skill.

**Truncating Variant**: collect LoF mechanism evidence, NMD expectation, and isoform context; PVS1 strength comes from the SVI decision tree in the unified ACMG skill.

**Splice Variant**: run SpliceAI and record canonical-splice distance and in-frame skipping potential as facts; PP3/BP7/PVS1 assignment follows the calibrated splicing rules in the unified ACMG skill.

---

## Output Structure

For a germline small-variant classification report, lead the first heading and
first paragraph with the calculator outcome. Show the exact classification and
`total_score` when returned. On `needs_review`, report `classification: null`
and say that no total score was returned. Include provisional points or
per-criterion contributions only when returned. If the run obtained no
calculator result, state that first. Only a `computed` receipt supplies this
workflow's classification.

Keep every external classification and its associated score in the section
titled exactly `外部专家组结论（引用）`. Write each assertion with the source as the
subject and cite it. These rules override the output examples in `EXAMPLES.md`
and the placement of clinical database classifications in `CHECKLIST.md`.

```markdown
# Calculator outcome: [computed, classification: {classification}, total_score: {score} if returned | needs_review, classification: null | no calculator result this run]

[State the outcome first. On a pause, give `needs_review` and `classification: null`, and state that no total score was returned. For a computed result, copy the exact classification and any returned total_score. If the call did not return a result, say so.]

## Calculator details and review reasons
## 1. Variant Identity
## 2. Population Data
## 3. Clinical Database Evidence
## 4. Computational Predictions
## 5. Structural Analysis
## 已报道文献

| 文献及 PMID 或 DOI | 原文位置与核验状态 | 患者数 | 表型 | 结局与随访 | 重复报道或病例关联 | 是否计分、对应规则及理由 |
|---|---|---|---|---|---|---|
| [citation] | [table, row, figure or supplement] | [affected cases or unknown] | [as reported] | [time point or unknown] | [linked sources or uncertain] | [yes/no/undetermined and why] |
## 7. ACMG Evidence Assessment
## 外部专家组结论（引用）

[Attribute each external classification and any accompanying score to its source.]

## Clinical Recommendations [omit unless the calculator returned computed]
## Limitations & Uncertainties
## Data Sources
```

File naming: `{GENE}_{VARIANT}_interpretation_report.md`

---

## Clinical Recommendations

Class-based recommendations require a `computed` receipt and must follow its
classification. On `needs_review` or without a calculator result, use
Limitations & Uncertainties to explain the evidence needed to proceed.

If no calculator receipt is obtained, use the specialist’s complete
“Calculator unavailable report” layout. For a paused result, use the opening
for that status from the specialist’s “Present the result” step. Cite any
external class in source-attributed sentences under
`外部专家组结论（引用）`. Before sending, remove clinical adoption
language anywhere in the report, including the external section. This
includes `临床报告可采用` and `最终建议分类` even when a source is cited.

**Pathogenic/Likely Pathogenic**: Enhanced screening, risk-reducing options, drug dosing adjustment, reproductive counseling, family cascade screening.

**VUS**: Do not use for medical decisions. Reinterpret in 1-2 years. Pursue functional studies and segregation data.

**Benign/Likely Benign**: Not expected to cause disease. No cascade testing needed.

---

## Quantified Minimums

| Section | Requirement |
|---------|-------------|
| Population frequency | gnomAD overall + at least 3 ancestry groups |
| Predictions | At least 3 computational predictors |
| Literature search | At least 2 search strategies |
| ACMG codes | All applicable codes listed |

---

## Cross-Skill References

For amino acid properties at variant position, run: `python3 skills/tooluniverse-sequence-analysis/scripts/amino_acids.py --type amino_acid --code X`

---

## References

- `ACMG_CLASSIFICATION.md` - Evidence codes, classification algorithm, prediction thresholds, structural/regulatory impact tables
- `CODE_PATTERNS.md` - Reusable code patterns for each workflow phase
- `CHECKLIST.md` - Pre-delivery verification
- `EXAMPLES.md` - Sample interpretations
- `TOOLS_REFERENCE.md` - Tool parameters and fallbacks
