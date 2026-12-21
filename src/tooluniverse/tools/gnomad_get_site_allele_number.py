"""
gnomad_get_site_allele_number

Auditable per-callset site allele number (AN) for a GRCh38 locus from the official gnomAD v4.1 al...
"""

from typing import Any, Optional, Callable
from ._shared_client import get_shared_client


def gnomad_get_site_allele_number(
    chrom: Optional[str] = None,
    pos: Optional[int] = None,
    variant_id: Optional[str] = None,
    release: Optional[str] = "4.1",
    dataset: Optional[str] = "gnomad_r4",
    reference_genome: Optional[str] = "GRCh38",
    callsets: Optional[list[str]] = None,
    include_observation: Optional[bool] = True,
    *,
    source_mode: str = "auto",
    refresh: bool = False,
    stream_callback: Optional[Callable[[str], None]] = None,
    use_cache: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """
    Auditable per-callset site allele number (AN) for a GRCh38 locus from the official gnomAD v4.1 al...

    Parameters
    ----------
    chrom : str
        Chromosome with or without `chr` ('1', 'chr1', 'X', 'M'); required unless var...
    pos : int
        1-based position on `reference_genome`.
    variant_id : str
        gnomAD variant id chrom-pos-ref-alt (e.g. '1-55039909-T-C'). When given, chro...
    release : str
        gnomAD release with all-sites files. Only 4.1 exists; any other value is a `m...
    dataset : str
        Dataset the all-sites files belong to. Only gnomad_r4 has all-sites files; gn...
    reference_genome : str
        Assembly of the all-sites coordinates.
    callsets : list[str]
        Callsets to report. There is no joint all-sites file; 'joint' is rejected.
    include_observation : bool
        Store a content-addressed allele_number receipt in the frequency-observation ...
    source_mode : str
        Use configured local data or online (auto), force online, or require local AN.
    refresh : bool
        Bypass cached remote groups.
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
    if callsets is None:
        callsets = ["exome", "genome"]
    # Strip None values so optional parameters don't trigger schema validation errors
    _args = {
        k: v
        for k, v in {
            "chrom": chrom,
            "pos": pos,
            "variant_id": variant_id,
            "release": release,
            "dataset": dataset,
            "reference_genome": reference_genome,
            "callsets": callsets,
            "include_observation": include_observation,
            "source_mode": source_mode,
            "refresh": refresh,
        }.items()
        if v is not None
    }
    return get_shared_client().run_one_function(
        {
            "name": "gnomad_get_site_allele_number",
            "arguments": _args,
        },
        stream_callback=stream_callback,
        use_cache=use_cache,
        validate=validate,
    )


__all__ = ["gnomad_get_site_allele_number"]
