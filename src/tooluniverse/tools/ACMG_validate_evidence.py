"""
ACMG_validate_evidence

Preflight a calculator request. Returns structured errors, warnings and review reasons using the ...
"""

from typing import Any, Optional, Callable
from ._shared_client import get_shared_client


def ACMG_validate_evidence(
    request: Optional[dict[str, Any]] = None,
    variant_context: Optional[dict[str, Any]] = None,
    rule_context: Optional[dict[str, Any]] = None,
    evidence: Optional[list[Any]] = None,
    blocking_issues: Optional[list[Any]] = None,
    reported_literature: Optional[list[Any]] = None,
    *,
    stream_callback: Optional[Callable[[str], None]] = None,
    use_cache: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """
    Preflight a calculator request. Returns structured errors, warnings and review reasons using the ...

    Parameters
    ----------
    request : dict[str, Any]
        Full ACMG_calculate_classification request to preflight. Nested errors are co...
    variant_context : dict[str, Any]
        Calculator-shaped alternative to request: the same variant_context ACMG_calcu...
    rule_context : dict[str, Any]
        Calculator-shaped alternative to request: the same rule_context ACMG_calculat...
    evidence : list[Any]
        Calculator-shaped alternative to request: the same evidence list ACMG_calcula...
    blocking_issues : list[Any]
        Calculator-shaped alternative to request: the same blocking_issues list ACMG_...
    reported_literature : list[Any]
        Calculator-shaped alternative to request: the same optional reported_literatu...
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
            "request": request,
            "variant_context": variant_context,
            "rule_context": rule_context,
            "evidence": evidence,
            "blocking_issues": blocking_issues,
            "reported_literature": reported_literature,
        }.items()
        if v is not None
    }
    return get_shared_client().run_one_function(
        {
            "name": "ACMG_validate_evidence",
            "arguments": _args,
        },
        stream_callback=stream_callback,
        use_cache=use_cache,
        validate=validate,
    )


__all__ = ["ACMG_validate_evidence"]
