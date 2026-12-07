"""
gnomad_get_regional_missense_constraint

Look up the published gnomAD regional missense constraint (MCR) record that covers one transcript...
"""

from typing import Any, Optional, Callable
from ._shared_client import get_shared_client


def gnomad_get_regional_missense_constraint(
    release: str,
    reference_genome: str,
    gene: str,
    transcript: str,
    chrom: str,
    position: int,
    *,
    stream_callback: Optional[Callable[[str], None]] = None,
    use_cache: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """
    Look up the published gnomAD regional missense constraint (MCR) record that covers one transcript...

    Parameters
    ----------
    release : str
        gnomAD release that published the regional records. 4.1.1 is built on GRCh38 ...
    reference_genome : str
        Assembly of `chrom` and `position`. It must be the assembly the release is bu...
    gene : str
        HGNC gene symbol as the provider spells it (e.g. 'TNNC1'). It is checked agai...
    transcript : str
        Versioned Ensembl transcript, e.g. 'ENST00000232975.8'. The version is verifi...
    chrom : str
        Nuclear chromosome of the variant, e.g. 'chr3' or '3'. The regional records p...
    position : int
        One-based genomic base of the variant in the named assembly.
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
            "release": release,
            "reference_genome": reference_genome,
            "gene": gene,
            "transcript": transcript,
            "chrom": chrom,
            "position": position,
        }.items()
        if v is not None
    }
    return get_shared_client().run_one_function(
        {
            "name": "gnomad_get_regional_missense_constraint",
            "arguments": _args,
        },
        stream_callback=stream_callback,
        use_cache=use_cache,
        validate=validate,
    )


__all__ = ["gnomad_get_regional_missense_constraint"]
