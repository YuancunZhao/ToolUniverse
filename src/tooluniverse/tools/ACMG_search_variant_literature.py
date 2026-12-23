"""
ACMG_search_variant_literature

Find where a variant's notation appears in Europe PMC (PubMed/MEDLINE, PMC and preprints) for ACM...
"""

from typing import Any, Optional, Callable
from ._shared_client import get_shared_client


def ACMG_search_variant_literature(
    gene: str,
    gene_aliases: Optional[list[str]] = None,
    coding_hgvs: Optional[str | list[str]] = None,
    protein_hgvs: Optional[str | list[str]] = None,
    candidate_pmids: Optional[list[Any]] = None,
    max_results: Optional[int] = 25,
    max_fulltext_scans: Optional[int] = 10,
    specific_page_size: Optional[int] = 10,
    broader_page_size: Optional[int] = 25,
    window_chars: Optional[int] = 200,
    max_snippets_per_article: Optional[int] = 8,
    *,
    stream_callback: Optional[Callable[[str], None]] = None,
    use_cache: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """
    Find where a variant's notation appears in Europe PMC (PubMed/MEDLINE, PMC and preprints) for ACM...

    Parameters
    ----------
    gene : str
        HGNC gene symbol, e.g. XIAP. XIAP and BIRC4 are searched for each other autom...
    gene_aliases : list[str]
        Previous symbols and aliases to search as well, for any gene, e.g. ["BIRC4", ...
    coding_hgvs : str | list[str]
        Coding (or genomic) HGVS, e.g. c.589C>T or NM_001167.5:c.589C>T (the transcri...
    protein_hgvs : str | list[str]
        Protein HGVS in any style, e.g. p.Gln197Ter, Q197X, p.Gln197* or p.Gly12Val; ...
    candidate_pmids : list[Any]
        PMIDs to include whatever the queries find ('12345678', 'PMID:12345678', or '...
    max_results : int
        Articles returned (at most 100). Supplied PMIDs come first, then specific hit...
    max_fulltext_scans : int
        Full texts read for the forms (at most 25); 0 reads none. Candidates beyond i...
    specific_page_size : int
        Records taken from each specific query (at most 50); a query with more matche...
    broader_page_size : int
        Records taken from the broader gene query (at most 100); 0 skips that query.
    window_chars : int
        Context characters each side of a match in evidence snippets.
    max_snippets_per_article : int
        Evidence entries returned per article; more found than returned is counted.
    stream_callback : Callable, optional
        Callback for streaming output
    use_cache : bool, default False
        Enable caching
    validate : bool, default True
        Validate parameters

    Returns
    -------
    dict[str, Any]
    """
    # Handle mutable defaults to avoid B006 linting error

    # Strip None values so optional parameters don't trigger schema validation errors
    _args = {
        k: v
        for k, v in {
            "gene": gene,
            "gene_aliases": gene_aliases,
            "coding_hgvs": coding_hgvs,
            "protein_hgvs": protein_hgvs,
            "candidate_pmids": candidate_pmids,
            "max_results": max_results,
            "max_fulltext_scans": max_fulltext_scans,
            "specific_page_size": specific_page_size,
            "broader_page_size": broader_page_size,
            "window_chars": window_chars,
            "max_snippets_per_article": max_snippets_per_article,
        }.items()
        if v is not None
    }
    return get_shared_client().run_one_function(
        {
            "name": "ACMG_search_variant_literature",
            "arguments": _args,
        },
        stream_callback=stream_callback,
        use_cache=use_cache,
        validate=validate,
    )


__all__ = ["ACMG_search_variant_literature"]
