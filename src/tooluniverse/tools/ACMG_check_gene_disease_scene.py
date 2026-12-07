"""
ACMG_check_gene_disease_scene

Independent preflight of one gene-disease-inheritance scene before ACMG classification: does the ...
"""

from typing import Any, Optional, Callable
from ._shared_client import get_shared_client


def ACMG_check_gene_disease_scene(
    gene: str,
    mondo_id: str,
    inheritance_id: str,
    *,
    stream_callback: Optional[Callable[[str], None]] = None,
    use_cache: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """
    Independent preflight of one gene-disease-inheritance scene before ACMG classification: does the ...

    Parameters
    ----------
    gene : str
        HGNC gene symbol, exact match, case-insensitive, as ClinGen and GenCC index i...
    mondo_id : str
        Exact MONDO identifier of the disease, as ClinGen_resolve_cspec returns it in...
    inheritance_id : str
        Inheritance as ClinGen_resolve_cspec returns it in data.scene.inheritance_id:...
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
        }.items()
        if v is not None
    }
    return get_shared_client().run_one_function(
        {
            "name": "ACMG_check_gene_disease_scene",
            "arguments": _args,
        },
        stream_callback=stream_callback,
        use_cache=use_cache,
        validate=validate,
    )


__all__ = ["ACMG_check_gene_disease_scene"]
