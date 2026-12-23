"""Live retrieval check with public queries only. Run with an installed tu on PATH.

This tests candidate discovery. It does not validate patient-level observations.
Upstream failures and incomplete search pages are reported separately.
"""

import argparse
import os
import json
import subprocess
import sys
from tempfile import TemporaryDirectory

# PMIDs are expected results only. Never add them to the discovery queries.
SEARCHES = {
    "32851268": '(XIAP OR BIRC4) AND ("Q197X" OR "c.589C>T" OR "Gln197Ter")',
    "31388699": 'TITLE_ABS:"primary hemophagocytic lymphohistiocytosis" AND TITLE_ABS:"genetic characterization"',
    "34920033": '(TITLE:"XIAP" OR TITLE:"X-linked inhibitor of apoptosis") AND (TITLE:survival OR TITLE:phenotype)',
}


def run(tu, name, arguments, cache):
    proc = subprocess.run(
        [tu, "run", name, "--raw", json.dumps(arguments)],
        env={**os.environ, "TOOLUNIVERSE_CACHE_DIR": cache},
        capture_output=True,
        text=True,
        timeout=180,
    )
    response = json.loads(proc.stdout)
    if proc.returncode or response.get("status") != "success":
        raise ValueError(response.get("error") or proc.stderr[-350:])
    return response


def discover(tu, pmid, query, cache):
    result = dict(query=query, expected_pmid=pmid)
    try:
        response = run(
            tu, "EuropePMC_search_articles", {"query": query, "limit": 100}, cache
        )
        rows = response["data"]
        total = response["metadata"]["total_results"]
        rank = next(
            (i for i, row in enumerate(rows, 1) if str(row["pmid"]) == pmid), None
        )
        if rank:
            status = "found"
        elif total is None or len(rows) < total:
            status = "incomplete"
        else:
            status = "not_retrieved"
        return dict(result, status=status, rank=rank, returned=len(rows), total=total)
    except (
        OSError,
        subprocess.TimeoutExpired,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        return dict(result, status="unavailable", detail=str(exc))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tu", default="tu", help="installed tu executable")
    parser.add_argument(
        "--scan",
        action="store_true",
        help="also verify the new alias and full-text search",
    )
    args = parser.parse_args()
    with TemporaryDirectory() as cache:
        results = [discover(args.tu, k, v, cache) for k, v in SEARCHES.items()]
        report = {"discovery": results}
        passed = all(r["status"] == "found" for r in results)
        if args.scan:
            try:
                data = run(
                    args.tu,
                    "ACMG_search_variant_literature",
                    {
                        "gene": "XIAP",
                        "coding_hgvs": "c.589C>T",
                        "protein_hgvs": "p.Gln197Ter",
                        "candidate_pmids": [
                            r["expected_pmid"]
                            for r in results
                            if r["status"] == "found"
                        ],
                        "max_fulltext_scans": 1,
                        "max_results": 5,
                    },
                    cache,
                )["data"]
                papers = {str(a.get("pmid")): a for a in data["articles"]}
                jia = papers.get("32851268", {})
                row = any(
                    hit["locator"]["kind"] == "table_row"
                    for hit in jia.get("evidence", [])
                )
                report.update(
                    scan_status=data["search_status"],
                    gene_terms=data["gene_terms"],
                    protein_forms=data["variant_forms"]["protein"],
                    jia_table_hit=row,
                    articles={
                        p: papers[p]["fulltext"]["status"]
                        for p in SEARCHES
                        if p in papers
                    },
                    failed_queries=data["failures"],
                )
                passed = (
                    passed
                    and row
                    and set(SEARCHES) <= papers.keys()
                    and "BIRC4" in data["gene_terms"]
                    and "Q197X" in report["protein_forms"]
                )
            except (
                OSError,
                subprocess.TimeoutExpired,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
            ) as exc:
                passed = False
                report.update(scan_status="unavailable", detail=str(exc))
    print(json.dumps(report, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
