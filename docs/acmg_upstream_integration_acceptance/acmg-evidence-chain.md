# ACMG evidence-chain acceptance

The ToolUniverse 1.5.12 candidate was built from
`6592ab7686812310907e594c01c6d8abbc11b364` on the integration baseline
`843408d0246a4ccd1f7f560025ad2a88e679985b`. It covers gnomAD and MyVariant
request receipts, versioned regional missense constraint, and ACMG
gene–disease scene validation and criterion revisions.

## Build inputs

| Artifact | SHA-256 |
| --- | --- |
| `tooluniverse-1.5.12-py3-none-any.whl` | `f8a356f922488e236e48f233bcbfb80fc88159e18e7025265ad2399902f97734` |
| `tooluniverse-skills-6592ab76.zip` | `97b1d234ad16703c6a5c7424053b81f295d8fc0bc96a1dfbc94f2b9d9f6b9969` |

Both artifacts match their recorded SHA-256. They are bound to the source
commit above. This documentation record is a separate commit.

## Installed-wheel verification

Independent review reinstalled the exact wheel with Python 3.12.13 in an
isolated environment, checked that the imports resolved to site-packages,
and passed all 65 selected offline stdio tests. The coordinator passed the
same 65 tests in a separate isolated installation.

From the source revision above, run the following with the candidate wheel
installed in the test environment and with source overrides removed from
`PYTHONPATH`.

```bash
python -m pytest -o addopts='' -p no:cacheprovider -q \
  tests/integration/test_acmg_evidence_replay_stdio.py \
  tests/integration/test_acmg_mcp_stdio.py \
  tests/integration/test_acmg_p0_replay_stdio.py
```

The replay compares direct and compact MCP receipts under different
`PYTHONHASHSEED` values. Both modes emit the same criterion order when PM1
and PP2 share an evidence identifier. The replay also checks recalculation,
provider provenance, and gene–disease scene handling. This verification
covers fixture-backed MCP behavior and package integrity. Live provider
behavior, deployment, and the full test suite were outside its scope.
