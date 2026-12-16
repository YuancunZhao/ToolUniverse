"""
ACMG_prepare_evidence

Use a verified current CSpec resolution to copy the exact disease and inheritance scene and initi...
"""

from typing import Any, Optional, Callable
from ._shared_client import get_shared_client


def ACMG_prepare_evidence(
    variant: str,
    genomic_id: Optional[str] = None,
    reference_genome: Optional[str] = None,
    resolution_id: Optional[str] = None,
    resolution_receipt: Optional[dict[str, Any]] = None,
    *,
    stream_callback: Optional[Callable[[str], None]] = None,
    use_cache: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """
    Use a verified current CSpec resolution to copy the exact disease and inheritance scene and initi...

    Parameters
    ----------
    variant : str
        Single normalized variant (e.g., 'NM_999999.1:c.1000C>T')
    genomic_id : str
        Verified gnomAD-style genomic variant ID (chrom-pos-ref-alt) for the same var...
    reference_genome : str
        Assembly of genomic_id. Required with genomic_id for met BA1/BS1/PM2 frequenc...
    resolution_id : str
        Current ClinGen_resolve_cspec snapshot identifier.
    resolution_receipt : dict[str, Any]
        Portable current ClinGen_resolve_cspec receipt.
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
            "variant": variant,
            "genomic_id": genomic_id,
            "reference_genome": reference_genome,
            "resolution_id": resolution_id,
            "resolution_receipt": resolution_receipt,
        }.items()
        if v is not None
    }
    return get_shared_client().run_one_function(
        {
            "name": "ACMG_prepare_evidence",
            "arguments": _args,
        },
        stream_callback=stream_callback,
        use_cache=use_cache,
        validate=validate,
    )


__all__ = ["ACMG_prepare_evidence"]
