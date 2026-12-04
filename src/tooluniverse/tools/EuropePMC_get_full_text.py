"""
EuropePMC_get_full_text

Retrieve structured full text for a PMC ID or PMID when accessible. The default output includes a...
"""

from collections.abc import Callable
from typing import Any, Optional

from ._shared_client import get_shared_client


def EuropePMC_get_full_text(
    pmcid: str | None = None,
    pmid: str | None = None,
    max_section_chars: int | None = 50000,
    table_id: str | None = None,
    row_offset: int | None = 0,
    row_limit: int | None = 100,
    max_cell_chars: int | None = 5000,
    include_supplements: bool | None = False,
    *,
    stream_callback: Callable[[str], None] | None = None,
    use_cache: bool = False,
    validate: bool = True,
) -> dict[str, Any]:
    """
    Retrieve structured full text for a PMC ID or PMID when accessible. The default output includes a...

    Parameters
    ----------
    pmcid : str
        PubMed Central ID (e.g., 'PMC7096075' or '7096075'). Preferred identifier.
    pmid : str
        PubMed ID (e.g., '32226684'). Will be auto-resolved to a PMC ID via Europe PM...
    max_section_chars : int
        Maximum characters per section in the output. Longer sections are truncated.
    table_id : str
        Return the rows of this one table instead of the article overview: the table'...
    row_offset : int
        First body row to return, counting from 0. Row numbers in the result count fr...
    row_limit : int
        Most body rows to return in one page. Use next_row_offset to continue.
    max_cell_chars : int
        Most characters kept in one cell. A longer cell is cut and marked, and cells_...
    include_supplements : bool
        Add data.supplementary_materials: every supplementary file the article declar...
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
            "pmcid": pmcid,
            "pmid": pmid,
            "max_section_chars": max_section_chars,
            "table_id": table_id,
            "row_offset": row_offset,
            "row_limit": row_limit,
            "max_cell_chars": max_cell_chars,
            "include_supplements": include_supplements,
        }.items()
        if v is not None
    }
    return get_shared_client().run_one_function(
        {
            "name": "EuropePMC_get_full_text",
            "arguments": _args,
        },
        stream_callback=stream_callback,
        use_cache=use_cache,
        validate=validate,
    )


__all__ = ["EuropePMC_get_full_text"]
