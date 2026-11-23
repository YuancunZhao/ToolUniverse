"""Runtime resolution and public-material snapshots for ClinGen CSpec rules."""

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _scene_id(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _mondo(value: Any) -> Optional[str]:
    text = _scene_id(value)
    if text is None:
        return None
    tail = text.rstrip("/").rsplit("/", 1)[-1].replace("_", ":").upper()
    if tail.startswith("MONDO:"):
        return tail
    if tail.isdigit():
        return f"MONDO:{tail}"
    return tail


def _inheritance(value: Any) -> Optional[str]:
    text = _scene_id(value)
    if text is None:
        return None
    normalized = text.strip().casefold()
    aliases = {
        "ad": ("HP:0000006", "autosomal dominant inheritance"),
        "hp:0000006": ("HP:0000006", "autosomal dominant inheritance"),
        "autosomal dominant inheritance": (
            "HP:0000006",
            "autosomal dominant inheritance",
        ),
        "ar": ("HP:0000007", "autosomal recessive inheritance"),
        "hp:0000007": ("HP:0000007", "autosomal recessive inheritance"),
        "autosomal recessive inheritance": (
            "HP:0000007",
            "autosomal recessive inheritance",
        ),
    }
    return aliases.get(normalized, (text, text.casefold()))[0]


def _inheritance_label(value: Optional[str]) -> Optional[str]:
    if value == "HP:0000006":
        return "autosomal dominant inheritance"
    if value == "HP:0000007":
        return "autosomal recessive inheritance"
    return value.casefold() if value else None


def _cache_dir() -> Path:
    configured = os.environ.get("TOOLUNIVERSE_CSPEC_RUNTIME_DIR")
    if configured:
        return Path(configured)
    return Path.home() / ".tooluniverse" / "cspec_runtime"


def load_cspec_snapshot(
    snapshot_id: str, cache_dir: Optional[Path] = None
) -> Dict[str, Any]:
    """Load a public-rule snapshot without any network access."""
    directory = cache_dir or _cache_dir()
    path = directory / f"{snapshot_id}.json"
    if not path.is_file():
        raise FileNotFoundError(f"unknown CSpec snapshot_id: {snapshot_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def _envelope(data: Dict[str, Any]) -> Dict[str, Any]:
    return {"status": "success", "data": data}


def _failed(reason: str, **extra) -> Dict[str, Any]:
    return _envelope({"resolution_status": "lookup_failed", "reason": reason, **extra})


def _candidate_entry(
    tool, candidate: Dict[str, Any]
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    specification_id = candidate["specification_id"]
    try:
        response = requests.get(candidate["api_url"], timeout=tool.timeout)
        response.raise_for_status()
        detail = response.json()
        if not isinstance(detail, dict):
            return None, "detail is not an object"
        rule_sets = detail.get("ruleSets")
        if not isinstance(rule_sets, list) or not rule_sets:
            return None, "detail has no rule set"
        rule_set = rule_sets[0]
        rule_set_id = tool._cspec_id(rule_set.get("@id"))
        if not rule_set_id:
            return None, "detail rule set has no id"
        genes = rule_set.get("genes")
        if genes:
            return None, "candidate scope remains gene-specific but unresolved"
        criteria, errors = tool._cspec_criteria_for_rule_sets(detail, [rule_set_id])
        if errors:
            return None, "; ".join(errors)
        entry = {
            "specification_id": specification_id,
            "version": candidate.get("version") or tool._cspec_version(detail),
            "url": candidate.get("url"),
            "api_url": candidate.get("api_url"),
            "rule_sets": [{"rule_set_id": rule_set_id, "genes": []}],
            "criterion_modifications": criteria,
            "missing_materials": [],
            "specification": detail,
        }
        return entry, None
    except Exception as exc:  # noqa: BLE001 - candidate remains unresolved
        return None, f"{type(exc).__name__}: {exc}"


def _select_entries(
    entries,
    mondo_id: Optional[str],
    inheritance_id: Optional[str],
):
    selected = []
    inheritance_label = _inheritance_label(inheritance_id)
    for entry in entries:
        for rule_set in entry.get("rule_sets") or []:
            for gene in rule_set.get("genes") or []:
                diseases = gene.get("diseases") or []
                if mondo_id and not any(
                    _mondo(disease.get("mondo_id")) == mondo_id for disease in diseases
                ):
                    continue
                if inheritance_label and not any(
                    str(item).casefold() == inheritance_label
                    for disease in diseases
                    for item in (disease.get("inheritance") or [])
                ):
                    continue
                selected.append((entry, rule_set))
    return selected


def _freeze(
    tool,
    arguments: Dict[str, Any],
    resolution_status: str,
    search: Dict[str, Any],
    selected: Optional[Tuple[Dict[str, Any], Dict[str, Any]]],
    scene: Dict[str, Any],
    scope_basis: str,
) -> Dict[str, Any]:
    criterion = scene.get("criterion")
    entry = selected[0] if selected else None
    rule_set = selected[1] if selected else None
    detail = entry.get("specification") if entry else None
    material = {
        "scene": scene,
        "search": search,
        "specification": detail,
        "resolution_status": resolution_status,
        "scope_basis": scope_basis,
    }
    material_sha = hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()
    resolution_id = f"cspec_{material_sha}"
    spec_id = entry.get("specification_id") if entry else None
    version = entry.get("version") if entry else None
    rule_set_id = rule_set.get("rule_set_id") if rule_set else None
    all_criteria = (entry.get("criterion_modifications") or []) if entry else []
    criteria = [
        item
        for item in all_criteria
        if not criterion or item.get("criterion", "").casefold() == criterion.casefold()
    ]
    if criterion and not criteria:
        return _envelope(
            {
                "resolution_status": "unresolved",
                "reason": f"criterion {criterion} is absent from the selected rule set",
                "candidates": [entry] if entry else [],
            }
        )
    official_page = entry.get("url") if entry else None
    if official_page and version:
        official_page = f"{official_page}?version={version}"
    data: Dict[str, Any] = {
        "resolution_status": resolution_status,
        "resolution_id": resolution_id,
        "historical": False,
        "spec_id": spec_id,
        "version": version,
        "rule_set_id": rule_set_id,
        "scene": scene,
        "scope_basis": scope_basis,
        "candidates": [] if resolution_status != "unresolved" else [entry],
        "criterion_count": len(criteria),
        "index_provenance": search.get("index_provenance", {}),
        "sources": {
            "index": search.get("request_url"),
            "api": entry.get("api_url") if entry else None,
            "official_page": official_page,
            "assertion_method": entry.get("assertion_method_url") if entry else None,
        },
        "material_sha256": material_sha,
    }
    if criterion:
        data["criteria"] = criteria
    directory = _cache_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{resolution_id}.json"
    data["snapshot_reused"] = path.is_file()
    snapshot = {
        "resolution_id": resolution_id,
        "material_sha256": material_sha,
        "scene": scene,
        "response": data,
        "public_material": material,
    }
    if not data["snapshot_reused"]:
        path.write_text(_canonical(snapshot) + "\n", encoding="utf-8")
    return _envelope(data)


def resolve_cspec(
    tool,
    arguments: Dict[str, Any],
    mtdna_scope: Dict[str, Any],
    mtdna_genes: frozenset,
) -> Dict[str, Any]:
    """Resolve one scene against the current Released index or replay a snapshot."""
    snapshot_id = arguments.get("snapshot_id")
    if snapshot_id:
        try:
            snapshot = load_cspec_snapshot(str(snapshot_id))
        except (FileNotFoundError, json.JSONDecodeError) as exc:
            return _failed(str(exc))
        data = dict(snapshot["response"])
        data["historical"] = True
        data["snapshot_reused"] = True
        return _envelope(data)

    gene = str(arguments.get("gene") or "").strip().upper()
    if not gene:
        return {"status": "error", "error": "Missing required parameter: gene"}
    scene = {
        "gene": gene,
        "mondo_id": _mondo(arguments.get("mondo_id")),
        "inheritance_id": _inheritance(arguments.get("inheritance_id")),
        "criterion": _scene_id(arguments.get("criterion")),
    }
    search = tool._search_cspec({"gene": gene})
    if search.get("status") != "success":
        return _failed(search.get("error", "CSpec lookup failed"))
    entries = list(search.get("data") or [])
    candidates = list(search.get("unresolved_scope_specs") or [])
    selected = _select_entries(entries, scene["mondo_id"], scene["inheritance_id"])
    if len(selected) > 1:
        return _envelope(
            {
                "resolution_status": "unresolved",
                "reason": "scene matches multiple rule sets; supply mondo_id and inheritance_id",
                "candidates": [entry for entry, _ in selected],
            }
        )
    entry = selected[0][0] if selected else None
    if entry and entry.get("missing_materials"):
        return _envelope(
            {
                "resolution_status": "unresolved",
                "reason": "selected specification materials are incomplete",
                "missing_materials": entry["missing_materials"],
                "candidates": [entry],
            }
        )
    if not selected and entries:
        return _envelope(
            {
                "resolution_status": "unresolved",
                "reason": "no rule set matches the requested scene",
                "candidates": entries,
            }
        )
    if selected and len(entry.get("rule_sets") or []) > 1:
        return _envelope(
            {
                "resolution_status": "unresolved",
                "reason": "scene matches multiple rule sets within one specification",
                "candidates": [entry],
            }
        )

    resolved_candidates = []
    for candidate in candidates:
        resolved, error = _candidate_entry(tool, candidate)
        if resolved is None:
            return _envelope(
                {
                    "resolution_status": "unresolved",
                    "reason": error or "candidate scope cannot be verified",
                    "candidates": [candidate],
                }
            )
        spec_id = candidate["specification_id"]
        if spec_id == mtdna_scope["specification_id"]:
            if (
                candidate.get("version") != mtdna_scope["version"]
                or resolved["rule_sets"][0]["rule_set_id"] != mtdna_scope["rule_set_id"]
                or gene not in mtdna_genes
            ):
                return _envelope(
                    {
                        "resolution_status": "unresolved",
                        "reason": "GN015 scope is not the verified pinned rule set for this gene",
                        "candidates": [candidate],
                    }
                )
            resolved["scope_basis"] = "verified_mtdna_37_gene_scope"
        else:
            resolved["scope_basis"] = "released_rule_set_without_gene_binding"
        resolved_candidates.append(resolved)

    all_entries = entries + resolved_candidates
    if not selected and resolved_candidates:
        if len(resolved_candidates) == 1:
            selected = [
                (resolved_candidates[0], resolved_candidates[0]["rule_sets"][0])
            ]
        else:
            selected = _select_entries(
                resolved_candidates, scene["mondo_id"], scene["inheritance_id"]
            )
        if len(selected) != 1:
            return _envelope(
                {
                    "resolution_status": "unresolved",
                    "reason": "generic candidates do not yield one scene-compatible rule set",
                    "candidates": resolved_candidates,
                }
            )
        entry = selected[0][0]
    if not all_entries:
        return _freeze(
            tool,
            arguments,
            "no_applicable_spec",
            search,
            None,
            scene,
            "current_index_exhausted",
        )
    if not selected:
        return _envelope(
            {
                "resolution_status": "unresolved",
                "reason": "no applicable rule set could be verified",
                "candidates": all_entries,
            }
        )
    scope_basis = entry.get("scope_basis") or "released_index_gene_binding"
    return _freeze(tool, arguments, "resolved", search, selected[0], scene, scope_basis)
