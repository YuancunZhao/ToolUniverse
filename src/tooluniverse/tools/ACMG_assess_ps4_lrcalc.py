"""
ACMG_assess_ps4_lrcalc

Evaluate independent case-control carrier counts with the Rowlands 2024 PS4-LRCalc standard model...
"""

from typing import Any, Optional, Callable
from ._shared_client import get_shared_client


def ACMG_assess_ps4_lrcalc(
    variant_context: dict[str, Any],
    target_or_association: float,
    target_or_association_rationale: str,
    cohorts: list[Any],
    target_or_non_association: Optional[float] = 1.0,
    cohort_overlap: Optional[dict[str, Any]] = None,
    rule_context: Optional[dict[str, Any]] = None,
    *,
    stream_callback: Optional[Callable[[str], None]] = None,
    use_cache: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """
    Evaluate independent case-control carrier counts with the Rowlands 2024 PS4-LRCalc standard model...

    Parameters
    ----------
    variant_context : dict[str, Any]

    target_or_association : float
        Prespecified odds ratio under the association hypothesis; must be finite and ...
    target_or_association_rationale : str
        Prospective rationale for the selected target odds ratio.
    target_or_non_association : float
        Odds ratio under non-association; must not exceed the association target.
    cohorts : list[Any]

    cohort_overlap : dict[str, Any]
        Required for aggregation of two or more cohorts; unknown or overlapping cohor...
    rule_context : dict[str, Any]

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
            "variant_context": variant_context,
            "target_or_association": target_or_association,
            "target_or_association_rationale": target_or_association_rationale,
            "target_or_non_association": target_or_non_association,
            "cohorts": cohorts,
            "cohort_overlap": cohort_overlap,
            "rule_context": rule_context,
        }.items()
        if v is not None
    }
    return get_shared_client().run_one_function(
        {
            "name": "ACMG_assess_ps4_lrcalc",
            "arguments": _args,
        },
        stream_callback=stream_callback,
        use_cache=use_cache,
        validate=validate,
    )


__all__ = ["ACMG_assess_ps4_lrcalc"]
