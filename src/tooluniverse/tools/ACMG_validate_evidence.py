"""
ACMG_validate_evidence

Preflight a calculator request. Returns structured errors, warnings and review reasons using the ...
"""

from typing import Any, Optional, Callable
from ._shared_client import get_shared_client


def ACMG_validate_evidence(
    request: dict[str, Any],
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
    _args = {k: v for k, v in {"request": request}.items() if v is not None}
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
