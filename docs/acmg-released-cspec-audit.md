# Auditing Released ACMG specifications

Use the resolution for the exact gene, disease and inheritance. A gene alone
does not identify a rule set. For a resolved scene, read
`ACMG_prepare_evidence.data.cspec_criteria[code]` alongside `data.request`.
For **each met criterion**, check the instructions, strength, exceptions,
attachments and dependencies. Cite its returned `rule_ref` in that record's
`rule_refs` and explain the observations in `rationale`. Repeat the review
when changing scenes or versions. A generic citation alone now results in
`needs_review` even if a combination row would otherwise match.

The program verifies the scene, the selected page, applicability, strengths,
rule references and supported executable conditions. It cannot verify that
a human actually read an attachment or that free text proves a clinical fact.
Keep `applicable_rules_complete` false if relevant conditions remain unresolved.
An unsupported official scoring method does not authorize generic scoring.

## Reproduce with the installed wheel

Run from the project root with a new destination directory and no source-tree
PYTHONPATH. Only the fetch step uses the network.

```sh
python scripts/fetch_released_cspec.py /tmp/cspec-review
python scripts/audit_released_cspec.py --index /tmp/cspec-review/index.json \
  --pages-dir /tmp/cspec-review/pages --out /tmp/cspec-review/results \
  --fail-on missing unreadable
```

Keep the manifest and index with the report. The manifest records the actual
download URL. A current page following HTTP 500 is accepted for audit only
after verifying the displayed ID, version and all rule sets. The versioned
rule URL in the report identifies the intended rule. Never import these audit
pages as clinical receipts.

## Frozen catalog, 2026-12-24

131 current Released specifications, 134 rule sets and 3,752 rows. The
versioned GN104 2.0 endpoint returned HTTP 500. Its current page matched the
catalog identity. 2,593 criteria had visible strengths, 891 were explicitly
unavailable and 268 had neither (retired PP5 and BP6). Structural availability
does not imply automated interpretation.

| Criterion | Necessary cutoff only | Existing dedicated interpreter | Unsupported single strength | Multiple strengths | Disabled |
| --- | ---: | ---: | ---: | ---: | ---: |
| BA1 | 6 | 0 | 128 | 0 | 0 |
| BS1 | 8 | 0 | 118 | 8 | 0 |
| PM2 | 8 | 1 | 123 | 1 | 1 |

The audit supplies no patient observations. Cutoffs can disprove a criterion
only when all required bindings and dependencies hold. Two BS1 rules also
need unresolved BA1 instructions. No single-strength text in this catalog
fully specified a complete generic frequency rule. Incomplete rules expose
review hints in `evaluation[].rule_diagnostics` when available. Partial
thresholds have no scoring authority. Never infer a callset, release,
confidence level or exemption from an omitted condition.
