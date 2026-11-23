"""
ClinVar_search_variants

Search ClinVar variants with explicit offset pagination. Returns the true total plus returned, tr...
"""

from collections.abc import Callable
from typing import Any, Optional

from ._shared_client import get_shared_client


def ClinVar_search_variants(
    gene: str | None = None,
    condition: str | None = None,
    variant_id: str | None = None,
    max_results: int | None = 20,
    limit: int | None = None,
    clinical_significance: str | None = None,
    gene_symbol: str | None = None,
    significance: str | None = None,
    query: str | None = None,
    variant_name: str | list[Any] | None = None,
    offset: int | None = 0,
    *,
    stream_callback: Callable[[str], None] | None = None,
    use_cache: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """
    Search ClinVar variants with explicit offset pagination. Returns the true total plus returned, tr...

    Parameters
    ----------
    gene : str
        Gene name or symbol (e.g., 'BRCA1', 'BRCA2') At least one of gene, condition,...
    condition : str
        Disease or condition name (e.g., 'breast cancer', 'diabetes') At least one of...
    variant_id : str
        ClinVar variant ID (e.g., '12345') At least one of gene, condition, or varian...
    max_results : int
        Maximum number of results to return (default: 20). Alias: limit.
    limit : int
        Alias for max_results: maximum number of results to return.
    clinical_significance : str
        Filter by clinical significance. Must be one of the classes ClinVar's index a...
    gene_symbol : str
        Alias for gene. HGNC gene symbol (e.g., "DPYD", "CYP2C19").
    significance : str
        Alias for clinical_significance (e.g., "pathogenic", "benign", "uncertain_sig...
    query : str
        Alias for condition. Free-text search mapped to condition/disease field.
    variant_name : str | list[Any]
        Protein change or HGVS notation to search for (e.g., 'Glu6Val', 'V600E', 'c.2...
    offset : int
        Zero-based result offset, mapped to NCBI ESearch retstart. Continue with data...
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
            "condition": condition,
            "variant_id": variant_id,
            "max_results": max_results,
            "limit": limit,
            "clinical_significance": clinical_significance,
            "gene_symbol": gene_symbol,
            "significance": significance,
            "query": query,
            "variant_name": variant_name,
            "offset": offset,
        }.items()
        if v is not None
    }
    return get_shared_client().run_one_function(
        {
            "name": "ClinVar_search_variants",
            "arguments": _args,
        },
        stream_callback=stream_callback,
        use_cache=use_cache,
        validate=validate,
    )


__all__ = ["ClinVar_search_variants"]
