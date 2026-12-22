# SVI Reference — Applying the 28 ACMG/AMP Criteria

Companion to `SKILL.md`. For each criterion: the facts you must hold before
marking it `met`, when it applies, how strengths adjust, what excludes it or
forbids double counting, and the governing source.

**Precedence:** an applicable Released CSpec/VCEP specification overrides
this file for that gene. Where no generic rule exists, this file says so —
never invent a threshold to fill the gap. The full rule-precedence table
and the status-semantics table are maintained once, in the companion
`SKILL.md` (workflow steps 2 and 4); this file keeps only the per-criterion
rules.

**Sources & versions** (as indexed by the ClinGen variant-classification
guidance page, checked 2026-09): Richards et al. 2015 (ACMG/AMP original);
Tavtigian et al. 2020 (point system; points: Supporting ±1, Moderate ±2,
Strong ±4, VeryStrong ±8; thresholds ≥10 P / 6–9 LP / 0–5 VUS / −6..−1 LB /
≤−7 B); ClinGen SVI working-group recommendations per criterion below.
Per-gene specifications carry their own version — record the CSpec id and
version in `rule_context` and in each `rule_refs` entry.

Primary SVI documents behind these rules (every numeric table verified
against source text on 2026-09-09 — none from memory):

- **PVS1** — SVI decision tree: Abou Tayoun et al. 2018 (PMC6185798);
  splicing/RNA extensions Walker et al. 2023 (PMC10357475).
- **PS2/PM6** — SVI "Recommendation for de novo Criteria (PS2 & PM6)"
  **v1.1** (approved 2018-03-18, updated 2021-05-05): per-proband points
  2/1/0.5/0.25 by phenotype class × parentage; combined 0.5/1/2/4 →
  Supporting/Moderate/Strong/VeryStrong.
- **PS3/BS3** — Brnich et al., Genome Medicine 2020 (PMC6938631): strength
  from zero by validation (≤10 controls → Supporting; ≥11 → Moderate;
  OddsPath >2.1/>4.3/>18.7/>350 pathogenic ladder; benign capped at
  Strong).
- **PM2** — SVI PM2 recommendation **v1.0** (approved 2020-09-04): apply at
  Supporting (PM2_Supporting).
- **PM3** — SVI PM3 recommendation **v1.0** (approved 2019-05-02, official
  PDF): per-proband 1.0/0.5/0.25/0 by phase × other-variant class
  (phase-unknown splits P 0.5 / LP 0.25); combined 0.5/1/2/4 →
  Supporting/Moderate/Strong/VeryStrong; affected proband, PM2 rarity of
  both variants, and anti-circular classification required.
- **PP1/BS4/PP4** — Biesecker et al., AJHG 2024;111:24–38 (online
  2023-12, PMC10806742, doi:10.1016/j.ajhg.2023.11.009): co-segregation
  points per individual by inheritance model; PP4 diagnostic-yield points
  (fractional; submit raw table values via the calculator's svi_points);
  locus evidence (PP1+PP4) capped at +5.0 (clamped with disclosure when
  svi_points is used, integer breaches pause; enforced by the calculator);
  BS4 non-segregation = −4.0 (AD / AR-homozygous / X-linked).
- **PP3/BP4** — Pejaver et al., AJHG 2022 (PMC9748256): one pre-specified
  calibrated tool; exact intervals in the PP3 entry; PP3+PM1 summed
  strength ≤ Strong (enforced by the calculator); splicing thresholds from
  Walker et al. 2023 (SpliceAI ≥0.2 / ≤0.1).
- **PP5/BP6** — Biesecker & Harrison, Genet Med 2018 (PMC6709533):
  discontinue use entirely.
- **BA1** — Ghosh et al., Hum Mutat 2018 (PMC6188666) + the SVI BA1
  exception list (July 2018): >5% stand-alone benign; enumerated exceptions;
  lower gene-specific thresholds via defined criteria.
- **No SVI criteria-specific recommendation exists for PS4, PM1, BP5,
  PS1, or PM5** in the guidance index cited here. Their generic
  applicability comes from ACMG/AMP 2015 and the additional published
  routes cited in their entries. An applicable specification takes
  precedence. Absence of a specification does not disable a generic
  criterion; non-default thresholds or strengths require an explicit
  supporting basis.

## Status semantics

The six record statuses (`met` / `not_met` / `not_assessed` /
`not_applicable` / `needs_review` / `deprecated`) are defined once in the
companion `SKILL.md` (workflow step 4). Only `met` scores; unknown ≠ not
evaluated ≠ not applicable ≠ not met.

## Cross-cutting rules

- **One fact, one code.** Every scoring fact gets a stable `evidence_ids`
  entry. The same fact under two codes → the calculator pauses with
  `duplicate_scoring_facts`. Different facts from one paper are fine.
- **Direction conflict.** Positive and negative points sum (Tavtigian 2020);
  BA1 vs any pathogenic `met` → pause, not arithmetic.
- **Strength modifiers must be rule-backed.** Upgrade/downgrade only per SVI
  guidance or the applicable specification, citing the rule in `rule_refs`.
- **Default strengths** — PVS1 VeryStrong; PS*/BS* Strong; PM* Moderate;
  PP*/BP* Supporting; BA1 StandAlone (separate path). Codes may run at
  non-default strengths only with the citations above.
- **Literature facts are read, not located.** A table counted as evidence was
  parsed with `EuropePMC_get_full_text` (`table_id`, every page through
  `next_row_offset`, headings and footnotes included). A table that is only
  listed, only a `kind`/`locator` entry, a supplementary file whose locator was
  never fetched and parsed, or a row with a truncated cell is uncovered: a
  gap, never a source. Cite the table id and the row's own label.

---

## Pathogenic criteria

### PVS1 — null variant in a LoF-mechanism gene (VeryStrong default)
- **Facts required:** (1) variant type predicted loss-of-function (nonsense,
  frameshift, canonical ±1/±2 splice, start-loss, single/multi-exon deletion);
  (2) LoF is an established disease mechanism for the gene (ClinGen dosage
  sensitivity / validity curations, gnomAD LOEUF/pLI, literature); (3) the
  clinically relevant transcript(s) (MANE Select/Plus Clinical; VCEP-defined
  isoform) — consequence must be established on the transcript used;
  (4) NMD expectation (premature termination codon NOT in the 3'-most exon
  or the 3'-most 50 bp of the penultimate exon → NMD expected); (5) known
  rescue/alternative transcripts or exon skipping preserving the reading
  frame; (6) for NMD-escaping variants: whether the removed C-terminal
  region is critical (experimental/clinical evidence, pathogenic variants
  downstream).
- **Strength assignments (SVI decision tree, Abou Tayoun et al. 2018):**
  - **VeryStrong** — nonsense/frameshift/canonical-splice frameshift with NMD
    predicted; whole-gene deletions (given LoF mechanism).
  - **Strong** — NMD escape WITH evidence the C-terminal region is critical;
    or NMD escape removing >10% of the protein; duplications with unknown
    insertion site predicted to cause frameshift/NMD (one step down).
  - **Moderate** — NMD escape, no domain criticality evidence, <10% of the
    protein removed; start-codon loss with no alternative transcripts AND
    pathogenic variant(s) reported 5' of the next downstream in-frame start.
  - **Supporting** — start-codon loss with no alternative start codons AND
    no pathogenic variants upstream of the new methionine.
  - **Not applicable at any strength** — LoF not an established disease
    mechanism; the exon is missing from an alternate biologically relevant
    transcript; the exon is enriched for high-frequency LoF variants in the
    general population; whole-gene tandem insertion.
- **In-frame splice reconstitution is assessed, never blanket-excluded
  (Abou Tayoun et al. 2018; Walker et al. 2023):** a nearby (±20 nt)
  consensus splice sequence that could reconstitute in-frame splicing is
  NOT by itself a Not-applicable condition. Work through the plausible
  outcomes (cryptic-site in-frame transcript, exon skipping, in-frame
  deletion) on the relevant transcript — maintaining the reading frame
  does not equal rescued protein function. Check whether the in-frame
  product removes or disrupts a critical region, a substantial fraction
  of the protein (>10%), or established functional residues, and assign
  PVS1 at the strength the decision tree gives for that outcome (e.g.,
  in-frame loss involving a critical region → Strong). In the GENERIC
  decision tree, an in-frame loss removing ≤10% of the protein from a
  non-critical region is **Moderate**; a Supporting assignment for such
  a loss requires its own applicable SVI/gene-rule basis, not the
  generic tree alone. Rescue-based Not-applicable DOES NOT require a
  variant-specific RNA or protein experiment as a universal gate: a
  naturally occurring rescue transcript documented with sourced
  evidence, or a splice site predicted to preserve function under the
  applicable SVI/gene rules (for example a functional GC-AG donor
  predicted by the framework's criteria), can take the N/A path on that
  sourced basis — but an UNSUPPORTED rescue conjecture alone never
  justifies N/A. When several outcomes are plausible and unresolved, use
  the LOWEST applicable outcome among them — the lowest tree-supported
  strength, or N/A when the rescue conditions above are actually met by
  the sourced evidence.
- **Splicing overlay (Walker et al. 2023):** canonical ±1/2 variants follow
  the gene-specific tree (some do not alter splicing → PVS1_N/A); RNA assays
  confirming aberrant splicing give **PVS1 at the strength the tree assigns
  for the confirmed transcript outcome — not PS3**; RNA-confirmed aberrant
  splicing replaces predictive PP3/BP4 for that variant.
- **Exclusions/double counting:** a frameshift also changing protein length
  is covered by PVS1 when LoF holds — do not also take PM4 for the same
  fact. **Never assign PVS1 at any strength before the LoF mechanism itself
  is established.**
- **Protein features are pointers
  (`UniProt_get_features_by_accession`):** read Region, Motif and Natural
  variant features on the accession of the isoform the variant affects. A
  Region or Motif that a removal overlaps tells you what to examine for
  criticality; it does not establish it, and overlapping one is not PVS1 at
  any strength. A Natural variant entry is a report of another variant, not a
  classification.
- **Source:** ClinGen SVI PVS1 decision tree (Abou Tayoun et al. 2018,
  PMC6185798); splicing extensions Walker et al. 2023 (PMC10357475); gene
  specifications override (e.g., MYOC CSpec marks PVS1 not applicable).

### PS1 — same amino-acid change as an established pathogenic variant (Strong)
- **Facts:** reference variant with the same protein change (different
  nucleotide), its pathogenicity established (expert panel / equivalent),
  same transcript and residue. The amino-acid-change identity itself is
  read from the sequence-level consequence annotation of both variants —
  a protein functional assay is NOT a precondition for establishing that
  the two nucleotide changes produce the same amino-acid change; what
  must be established (not merely predicted) is the reference variant's
  pathogenicity.
- **Reference classification verified current:** read the reference
  variant's classification from the latest ClinVar record — request by the
  bare numeric variation ID without a version. A versioned request reads one
  historical version, and a version that cannot be verified is unknown:
  neither is a current classification (`SKILL.md`, step 3b).
- **Splice-mechanism check (required on the protein-comparison path):**
  verify that neither the reference variant nor the variant under
  evaluation acts through altered splicing. If the reference variant's
  pathogenicity operates through a splicing mechanism (e.g., cryptic-site
  activation confirmed by RNA), the shared amino-acid annotation alone
  does not establish PS1: the variant under evaluation must be shown to
  carry the corresponding splice effect — protein-level identity never
  substitutes for this mechanism check (Walker et al. 2023). When the
  shared consequence IS an established splicing effect, judge the
  comparison under the splicing framework (Walker et al. 2023) instead of
  the plain amino-acid path.
- **Exclusions:** reference variant VUS/LB/B → PS1 does not apply (do not
  score it); nucleotide-level identity is not required, but protein-level
  identity is; reference variant pathogenic through splicing without a
  corresponding splice effect in the variant under evaluation → this
  protein-comparison PS1 does not apply.
- **Same reference, one comparison:** a single reference variant can
  establish at most one of PS1 (same amino-acid change) and PM5
  (different amino-acid change at the same residue) — the same observed
  change cannot be both "identical to" and "different from" the change
  under evaluation, so score only the code the fact supports. Two
  different reference variants (different `reference` values or
  `evidence_ids`) do not by themselves prove the two codes are
  independent evidence: check the applicable specification's combination
  guidance before letting both stand. This is not a claim that SVI
  forbids PS1+PM5 in general — where a specification addresses the
  combination, follow it.
- **Source:** ACMG/AMP 2015 original criterion; the splice-mechanism
  boundary for protein comparisons follows Walker et al. 2023
  (PMC10357475); specifications may define additional combinations (e.g.,
  MYOC defines PM5_Strong paths and PP3 caps).

### PS2 / PM6 — de novo (SVI point system, replaces fixed strengths)
- **Facts:** every proband with a de novo observation, each with (1) parental
  relationships confirmed by testing vs assumed, (2) phenotype consistency
  class, (3) parents tested for the variant — untested parents score 0 points.
- **SVI v1.1 points per proband (approved 2018-03-18, updated 2021-05-05):**

| Phenotype | Confirmed parentage | Assumed parentage |
|---|---|---|
| Highly specific for the gene | 2 | 1 |
| Consistent, not highly specific | 1 | 0.5 |
| Consistent, not highly specific + high genetic heterogeneity | 0.5 | 0.25 |
| Not consistent with the gene | 0 | 0 |

- **Combined points → strength:** 0.5 **Supporting**; 1 **Moderate**; 2
  **Strong**; 4 **VeryStrong**. These internal de novo points are NOT the
  Tavtigian 2020 classification points (the source states this explicitly).
  Example from the recommendation: one confirmed de novo with a highly
  specific phenotype = 2 points → Strong.
- **Additional rules:** X-linked — a variant de novo in an unaffected carrier
  mother with consistent family history still counts; autosomal recessive
  without a second P/LP variant identified → decrease one level; apparent
  germline mosaicism requires confirmed parentage; PS2 and PM6 may be
  recorded under either code (many VCEPs combine them under PS2).
- **Record:** per-proband count, confirmation status, phenotype class in
  `rationale`/`evidence_ids`; insufficient family information →
  `needs_review` with the gap stated (never assume de novo from one affected
  child).
- **Facts must be visible to preflight:** a `met` PS2/PM6 record carries
  `source_facts` whose `observation_type` shows the parental testing
  (`parental_testing`), the parentage status (`parentage_confirmation`) and
  the phenotype class (`phenotype_specificity`), per proband.
  `ACMG_validate_evidence` answers `de_novo_support_needs_review` while one
  is missing; that is a prompt to verify the original report under SVI v1.1,
  never a score. Observation identifiers that look alike for one subject
  under two criteria raise `possible_duplicate_observation`: compare the
  original records, since one fact scores under one code only.
- **Source:** ClinGen SVI, "Recommendation for de novo Criteria (PS2 & PM6)"
  v1.1.

### PS3 — functional evidence for pathogenicity (validation-driven strength)
- **Facts:** the assay result; the assay's validation record — positive and
  negative internal controls, technical/biological replicates, and known
  pathogenic AND known benign variant controls whose clinical classification
  was established **independently of functional data** (controls may be
  assembled across instances of the same assay class; gnomAD variants above
  BA1/BS1 frequencies can serve as benign controls).
- **Strength starts at ZERO and escalates only with validation** (SVI
  functional framework, Brnich et al. 2020):
  - without both control types and replicates → no evidence (unless
    thresholds are extremely well understood)
  - **≤10 total validation controls → at most Supporting**
  - **≥11 total validation controls (≤1 indeterminate readout) → Moderate**
  - with formal statistical validation, the **OddsPath** ladder applies:
    >2.1 Supporting; >4.3 Moderate; >18.7 Strong; **>350 VeryStrong**
- **BS3 mirror:** OddsPath <0.48 Supporting; <0.23 Moderate; <0.053 Strong;
  **benign evidence is capped at Strong** (no benign VeryStrong tier).
- **Multiple/conflicting assays:** consistent results → apply the strength
  of the most well-validated assay; conflicting → the assay that better
  matches the disease mechanism and is better validated overrides; at equal
  validation with conflicting results, use NO functional evidence. Combining
  evidence across different assay classes has no SVI consensus — the concern
  is double-counting the same functional fact.
- **RNA-splicing assays are NOT PS3/BS3** — they feed PVS1/BP7 per the
  splicing framework (Walker et al. 2023).
- **Double counting:** one assay → one code, never PS3 and PM1 from the
  same assay fact. Conflicting functional and epidemiological evidence is
  not resolved by category: record the quality, validation, disease
  mechanism relevance, and applicability of each side separately;
  a substantive unresolved conflict goes to `needs_review` rather than
  one class of evidence automatically winning.
- **Source:** Brnich et al., Genome Medicine 2020 (PMC6938631); gene
  specifications list pre-validated assays.

### PS4 — case–control enrichment (no SVI criteria-specific recommendation)

Display every variant publication in 已报道文献. A paper may describe a
relative, repeat a case, or contribute follow-up without contributing an
independent proband. Record these distinctions alongside the locator and
the scoring rationale. Apply the eligibility rules below separately.

- **No SVI criteria-specific recommendation exists for PS4** (checked
  against the ClinGen guidance index). Two quantitative routes:
  - **ClinGen curation SOP default:** prevalence in affected vs controls
    significantly increased with **odds ratio > 5.0 and a confidence
    interval excluding 1.0** (adequate power and matching).
  - **PS4-LRCalc** (Rowlands et al. 2024, JMG, PMC11503184): case/control
    counts → likelihood ratio (association hypothesis, e.g. OR ≥ target,
    vs non-association, OR ≤ 1) → **exponent points on the base-2.08 log
    ladder — identical to the Tavtigian 2020 point values** (LR ≥2.08 → 1;
    ≥4.33 → 2; ≥18.72 → 4; ≥350.4 → 8; benign mirrors ≤0.48/0.23/0.053/
    0.00285 → −1/−2/−4/−8). Configured for **autosomal dominant
    heterozygous** variants; **a single case observation (n=1) may not
    drive PS4**; use the CI-conservative options (lower 70–95% CI for the
    association target, upper CI for the null) when data are thin; EPs from
    independently ascertained series sum. The 2015 framework capped PS4 at
    Strong; LRCalc permits stronger allocation where the data support it.
  - VCEP specifications frequently define proband-count tables — the
    specification's numbers replace any default.
- **Not to be double counted with PP4:** the same proband counts for PP4 or
  PS4, never both (Biesecker et al. 2024). Whether the two proband sets
  are independent is a case-level fact YOU verify in the workflow — the
  calculator no longer pauses on a bare PP4+PS4 both-met. Three states:
  **confirmed independent** (distinct probands, families, or fact
  identities — different papers or different `evidence_ids` alone do not
  prove independence) → both codes may stay `met` and score normally;
  **independence unknown** → carry the question in `blocking_issues`
  (the calculator then pauses via `blocking_issues_present`); **confirmed
  overlap** (the same probands drive both codes) → assign the shared
  cases to ONE code, re-evaluate the other from its remaining
  independent support, and record `not_met` with a rationale when no
  independent support remains. Sharing an `evidence_ids` fact between
  the two codes still flags `duplicate_scoring_facts`.
- **Exclusions:** population stratification, ascertainment bias; conflicting
  studies → `needs_review`.
- **Source:** ClinGen variant curation SOP; Rowlands et al. 2024
  (PMC11503184); specifications override.

### PM1 — mutational hotspot / critical functional domain (Moderate by default)

- **Basic applicability:** Under ACMG/AMP 2015, PM1 applies when the
  variant lies in a mutational hotspot and/or a critical, well-established
  functional domain without benign variation. The default strength is
  **Moderate**.
- **No specification prerequisite:** An applicable VCEP/CSpec is not
  required for the generic rule. A formal quantitative domain-depletion
  analysis is not a universal prerequisite for default Moderate strength.
- **Evidence:** Document the region, its boundaries, the variant's
  location, its established hotspot or critical-domain relevance, and
  the evidence supporting absence of benign variation. A domain
  annotation alone is insufficient; `UniProt_get_features_by_accession`
  supplies Region and Motif coordinates in the affected isoform, which is
  the context for a domain claim, not the claim itself. Missing data are
  not evidence of absence.
- **Applicable specifications:** Follow an applicable Released CSpec
  under the precedence rules in SKILL.md; do not infer inapplicability
  merely because no specification exists.
- **Strength adjustment:** Treat a non-default strength as a separate
  decision requiring a documented applicable rule or justified
  calibration. Cite that basis in rule_refs and explain it in rationale.
  Quantitative depletion alone does not automatically authorize a
  strength change. ACMG/AMP and ClinGen SVI have published no official
  PM1 OE thresholds. ACGS 2026 allows local missense depletion to support
  PM1 only alongside independent evidence, such as a clear enrichment of
  pathogenic missense variation or an invariant position in a
  functionally established domain. For regions showing a clear
  enrichment of pathogenic missense variation but some local benign
  variation, and/or where the functional significance of the protein
  domain is not well established, PM1 should typically not be applied
  above Supporting. See the explicit
  [legacy research calibration](#regional-missense-oe-research-calibrations).
- **Status:** Lack of a CSpec or quantitative depletion estimate alone
  must not cause not_met. Follow SKILL.md to distinguish satisfied,
  evaluated-but-unsatisfied, unevaluated, and unresolved conditions.
- **Combination limit:** PP3 + PM1 must not exceed Strong in total
  (4 points in this workflow), following Pejaver et al. 2022.
- **Double counting:** Do not reuse the same fact for PM1 and another
  criterion, including PP2 or PS3. Distinct facts are not duplicates
  merely because they concern one domain or occur in one publication.
- **Sources:** Richards et al. 2015, Table 3 (basic applicability and
  default strength); Tavtigian et al. 2020 (point framework, not PM1
  eligibility); Pejaver et al. 2022 (combination cap); applicable CSpec
  and the cited rule/calibration for any non-default strength.

### PM2 — absent / extremely rare (Supporting by SVI decision)
- **Facts:** gnomAD (and matching ancestry) frequency with callability —
  coverage at the locus, quality; homozygote counts. Use
  `gnomad_get_variant_populations(include_frequency_evidence=true)` and bind
  observation IDs to met frequency criteria. PM2_P or a panel-specific
  frequency strength is used only when its official criterion text and
  same-version location are available; do not normalize it from memory or a
  generic summary.
- **Apply at Supporting (PM2_Supporting) by SVI decision** (v1.0, approved
  2020-09-04): rarity alone does not meet the Moderate odds of
  pathogenicity (≈4.3:1) — 54% of high-quality ExAC variants are singletons.
  Higher strengths only if a specification explicitly states them. Absence
  must be supported by adequate coverage — absent call ≠ absent allele.
  The SVI pairs this downgrade with a new combination rule (VeryStrong +
  Supporting → Likely pathogenic), which the Tavtigian 2020 point system
  reproduces arithmetically (8 + 1 = 9 → LP).
- **Disease-aware frequency:** the disease's maximum credible frequency
  (see BS1) governs BA1/BS1/BS2 decisions, not a flat 0.0001; PM2 is about
  absence/rarity, BA1/BS1 about excess.
- **Exclusions and conflict:** BA1 or BS1 met together with PM2 is a
  frequency conflict. On the manual generic path the calculator reports the
  informational warning `frequency_criteria_conflict` and the arithmetic is
  unchanged; with a population-frequency receipt the same conflict is a hard
  `needs_review`. Either way, report the conflict and resolve which code the
  observations support before relying on the result. Recessive genes:
  ultra-low frequency still applies per the original caveat.
- **Three authorities, in order** (workflow in `SKILL.md`, step 3a): the
  applicable Released CSpec's frequency rule; an explicitly named, approved
  laboratory policy, consulted only when no specification applies; the
  generic ACMG/AMP + ClinGen SVI path. `ACMG_assess_population_frequency`
  applies the first two and returns a receipt only when the assessment is
  `assessed`; `ACMG_calculate_classification` evaluates that receipt again
  against the trusted observations. The 2020 SVI recommendation is the
  generic default and remains what you use when no laboratory policy has been
  approved: assess PM2 by hand at Supporting and cite the source, dataset
  release, measure, observation IDs and frequency interpretation.
- **The 2020 recommendation fixes a strength, not a threshold.** SVI v1.0
  sets PM2 at Supporting. It does not by itself supply the numeric frequency
  cutoff a laboratory applies: a numeric cutoff is a separate, cited decision
  belonging to an applicable specification or to a laboratory SOP, and it is
  never attributed to the 2020 recommendation. A laboratory SOP threshold is a
  different authority from the SVI recommendation: it acts formally only as
  an approved policy with its SOP text, version and scope on record, and it
  never overrides an applicable Released CSpec. A Released CSpec whose
  frequency rule cannot be executed from its material suspends the assessment
  (`frequency_rule_unresolved`); no policy or generic cutoff fills the gap.
- **Draft policies are simulation only.** `lab.ad.strict` and
  `lab.ad.reduced_penetrance` (version `1.0`) are Draft, unapproved
  laboratory SOP examples written for autosomal dominant scenes only. Run
  them with `mode="simulation"` to see how the conclusion would move; their
  receipts are drafts that the calculator refuses
  (`frequency_receipt_invalid`), they are never the basis of a formal
  classification, and naming one in `formal` mode or for another inheritance
  mode returns `frequency_policy_scope_mismatch`.
- **Observation identity:** one assessment uses one set of stored
  observations. The IDs assessed, those in the receipt and those on the met
  record must be identical; an ID is the digest of the stored observation, so
  a refetch with different counts or a different release is a different
  identity and the assessment is repeated. A `rate_limited` lookup yields no
  observation, an indel's detectability stays `uncertain`, and an observation
  of unknown age is not a current statement about the release a rule names.
- **Source:** ClinGen SVI PM2 recommendation v1.0 (2020-09-04).

### PM3 — in trans with a pathogenic variant, recessive (SVI point system)
- **Revised SVI definition:** "For recessive disorders, detected in trans
  with a pathogenic or likely pathogenic variant **in an affected
  patient**" — the proband must be affected.
- **Facts:** each proband observation with (1) phase status (confirmed in
  trans vs unknown — one tested parent carrying only the other allele is
  sufficient confirmation), (2) the other variant's classification, (3)
  rarity of both variants (both must meet PM2 rarity, or PM3 does not
  apply), (4) anti-circularity: the other variant's classification must NOT
  use any evidence from the variant being interrogated.
- **Points per proband (SVI PM3 v1.0, approved 2019-05-02, Table 1):**

| Other variant / observation | Confirmed in trans | Phase unknown |
|---|---:|---:|
| Pathogenic | 1.0 | 0.5 |
| Likely pathogenic | 1.0 | **0.25** |
| VUS (cap 0.5 across such observations) | 0.25 | 0 |
| Homozygous occurrence (cap 1.0 across such observations) | 0.5 per proband | N/A |

- **Combined points → strength (Table 2):** 0.5 **PM3_Supporting**; 1
  **PM3 (Moderate)**; 2 **PM3_Strong**; 4 **PM3_VeryStrong**. A total below
  0.5 does not meet PM3. These are PM3-internal observation points, NOT the
  final Tavtigian 2020 classification points.
- **Phase unknown is not a gap by itself:** when the co-occurrence is
  qualified (affected proband, other variant independently classified
  P/LP, both rare), apply the downweighted phase-unknown values above —
  per-observation arithmetic: phase-unknown P = 0.5 each, so TWO such observations reach 1.0 (Moderate); phase-unknown LP = 0.25 each, so FOUR are needed for 1.0 -- two qualified phase-unknown LP observations total 0.5 = PM3_Supporting, NOT Moderate.
  Keep the criterion at `needs_review` only when the facts themselves are
  missing (no qualified co-occurrence, other variant unclassified, rarity
  unestablished). BP2's phase requirements are separate and unchanged.
- **Source:** ClinGen SVI PM3 recommendation v1.0, approved 2019-05-02
  (official PDF; supersedes the Oza et al. 2018 Table 6a variant, whose
  phase-unknown column did not split P vs LP).

### PM4 — protein-length change in a non-repeat region (Moderate default)
- **Generic definition:** an in-frame deletion/insertion in a non-repeat
  region, or a stop-loss variant — i.e., a predicted protein-length change
  outside recognized repeat/low-complexity regions (repeats per
  UniProt/InterPro). Frameshift and nonsense variants are LoF types assessed
  under PVS1, **not automatically PM4**; a specification may explicitly
  extend PM4 to truncating variants for its gene (MYOC's does) — such an
  extension applies only under that specification, never generically.
- **Mechanism is not a precondition:** PM4 can apply whether or not LoF is
  the gene's established mechanism; uncertain mechanism may justify a
  strength reduction, not exclusion (SVI Q&A 2021-09-23). Judge from the
  specific variant, the mechanism evidence, and the applicable
  specification — never exclude PM4 solely because the gene has a LoF
  mechanism.
- **Double counting with PVS1 (SVI Q&A 2021-09-23):** do NOT apply both
  PVS1 (at any strength) and PM4 to the same variant — pick one. "PVS1 not
  applicable" never converts into "PM4 met" by itself (start-loss with a
  downstream start is a PVS1_Supporting-vs-PM4 choice; evidence that the
  re-initiation product is non-functional raises PVS1 strength instead).
  Stop-loss with nonstop-mediated decay → PM4 is the better fit.
- **Source:** ACMG/AMP 2015; ClinGen SVI Questions & Updates (2021-09-23),
  PVS1/PM4 section; specifications may add region lists or extensions.

### PM5 — different pathogenic missense at the same residue (Moderate default)
- **Facts:** a different amino-acid change at the same residue is
  established pathogenic (protein-level identity on the same transcript);
  reference variant's classification verified current as for PS1: read
  from the latest ClinVar record, requested by the bare numeric variation
  ID without a version. The amino-acid
  annotations are read from sequence-level consequences; no protein
  functional assay is required to establish the annotations themselves.
- **Splice-mechanism check (same boundary as PS1, Walker et al. 2023):**
  verify that the reference variant's pathogenicity is not operating
  through altered splicing and that the variant under evaluation has no
  corresponding splice effect — a different amino-acid annotation never
  skips this check. Reference pathogenic through splicing without a
  corresponding splice effect in the variant under evaluation → this
  missense-comparison PM5 does not apply. When the relevant consequence
  is an established splicing effect, judge under the splicing framework
  instead of the plain missense-comparison path.
- **Exclusions:** reference variant VUS or conflicting → do not apply;
  predicted (not established) pathogenicity never counts.
- **Source:** ACMG/AMP 2015 (PM5 same-residue comparison, with the
  caution that a shared residue/annotation does not by itself transfer
  mechanism); splice-mechanism boundary per Walker et al. 2023;
  specifications may define upgraded paths (e.g., MYOC's PM5_Strong
  combinations with caps).

### PP1 — co-segregation (SVI 2023 point system)
- **Facts:** inheritance model; each genotyped co-segregating relative with
  affection status; penetrance assumption; phase (established by the first
  meiosis — two for autosomal recessive; unaffected parents establish phase
  and are not themselves counted).
- **SVI points per co-segregating individual (Biesecker et al. 2024, Table 3):**
  - autosomal dominant (affected or unaffected): **1.0** each
  - autosomal recessive, affected: **2.0** each; unaffected: **0.4** each
    (+0.4 per additional meiosis beyond five)
  - X-linked recessive male (affected or unaffected): **1.0** each; obligate
    heterozygous females may add
  - unaffected relatives count only under a full-penetrance assumption;
    points attach to the allele — split them if more than one variant
    shares the segregating haplotype
- **Fractional sums are native, not ladder steps:** Table 3 yields 0.4/0.8/
  1.2/1.6 (AR unaffected) and Table 4 tiers 3–3.9 and ≥5 have **no
  single-code strength label**. Submit the raw sum in the record's optional
  `svi_points` (calculator contract: PP1/PP4, status `met`, positive finite
  number); the strength label stays descriptive and the arithmetic comes
  from `svi_points`.
- **Combined tiers (the paper's Table 4):** 0–0.9 not applicable; 1–1.9
  PP1_Supporting or PP4_Supporting; 2–2.9 single Moderate or
  Supporting+Supporting; 3–3.9 Supporting+Moderate combinations only;
  4–4.9 single Strong or Moderate+Moderate; ≥5 Strong+Supporting
  combinations only.
- **PP1 and PP4 are coupled locus evidence:** their points sum and are
  capped at **+5.0** per variant — with `svi_points` the calculator
  CLAMPS the sum at +5.0 and discloses the raw/applied math, per the
  paper's own wording; integer-only encodings that breach +5 pause
  fail-closed (Table 4's legal integer combinations never exceed +5, so
  an integer breach signals a mis-encoded strength). A proband counts
  for PP4 or PS4, never both — the workflow, not the calculator,
  verifies PP4/PS4 proband-set independence (see PS4); with a
  single-potent-locus phenotype (diagnostic yield >90%) PP4 applies at
  the cap and co-segregation adds nothing.
- Insufficient segregation data → `not_assessed`/`needs_review`, never a
  hand-waved PP1.
- **Source:** Biesecker et al., AJHG 2024;111:24–38 (online 2023-12),
  doi:10.1016/j.ajhg.2023.11.009 — ClinGen PP1/BS4/PP4 guidance.

### PP2 — missense-enrichment gene (Supporting default)
- **Facts:** missense variants are a common disease mechanism AND the gene
  has a low rate of benign missense variation.
- **Constraint is supporting information, not a pass/fail gate:** gene
  constraint metrics (e.g., gnomAD missense z-score) must be interpreted
  and explained as part of the evidence; a specific value such as
  z > 3.09 neither automatically satisfies PP2 nor automatically
  disqualifies it. An applicable specification may define concrete
  conditions that replace this judgement.
- **Regional evidence:** ACGS 2026 permits compelling local constraint
  to support PP2 when missense is a common mechanism for the disease,
  including when whole-gene constraint is weak. Local evidence of weak
  selective constraint argues against PP2. Use each regional OE fact once
  across PM1 and PP2.
- **Exclusions:** mutually exclusive with BP1 for the same disease
  scenario; LoF-only genes → generic PP2 `not_applicable`.
- **Sources:** ACMG/AMP 2015, applicable Released CSpec, and
  [ACGS 2026](https://doi.org/10.1136/jmg-2026-111835)
  ([preprint archive](https://doi.org/10.5281/zenodo.21395592)).

#### Regional missense OE research calibrations

Use `ACMG_assess_regional_missense_constraint` for a published MCR record
from the release matched to the selected calibration, with a confirmed
transcript and variant location. `calibration` is `2026_v3` unless
`2024_pm1` is requested explicitly. Only the 2024 BP4 calibration is restricted
to transcripts with multiple MCRs; the 2024 PM1 and 2026 v3 PP2/BP1
calibrations were calculated across all transcripts, single-MCR transcripts
included. A single-MCR transcript therefore returns `needs_review` for legacy
BP4 only. Compare the published OE without rounding or capping it. The
depletion guard applies to the pathogenic branch. Applicable Released CSpec
provisions take precedence over both tables.

Mechanism context follows each code's own definition. PP2 requires
`missense_mechanism` `common`: missense variants are a common mechanism of the
disease. BP1 requires `truncating`: the disease is caused primarily by
truncating variants. The legacy PM1 and BP4 routes carry no mechanism
requirement of their own; PM1 relies on its independent hotspot or
critical-domain evidence.

**Wang/Chao 2026 v3**, default research calibration, 730,947 exomes
(gnomAD v4.1.1). Use the cutoffs as written in the preprint's main text.
Supplementary Table 13 and Supplementary Figure 12 confirm the BP1
strength order. The Supplementary Note on page 9 transposes the BP1
strength labels in its prose.

| Evidence code | Supporting | Moderate |
| --- | --- | --- |
| PP2 | OE ≤ 0.59 | OE ≤ 0.36 |
| BP1 | OE > 0.97 | OE > 1.23 |

BP1 requires its ACGS disease-mechanism context. ACGS 2026 defines BP1 as a
missense variant in a gene for which primarily truncating variants are known to
cause disease, and publishes no regional OE thresholds; the numerical BP1
calibration above is the v3 preprint's. The assessor meets BP1 only when
`missense_mechanism` is `truncating` and otherwise returns
`needs_review` (`bp1_mechanism_unconfirmed`). Confirm that BP1 is permitted for
the scenario before its record enters the calculator.

**Chao/Wang 2024**, explicit legacy calibration `2024_pm1`, 125,748
exomes (gnomAD v2.1.1). All assessments carry `superseded_by_v3`. The legacy
benign thresholds were established for multi-MCR transcripts only, so BP4
returns `needs_review` on a single-MCR transcript. Use the independent hotspot
or critical-domain evidence to limit PM1 strength in the current disease
scenario.

| Evidence code | Supporting | Moderate |
| --- | --- | --- |
| PM1 | OE ≤ 0.37 | OE ≤ 0.21 |
| BP4 | OE ≥ 0.97 | OE ≥ 1.56 |

References for the two tables are the
[2026 v3 preprint](https://www.biorxiv.org/content/10.1101/2024.04.11.588920v3)
and the [2024 preprint](https://pmc.ncbi.nlm.nih.gov/articles/PMC11030311.1/).
See [ACGS 2026](https://doi.org/10.1136/jmg-2026-111835) for PM1, PP2, and
the independent contextual requirements for ACGS BP1; its
[preprint archive](https://doi.org/10.5281/zenodo.21395592) (2026-07-16)
holds the main and supplementary guidance. Report the preprint BP1
assessment under the selected research calibration.

### PP3 — computational evidence for pathogenicity (calibrated thresholds)
- **Use ONE pre-specified calibrated tool, chosen genome-wide BEFORE seeing
  the variant's results** (Pejaver et al. 2022; scanning multiple tools for
  the strongest evidence is explicitly warned against). No majority voting
  across uncalibrated predictors; no post-hoc selection of the tool that
  happens to support the desired direction. Use only a preselected tool
  and thresholds supported by an applicable calibration or rule. The tools
  listed in this reference are not an exhaustive allowlist. Do not transfer
  thresholds between tools or score solely from a vendor's label.
  Results from other (including
  non-preselected) predictors may be recorded as context — if they reveal
  a genuine applicability or data-quality problem with the preselected
  tool or its input, address that specific problem explicitly; mere
  disagreement alone does not clear either PP3 or BP4.
- **Preferred tools (PP3 to Strong / BP4 to Moderate)** — exact calibrated
  intervals:

| Tool | PP3 Supporting | PP3 Moderate | PP3 Strong | BP4 Supporting | BP4 Moderate |
|---|---|---|---|---|---|
| REVEL | 0.644–0.773 | 0.773–0.932 | ≥0.932 | 0.183–0.290 | 0.016–0.183 |
| BayesDel_noAF | 0.13–0.27 | 0.27–0.50 | ≥0.50 | −0.36 to −0.18 | ≤−0.36 |
| MutPred2 | 0.737–0.829 | 0.829–0.932 | ≥0.932 | 0.197–0.391 | 0.010–0.197 |
| VEST4 | 0.764–0.861 | 0.861–0.965 | ≥0.965 | 0.302–0.449 | ≤0.302 |
| CADD | 25.3–28.1 | ≥28.1 | — | 17.3–22.7 | 0.15–17.3 |

  (REVEL and CADD also support stronger benign tiers: REVEL 0.003–0.016 and
  CADD ≤0.15 = BP4 Strong. BayesDel_noAF is the without-MAF (noAF) model
  of Pejaver et al. 2022 — in MyVariant data the corresponding field is
  `dbnsfp.bayesdel.no_af.score`. dbNSFP also ships
  `dbnsfp.bayesdel.add_af.score`, a DIFFERENT model with its own
  calibration: these intervals apply to the noAF score only, never to
  the addAF score, and a BayesDel result of unknown model version must
  not be assumed to follow the noAF calibration.)
- **Combination limits:** the summed strength of **PP3 + PM1 must not
  exceed Strong**; tools without an allele-frequency component (REVEL,
  BayesDel_noAF) may combine with PM2/BS1 without limits — for BayesDel
  this frequency-independence property belongs to the noAF model
  specifically. A tool whose maximum
  calibrated tier is Moderate can never contribute above Moderate.
- **Splice prediction (non-canonical variants, Walker et al. 2023):**
  SpliceAI Δ ≥0.2 → PP3 (calibrated Moderate, conservatively applied at
  Supporting); Δ ≤0.1 → BP4 (same conservative Supporting); 0.1–0.2 →
  uninformative, no code.
- **Exclusions:** amino-acid-impact predictors do not apply to synonymous
  variants -- but a synonymous variant still enters the QUALIFIED SPLICING
  PP3 path (non-canonical +/-1/2, SpliceAI delta >=0.2, no RNA result):
  "synonymous" alone never excludes PP3. Canonical splice sites go to the
  PVS1 path; RNA-confirmed splice outcomes replace the corresponding
  predictive PP3/BP4 evidence (Walker et al. 2023).
- **Source:** Pejaver et al., AJHG 2022 (PMC9748256); Walker et al. 2023
  (PMC10357475).

### PP4 — phenotype specificity (SVI 2023 point system)
- **Facts:** the gene's diagnostic yield for the proband's specific phenotype
  (and exclusion of other candidate loci, which raises the effective yield).
- **Diagnostic yield (the paper's own definition):** "the historical
  demonstrated yield of pathogenic variants from molecular testing that is
  similar to the methodology used for the case under current analysis. It
  is wholly dependent upon the phenotype criteria matching as well." A
  yield from a different testing methodology, or from loosely matching
  phenotype criteria, is NOT this case's yield.
- **Points follow the diagnostic-yield table verbatim (Biesecker et al.
  2024, Table 2; round DOWN between rows):**
  19.1%→1.0; 25.4%→1.5; 33.0%→2.0; 41.5%→2.5; 50.6%→3.0; 59.6%→3.5;
  68.0%→4.0; 75.4%→4.5; 81.6%→5.0; 86.4%→5.5; 90.2%→6.0; 93.0%→6.5;
  95.0%→7.0; 96.5%→7.5; 97.5%→8.0; 98.3%→8.5; 98.8%→9.0; 99.2%→9.5;
  99.4%→10.0; 99.6%→10.5; 99.7%→11.0; 99.8%→11.5; 99.9%→12.0.
  Boundary: yield **<19.1% → PP4 does not apply** (the table's lowest
  row IS 19.1%→1.0; 19.1%–25.3% scores 1.0). The earlier "<20% does not
  apply" gloss contradicted the table's own floor row and is corrected
  here.
- **Encoding fractional points:** Table 4's combined tiers give 3–3.9 and
  ≥5 **no single-code strength label**, so a Table 2 row such as 3.0,
  3.5, or 5.5 cannot be encoded as any one strength. Submit the row
  value in the record's optional `svi_points` (calculator contract:
  PP1/PP4, status `met`, positive finite number); the required strength
  label stays descriptive and the arithmetic — and the +5.0 locus cap —
  follow the raw points.
- **Coupling:** PP4 points sum with PP1 co-segregation points as locus
  evidence, capped at +5.0 per variant — with `svi_points` the
  calculator clamps the sum at +5.0 and discloses the raw/applied
  math; integer-only breaches pause fail-closed. A proband counts for
  PP4 or PS4, never both — the workflow, not the calculator, verifies
  PP4/PS4 proband-set independence (see PS4). With yield >90%, PP4
  applies at the cap and PP1 adds nothing.
- **Do not apply** for nonspecific phenotypes (isolated seizures,
  intellectual disability, arrhythmia and similar).
- **Source:** Biesecker et al., AJHG 2024;111:24–38 (online 2023-12),
  doi:10.1016/j.ajhg.2023.11.009 — ClinGen PP1/BS4/PP4 guidance.

### PP5 — RETIRED, do not apply
- The SVI recommendation is unambiguous: "laboratories [should] discontinue
  the use of criteria PP5 and BP6 as soon as that is practically
  achievable" (Biesecker & Harrison, Genet Med 2018 — rationale: assertions
  without primary evidence, ClinVar now exposes the underlying data, and
  reuse of the same data double-counts with codes like PS3/BS3). Status must
  be `deprecated` in the 28-record review; a ClinVar/lab "Pathogenic" label
  is an external conclusion — attribute it separately, it never scores.
  **A ClinVar label alone must not produce PP5/BP6.**

---

## Benign criteria

### BA1 — allele frequency > 5% (StandAlone)
- **Refined SVI wording (Ghosh et al. 2018):** "Allele frequency is >0.05 in
  any general continental population dataset of at least 2,000 observed
  alleles and found in a gene without a gene- or variant-specific BA1
  modification." Recommended ExAC/gnomAD continental subsets exclude
  Finnish European (founder population); no need to match the case's
  geographic origin to the dataset; datasets must be primarily unrelated
  individuals; caution for bottlenecked populations.
- **Apply:** stand-alone **Benign** — the calculator runs BA1 on its own
  path (total score null); BA1 met together with any pathogenic `met`
  pauses classification for conflict resolution.
- **Exception list (SVI-curated, interim):** nine initial exempted variants
  (Ghosh 2018 + July 2018 list): HFE C282Y / H63D (common low-penetrance —
  ACMG criteria not designed for this class), GJB2 V37I, MEFV P369S /
  R408Q, BTD D444H and ACADS R171W (Finnish-only >5%), ACAD9 c.-44_-41dup,
  PIBF1 R405G. Petition form on the ClinGen SVI site amends the list; labs
  may keep in-house lists — consult the current version.
- **Lower gene-specific thresholds:** expert groups may set a numerically
  lower BA1 threshold based on known prevalence, penetrance, and genetic
  heterogeneity — validated against known pathogenic variation,
  conservative, a valid exclusion for the most common associated disorder,
  and not below where BS1 would apply.
- **Assessment and receipt:** BA1 can be assessed by
  `ACMG_assess_population_frequency` (`criteria` selects it; the default is
  PM2 alone; see PM2 for the order of authorities). The stand-alone BA1 path
  and its guards are unchanged by a receipt: BA1 met together with any
  pathogenic `met` still pauses.
- **Source:** Ghosh et al., Hum Mutat 2018 (PMC6188666); SVI BA1 exception
  list (July 2018).

### BS1 — frequency above the disease's maximum credible frequency (Strong)
- **Facts:** disease prevalence, inheritance model, penetrance, allelic/
  locus contributions → maximum credible frequency (Whiffin et al. 2017
  framework); the variant's ancestry-specific AF vs that bound.
- **No universal cutoff:** high-penetrance genes tolerate far lower AFs than
  moderate/low-penetrance ones. Comparing against the highest AF of any
  known pathogenic variant in the gene is a useful cross-check.
- **Exclusions:** if BA1 already met, BS1 from the same AF fact is redundant.
- **Assessment:** when the applicable specification fixes a numeric bound,
  `ACMG_assess_population_frequency` executes it from the stored observations
  (`criteria` including `BS1`) and the calculator evaluates that receipt
  again; a bound the released wording does not make machine-readable leaves
  the criterion at `needs_review`, and it is not scored by hand. Without a
  specification bound, BS1 is the reasoned comparison above, cited with the
  source, dataset release, measure, observation IDs and interpretation.
- **Source:** Whiffin et al. 2017 (max credible frequency); specifications
  often fix numeric bounds — use theirs.

### BS2 — observed in healthy individuals (Strong)
- **Facts:** genotyped healthy individuals where full penetrance would
  exclude the genotype (e.g., healthy homozygotes for a recessive disease,
  healthy heterozygotes for a dominant high-penetrance disease), with
  age-of-onset context.
- **Caveats:** late-onset, reduced penetrance, and phenocopies weaken the
  argument. Where an applicable CSpec defines "healthy" (age, exam)
  requirements, use them; without one, assess against the ACMG/AMP 2015
  base conditions — genotyped healthy adults of the relevant genotype,
  with early-and-complete penetrance expected for the disease. A genuine
  gap in that evidence (unverified health status, missing genotype,
  onset age inconsistent with full penetrance) is what requires
  re-review — absence of a specification is not itself such a gap.
- **Source:** ACMG/AMP 2015; specification-defined criteria where present.

### BS3 — functional evidence against pathogenicity
Same SVI validation framework as PS3 (Brnich et al. 2020): strength starts
at zero and escalates with validation (≤10 controls → Supporting max;
≥11 → Moderate; formal OddsPath analysis gives the full ladder). The benign
OddsPath ladder: <0.48 Supporting; <0.23 Moderate; <0.053 Strong —
**benign functional evidence is capped at Strong** (no VeryStrong tier).
One assay produces either PS3 or BS3, never both; RNA-splicing assays feed
BP7/PVS1 instead.

### BS4 — lack of segregation
- **Facts:** affected relatives who do NOT carry the variant (genotyped,
  informative, full-penetrance reasoning); misspecified affection status
  voids the criterion.
- **SVI 2023 rule:** non-segregation = **−4.0 points** (Strong benign) for
  autosomal dominant, autosomal-recessive homozygous, and X-linked contexts;
  for autosomal-recessive compound heterozygotes non-segregation provides
  little to no benign evidence.
- **Source:** Biesecker et al., AJHG 2024;111:24–38 (same point system as
  PP1/PP4).

### BP1 — missense in a LoF-only gene (Supporting)
- Mirror of PP2; mutually exclusive with it. Facts: gene where only
  truncating variants cause disease; variant is missense.
- The separate regional research path requires the same truncating mechanism
  context; see the
  [v3 OE calibration](#regional-missense-oe-research-calibrations) and
  confirm that its use is permitted for the scenario.

### BP2 — co-occurrence with a pathogenic variant (Supporting)
- **Trans branch:** the variant is observed in trans with a pathogenic
  variant -- applies ONLY for a fully penetrant dominant gene/disease; an
  unaffected carrier in a low-penetrance or recessive context does not
  earn BP2 (ACMG/AMP 2015 Table 4).
- **Cis branch:** the variant is observed in cis with a pathogenic
  variant -- applies under the original rule for any inheritance pattern.
- **Phase evidence required:** unknown phase → `needs_review` with the gap
  recorded; never assume cis/trans from co-occurrence alone.

### BP3 — in-frame indel in a repeat region with no known function (Supporting)
- The in-frame insertion/deletion must sit INSIDE a repeat or low-
  complexity region (UniProt/InterPro) that has NO established functional
  role. A repeat/low-complexity annotation alone is NOT sufficient: an
  in-frame deletion inside a FUNCTIONAL repeat must not receive BP3 on the
  annotation alone -- assess the region's function or defer to the
  applicable specification. If the gene mechanism or a specification makes
  such indels pathogenic, BP3 may be `not_applicable` under that
  specification.

### BP4 — computational evidence for benignity (calibrated thresholds)
- Shares PP3's calibrated single-tool framework (one pre-specified tool,
  chosen before seeing results; exact intervals in the PP3 entry above) —
  apply the benign side of the same table: REVEL 0.183–0.290 Supporting,
  0.016–0.183 Moderate, 0.003–0.016 Strong, ≤0.003 VeryStrong; CADD
  17.3–22.7 Supporting, 0.15–17.3 Moderate, ≤0.15 Strong (other tools in
  the PP3 table).
- Other (including non-preselected) predictor results may be recorded as
  context; concordance of uncalibrated tools proves nothing either way, and
  disagreement alone does not clear PP3/BP4 — see the PP3 entry for the
  applicability/data-quality exception.
- Splicing (Walker et al. 2023): SpliceAI Δ ≤0.1 → BP4 (calibrated
  Moderate, conservatively applied at Supporting); 0.1–0.2 uninformative —
  no code.
- **Source:** Pejaver et al. 2022 (PMC9748256); Walker et al. 2023
  (PMC10357475). The explicit 2024 multi-MCR BP4 research route is
  described in the [legacy OE table](#regional-missense-oe-research-calibrations).

### BP5 — alternate molecular diagnosis in the proband
- **No SVI criteria-specific recommendation exists for BP5** (checked
  against the guidance index). Apply only when the alternative diagnosis is
  molecularly confirmed; an unconfirmed alternative diagnosis does not
  support BP5. Use with caution in genes with variable expressivity —
  specifications define their own conditions where present.
- **Source:** ACMG/AMP 2015 original; specifications override.

### BP6 — RETIRED, do not apply
- See PP5. ClinVar "Benign" consensus labels are attributed externally,
  never scored.

### BP7 — synonymous/intronic with no splice impact
- **Predictive route (Walker et al. 2023):** BP7 applies when SpliceAI Δ
  **≤ 0.1** (BP4 conditions met) AND:
  - synonymous variants: NOT at the first base or the last 3 bases of the
    exon;
  - intronic variants: at or beyond positions **+7/−21** of the donor/
    acceptor regions.
  Conservation filters are discouraged without empirical justification.
  SpliceAI 0.1–0.2 is uninformative — no code either way.
- **RNA route:** RNA assays from non-tumor patient tissue confirming no
  splicing impact → **BP7_Strong (RNA)**, applicable irrespective of
  position for intronic variants.
- **Exclusions:** borderline predictor output → `needs_review`; variants
  near exon boundaries or in genes with known cryptic-splice mechanisms
  follow the specification.
- **Source:** Walker et al. 2023 (PMC10357475).

---

## Quick tables

**Default strengths → points (Tavtigian 2020)**

| Family | Default | Points |
|---|---|---|
| PVS1 | VeryStrong | +8 |
| PS1–PS4 | Strong | +4 |
| PM1–PM6 | Moderate | +2 |
| PP1–PP4 | Supporting | +1 |
| PP5 | deprecated | 0 (never scored) |
| BA1 | StandAlone | separate path (Benign; total null) |
| BS1–BS4 | Strong | −4 |
| BP1–BP5, BP7 | Supporting | −1 |
| BP6 | deprecated | 0 (never scored) |

Strength modifiers shift a code along ±1/±2/±4/±8; BA1 never converts.

**Common shared-fact pairs (one code per fact)**

| Facts | Correct handling |
|---|---|
| One functional assay | PS3 xor BS3 (not both, not also PM1) |
| One domain/hotspot claim | PM1 xor PP2 contribution |
| One AF dataset | BA1 / BS1 / PM2 pick the code the fact supports; conflicting codes → resolve before scoring (the manual path warns with `frequency_criteria_conflict`, a receipt pauses with `needs_review`) |
| One segregation dataset | PP1 xor BS4 |
| One reference pathogenic variant | Establishes at most one of PS1 (same AA) and PM5 (same residue, different AA) — the same reference cannot prove both |
| Protein-length-affecting variant | PVS1 xor PM4 — never both, at any PVS1 strength; LoF types go to PVS1, in-frame/stop-loss to PM4, and "PVS1 not applicable" alone never makes PM4 met |


## Calculator handoff for assays

Use `assay_type: rna_splicing` for a splice assay and retain stable, pseudonymized observation identifiers in `source_facts`. An independent protein-function assay needs its own observation. Never re-label the RNA observation as PS3/BS3 or add the corresponding splice prediction after RNA confirmation.

## Calculator handoff for population frequency

A met BA1/BS1/PM2 record carries `frequency_observation_ids`, and `variant_context` carries the matching `genomic_id` and `reference_genome`. With the receipt of an `assessed` formal `ACMG_assess_population_frequency` call, the same receipt goes unchanged into `rule_context.population_frequency_receipt` and the met records take the `frequency_observation_ids` and strengths of its `evaluation` rows; the calculator evaluates the assessment again and pauses with `needs_review` on any disagreement (`frequency_receipt_invalid`, `frequency_receipt_evidence_mismatch`, `frequency_criteria_conflict`). Without a receipt the manual assessment stands, cited with the source, dataset release, measure, observation IDs and frequency interpretation. A simulation receipt is never handed over.
