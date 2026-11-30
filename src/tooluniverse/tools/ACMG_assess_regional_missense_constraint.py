"""
ACMG_assess_regional_missense_constraint

Assess a published gnomAD regional missense OE observation as one ACMG evidence criterion. Defaul...
"""

from typing import Any, Optional, Callable
from ._shared_client import get_shared_client


def ACMG_assess_regional_missense_constraint(
    gene: str,
    transcript: str,
    consequence: str,
    variant_position: dict[str, Any],
    missense_mechanism: str,
    cspec: dict[str, Any],
    oe: Optional[float] = None,
    oe_source: Optional[dict[str, Any]] = None,
    calibration: Optional[str] = "2026_v3",
    depletion_evidence: Optional[dict[str, Any]] = None,
    hotspot_or_critical_domain_evidence: Optional[dict[str, Any]] = None,
    *,
    stream_callback: Optional[Callable[[str], None]] = None,
    use_cache: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """
    Assess a published gnomAD regional missense OE observation as one ACMG evidence criterion. Defaul...

    Parameters
    ----------
    gene : str
        HGNC gene symbol.
    transcript : str
        Versioned MANE Ensembl transcript.
    consequence : str
        Sequence Ontology consequence for the selected transcript.
    variant_position : dict[str, Any]
        One-based position using the supplied region assembly.
    missense_mechanism : str
        Disease mechanism of the gene: common means missense variants are a common me...
    cspec : dict[str, Any]
        Applicable CSpec status, sourced PM1 precedence, and research calibration pol...
    oe : float
        Raw observed/expected value from the released MCR row. Required for assessment.
    oe_source : dict[str, Any]
        Released gnomAD MCR observation and one-based inclusive boundaries. Required ...
    calibration : str
        Select the v3 preprint by default or explicitly request the legacy PM1/BP4 ca...
    depletion_evidence : dict[str, Any]
        Source-supported significant local depletion for a pathogenic criterion.
    hotspot_or_critical_domain_evidence : dict[str, Any]
        Independent evidence and maximum strength for the explicit legacy PM1 route.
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
            "transcript": transcript,
            "consequence": consequence,
            "variant_position": variant_position,
            "missense_mechanism": missense_mechanism,
            "cspec": cspec,
            "oe": oe,
            "oe_source": oe_source,
            "calibration": calibration,
            "depletion_evidence": depletion_evidence,
            "hotspot_or_critical_domain_evidence": hotspot_or_critical_domain_evidence,
        }.items()
        if v is not None
    }
    return get_shared_client().run_one_function(
        {
            "name": "ACMG_assess_regional_missense_constraint",
            "arguments": _args,
        },
        stream_callback=stream_callback,
        use_cache=use_cache,
        validate=validate,
    )


__all__ = ["ACMG_assess_regional_missense_constraint"]
