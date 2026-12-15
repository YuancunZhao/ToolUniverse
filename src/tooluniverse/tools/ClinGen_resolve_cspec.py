"""
ClinGen_resolve_cspec

Resolve a gene, MONDO disease and inheritance scene against the current Released ClinGen CSpec in...
"""

from typing import Any, Optional, Callable
from ._shared_client import get_shared_client


def ClinGen_resolve_cspec(
    gene: str,
    mondo_id: Optional[str] = None,
    inheritance_id: Optional[str] = None,
    criterion: Optional[str] = None,
    snapshot_id: Optional[str] = None,
    include_receipt: Optional[bool] = None,
    *,
    stream_callback: Optional[Callable[[str], None]] = None,
    use_cache: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """
    Resolve a gene, MONDO disease and inheritance scene against the current Released ClinGen CSpec in...

    Parameters
    ----------
    gene : str
        HGNC gene symbol, exact match, case-insensitive.
    mondo_id : str
        Optional MONDO id or URI selecting a disease scene.
    inheritance_id : str
        Optional inheritance label, AD/AR, or HP id (HP:0000006/HP:0000007).
    criterion : str
        Optional criterion to expand, e.g. PM2. Omit for a short response.
    snapshot_id : str
        Optional prior resolution_id for an explicitly historical, offline replay. Th...
    include_receipt : bool
        Optional boolean (default false). When true on a current resolved or no_appli...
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
            "mondo_id": mondo_id,
            "inheritance_id": inheritance_id,
            "criterion": criterion,
            "snapshot_id": snapshot_id,
            "include_receipt": include_receipt,
        }.items()
        if v is not None
    }
    return get_shared_client().run_one_function(
        {
            "name": "ClinGen_resolve_cspec",
            "arguments": _args,
        },
        stream_callback=stream_callback,
        use_cache=use_cache,
        validate=validate,
    )


__all__ = ["ClinGen_resolve_cspec"]
