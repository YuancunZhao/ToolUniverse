"""
ACMG_assess_population_frequency

Evaluate verified gnomAD observations for PM2, BA1 or BS1 against the applicable Released ClinGen...
"""

from typing import Any, Optional, Callable
from ._shared_client import get_shared_client


def ACMG_assess_population_frequency(
    variant_context: dict[str, Any],
    frequency_observation_ids: list[str],
    resolution_id: Optional[str] = None,
    resolution_receipt: Optional[dict[str, Any]] = None,
    criteria: Optional[list[str]] = None,
    policy_ref: Optional[dict[str, Any]] = None,
    mode: Optional[str] = "formal",
    *,
    stream_callback: Optional[Callable[[str], None]] = None,
    use_cache: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """
    Evaluate verified gnomAD observations for PM2, BA1 or BS1 against the applicable Released ClinGen...

    Parameters
    ----------
    variant_context : dict[str, Any]
        Single normalized variant and its context: variant (required), gene (required...
    resolution_id : str
        Current ClinGen_resolve_cspec snapshot identifier.
    resolution_receipt : dict[str, Any]
        Portable current ClinGen_resolve_cspec receipt.
    frequency_observation_ids : list[str]

    criteria : list[str]

    policy_ref : dict[str, Any]

    mode : str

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
    if criteria is None:
        criteria = ["PM2"]
    # Strip None values so optional parameters don't trigger schema validation errors
    _args = {
        k: v
        for k, v in {
            "variant_context": variant_context,
            "resolution_id": resolution_id,
            "resolution_receipt": resolution_receipt,
            "frequency_observation_ids": frequency_observation_ids,
            "criteria": criteria,
            "policy_ref": policy_ref,
            "mode": mode,
        }.items()
        if v is not None
    }
    return get_shared_client().run_one_function(
        {
            "name": "ACMG_assess_population_frequency",
            "arguments": _args,
        },
        stream_callback=stream_callback,
        use_cache=use_cache,
        validate=validate,
    )


__all__ = ["ACMG_assess_population_frequency"]
