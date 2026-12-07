"""Runtime resolution and public-material snapshots for ClinGen CSpec rules."""

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from .cspec_combination import (
    build_combination_material,
    official_combination_panel,
    page_visible_text,
)
from .cspec_material import fetch_attachment, resolve_attachments
from .cspec_points import build_gn019_point_material
from .cspec_scope import (
    MITOCHONDRIAL_SCOPE,
    gene_in_scope,
    rule_set_title,
    scope_class,
    verify_rule_set_scope,
)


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
    """Load and authenticate a public-rule snapshot without network access."""
    if not isinstance(snapshot_id, str) or not re.fullmatch(
        r"cspec_[0-9a-f]{64}", snapshot_id
    ):
        raise ValueError(f"invalid CSpec snapshot_id: {snapshot_id!r}")
    directory = cache_dir or _cache_dir()
    path = directory / f"{snapshot_id}.json"
    if path.is_symlink():
        raise ValueError("CSpec snapshot symlinks are not allowed")
    if not path.is_file():
        raise FileNotFoundError(f"unknown CSpec snapshot_id: {snapshot_id}")
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(snapshot, dict):
        raise ValueError("CSpec snapshot must be an object")
    material = snapshot.get("public_material")
    response = snapshot.get("response")
    if not isinstance(material, dict) or not isinstance(response, dict):
        raise ValueError("CSpec snapshot is missing public material or response")
    material_sha = hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()
    if (
        snapshot.get("material_sha256") != material_sha
        or response.get("material_sha256") != material_sha
        or snapshot_id != f"cspec_{material_sha}"
    ):
        raise ValueError("CSpec snapshot material_sha256 does not match its content")
    if (
        snapshot.get("resolution_id") != snapshot_id
        or response.get("resolution_id") != snapshot_id
    ):
        raise ValueError("CSpec snapshot resolution_id does not match its filename")
    identity = material.get("identity")
    scene = material.get("scene")
    if not isinstance(identity, dict) or not isinstance(scene, dict):
        raise ValueError("CSpec snapshot is missing its identity or scene")
    for key in ("spec_id", "version", "rule_set_id"):
        if response.get(key) != identity.get(key):
            raise ValueError(f"CSpec snapshot response identity mismatch: {key}")
    if response.get("scene") != scene or snapshot.get("scene") != scene:
        raise ValueError("CSpec snapshot response scene does not match public material")
    resolution_status = response.get("resolution_status")
    if resolution_status not in {"resolved", "no_applicable_spec"}:
        raise ValueError("CSpec snapshot has a non-executable resolution status")
    if material.get("resolution_status") != resolution_status:
        raise ValueError(
            "CSpec snapshot resolution_status does not match public material"
        )
    identity_values = [
        identity.get(key) for key in ("spec_id", "version", "rule_set_id")
    ]
    if resolution_status == "resolved" and any(
        not isinstance(value, str) or not value.strip() for value in identity_values
    ):
        raise ValueError("resolved CSpec snapshot has an incomplete identity")
    if resolution_status == "no_applicable_spec" and any(
        value is not None for value in identity_values
    ):
        raise ValueError(
            "no_applicable_spec snapshot must have a null specification identity"
        )
    expected_method = (
        (material.get("combination") or {}).get("method")
        if resolution_status == "resolved"
        else "tavtigian2020"
    )
    if response.get("combination_method", expected_method) != expected_method:
        raise ValueError(
            "CSpec snapshot combination_method does not match its material"
        )
    replay = material.get("historical_replay")
    if replay is not None:
        if not isinstance(replay, dict):
            raise ValueError("CSpec historical replay metadata must be an object")
        original_material = dict(material)
        del original_material["historical_replay"]
        original_sha = hashlib.sha256(
            _canonical(original_material).encode("utf-8")
        ).hexdigest()
        original_id = f"cspec_{original_sha}"
        if replay != {
            "resolution_id": original_id,
            "material_sha256": original_sha,
        }:
            raise ValueError(
                "CSpec historical replay is not bound to the original material"
            )
        if (
            response.get("historical") is not True
            or response.get("current_index_reconfirmed") is not False
            or response.get("replayed_from") != original_id
        ):
            raise ValueError(
                "CSpec historical replay labels do not match their material"
            )
    elif response.get("historical") is True or "replayed_from" in response:
        raise ValueError("current CSpec snapshot cannot claim historical replay")
    return snapshot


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
        detail_id = tool._cspec_id(detail.get("@id"))
        if detail_id and detail_id != specification_id:
            return None, "detail specification id does not match the candidate"
        detail_version = tool._cspec_version(detail)
        if candidate.get("version") and detail_version != candidate["version"]:
            return None, "detail version does not match the candidate"
        rule_sets = detail.get("ruleSets")
        if not isinstance(rule_sets, list) or not rule_sets:
            return None, "detail has no rule set"
        requested_ids = set(candidate.get("rule_set_ids") or [])
        selected_rule_sets = []
        for rule_set in rule_sets:
            rule_set_id = tool._cspec_id(rule_set.get("@id"))
            if rule_set_id and (not requested_ids or rule_set_id in requested_ids):
                selected_rule_sets.append(
                    {"rule_set_id": rule_set_id, "genes": rule_set.get("genes") or []}
                )
        if not selected_rule_sets:
            return None, "detail does not contain the candidate rule_set_id"
        rule_set_ids = [item["rule_set_id"] for item in selected_rule_sets]
        criteria, errors = tool._cspec_criteria_for_rule_sets(detail, rule_set_ids)
        if errors:
            return None, "; ".join(errors)
        missing = []
        covered_ids = {item["rule_set_id"] for item in criteria}
        for rule_set_id in rule_set_ids:
            if rule_set_id not in covered_ids:
                missing.append(f"criterion_specifications (rule_set_id={rule_set_id})")
        assertion_method = detail.get("assertionMethod")
        assertion_url = (
            str(assertion_method.get("url") or "")
            if isinstance(assertion_method, dict)
            else ""
        )
        if not assertion_url:
            missing.append("assertion_method")
        entry = {
            "specification_id": specification_id,
            "version": candidate.get("version") or detail_version,
            "url": candidate.get("url"),
            "api_url": candidate.get("api_url"),
            "rule_sets": selected_rule_sets,
            "criterion_modifications": criteria,
            "missing_materials": missing,
            "assertion_method_url": assertion_url or None,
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
    """Explicit index bindings that cover the requested scene.

    A binding constrains only what it states: one that lists diseases must
    contain the requested MONDO id, and one that lists modes of inheritance
    must contain the requested mode. A binding with no mode (the live GN014
    nuclear rule sets, 2026-12-01) is silent on mode and does not constrain
    it; a binding that states a different mode is a real scope gap.
    """
    selected = []
    inheritance_label = _inheritance_label(inheritance_id)
    for entry in entries:
        for rule_set in entry.get("rule_sets") or []:
            for gene in rule_set.get("genes") or []:
                for disease in gene.get("diseases") or []:
                    if mondo_id and _mondo(disease.get("mondo_id")) != mondo_id:
                        continue
                    inheritance = disease.get("inheritance") or []
                    if (
                        inheritance_label
                        and inheritance
                        and not any(
                            str(item).casefold() == inheritance_label
                            for item in inheritance
                        )
                    ):
                        continue
                    selected.append((entry, rule_set))
                    break
    return selected


def _bound_scenes(entries):
    """Disease/mode bindings of a gene's explicit specifications, for review."""
    bound = []
    seen = set()
    for entry in entries:
        for rule_set in entry.get("rule_sets") or []:
            diseases = []
            for gene in rule_set.get("genes") or []:
                for disease in gene.get("diseases") or []:
                    item = {
                        "mondo_id": disease.get("mondo_id"),
                        "inheritance": list(disease.get("inheritance") or []),
                    }
                    if item not in diseases:
                        diseases.append(item)
            key = (entry.get("specification_id"), rule_set.get("rule_set_id"))
            if key not in seen:
                seen.add(key)
                bound.append(
                    {
                        "specification_id": entry.get("specification_id"),
                        "version": entry.get("version"),
                        "rule_set_id": rule_set.get("rule_set_id"),
                        "diseases": diseases,
                    }
                )
    return bound


def _fetch_page(tool, url: str) -> Tuple[str, str]:
    """Fetch a public page and return (text, sha256 of the text as stored)."""
    text = _fetch_text(tool, url)
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def _scope_exclusion(record, gene, basis, status, error=None):
    return {
        "specification_id": record["specification_id"],
        "version": record.get("version"),
        "rule_set_id": record["rule_set_id"],
        "scope": record.get("scope"),
        "scope_statement": record.get("scope_statement"),
        "reason": "gene_not_in_rule_set_scope",
        "gene": gene,
        "verification": {
            "basis": basis,
            "status": status,
            "page_url": record.get("page_url"),
            "displayed_version": record.get("displayed_version"),
            "page_sha256": record.get("page_sha256"),
            "rule_set_id": record["rule_set_id"],
            "error": error,
        },
    }


def _traverse_pinned_scope(tool, pinned, mtdna_scope, gene):
    """Re-bind a search-time pinned rule set to its version-bound page.

    The search removed the rule set on a frozen local fact. Before the
    resolver relies on that, it reads the page bound to the same version: the
    page must display that version and title the rule set with the registered
    statement. A page that cannot be fetched leaves the frozen fact standing
    but is disclosed as not freshly verified; a page that contradicts it is
    an error the caller must not fall back over.

    Returns ``(exclusion, contradiction_reason)``; exactly one is non-None.
    """
    spec_id = pinned["specification_id"]
    version = pinned.get("version")
    rule_set_id = pinned["rule_set_id"]
    record = {
        "specification_id": spec_id,
        "version": version,
        "rule_set_id": rule_set_id,
        "scope": scope_class(mtdna_scope.get("scope_statement")),
        "scope_statement": mtdna_scope.get("scope_statement"),
        "page_url": None,
        "displayed_version": None,
        "page_sha256": None,
    }
    page_url = f"{pinned.get('url')}?version={version}"
    try:
        page_text, page_sha = _fetch_page(tool, page_url)
    except Exception as exc:  # noqa: BLE001 - disclosed, never silently verified
        record["page_url"] = page_url
        return (
            _scope_exclusion(
                record,
                gene,
                "pinned_index_identity",
                "page_unavailable",
                f"{type(exc).__name__}: {exc}",
            ),
            None,
        )
    verified, error = verify_rule_set_scope(
        page_text, page_url, spec_id, version, rule_set_id, page_sha
    )
    where = f"pinned rule set {spec_id} version {version!r} / {rule_set_id}"
    if error:
        return None, f"{where} is contradicted by its version-bound page: {error}"
    if verified is None or verified.get("scope") != record["scope"]:
        return None, (
            f"{where} is contradicted by its version-bound page: the rule set "
            "is no longer titled with its registered scope statement"
        )
    return (
        _scope_exclusion(verified, gene, "official_rule_set_title", "verified"),
        None,
    )


def _fetch_text(tool, url: str) -> str:
    response = requests.get(url, timeout=tool.timeout)
    response.raise_for_status()
    text = getattr(response, "text", None)
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"public material is empty: {url}")
    return text


def _official_material(
    tool,
    entry: Dict[str, Any],
    rule_set: Dict[str, Any],
    scene: Dict[str, Any],
    verify_scope: bool,
    page_text: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Same-version public material of one rule set.

    ``page_text`` lets a caller that already fetched the version-bound page
    (to read the rule set's scope) hand it over instead of fetching it twice.
    """
    spec_id = entry["specification_id"]
    version = entry.get("version")
    rule_set_id = rule_set["rule_set_id"]
    if not isinstance(version, str) or not version:
        return None, "Released specification has no exact string version"
    if not scene.get("mondo_id") or not scene.get("inheritance_id"):
        return None, "a complete MONDO and inheritance scene is required"
    page_url = entry.get("url")
    if not page_url:
        return None, "official page URL is missing"
    page_url = f"{page_url}?version={version}"
    assertion_url = entry.get("assertion_method_url")
    if not assertion_url:
        return None, "assertion method URL is missing"
    try:
        if page_text is None:
            page_text = _fetch_text(tool, page_url)
        # The page's own statement of the scene comes first: for a candidate
        # with no index binding it is the most informative reason to stop.
        if verify_scope:
            page_normalized = page_visible_text(page_text).casefold()
            required_scope = (
                scene["gene"],
                scene["mondo_id"],
                _inheritance_label(scene["inheritance_id"]),
            )
            if any(
                str(value).casefold() not in page_normalized for value in required_scope
            ):
                return (
                    None,
                    "official page does not verify the candidate gene-disease-inheritance scope",
                )
        assertion_text = _fetch_text(tool, assertion_url)
        try:
            assertion_payload = json.loads(assertion_text)
        except json.JSONDecodeError:
            assertion_payload = None
        if isinstance(assertion_payload, dict):
            assertion_data = assertion_payload.get("data") or {}
            assertion_content = assertion_data.get("entContent") or {}
            if assertion_content:
                if assertion_content.get("version") != version:
                    return (
                        None,
                        "assertion method is not bound to the same specification version",
                    )
                if (
                    assertion_content.get("namespace") != spec_id
                    or assertion_data.get("entId") != spec_id
                ):
                    return (
                        None,
                        "assertion method is not bound to the same specification",
                    )
            else:
                if assertion_payload.get("version") != version:
                    return (
                        None,
                        "assertion method is not bound to the same specification version",
                    )
                assertion_spec = assertion_payload.get(
                    "specification"
                ) or assertion_payload.get("spec_id")
                if assertion_spec and assertion_spec != spec_id:
                    return (
                        None,
                        "assertion method is not bound to the same specification",
                    )
        else:
            assertion_normalized = " ".join(assertion_text.split()).casefold()
            if spec_id.casefold() not in assertion_normalized or (
                f"version {version}".casefold() not in assertion_normalized
            ):
                return (
                    None,
                    "assertion method is not bound to the same specification version",
                )
        # The method follows the official panel the rule set's page carries.
        # A point table goes to the verified point builder, which pins the
        # identity and values it was verified against and refuses any other.
        panel = official_combination_panel(page_text, rule_set_id)
        if panel == "both":
            return None, (
                "official rule set carries both a point table and a "
                "combination table; the combination method cannot be selected"
            )
        if panel == "points":
            combination, error = build_gn019_point_material(
                spec_id, version, rule_set_id, page_url, page_text
            )
        elif (
            panel is None
            and rule_set_title(page_text, rule_set_id)[1] is None
            and "rules for combining criteria"
            not in page_visible_text(page_text).casefold()
        ):
            # The page renders the rule set and carries no table for
            # combining its criteria in any form (the 2020 specifications do
            # this): there is no official method to derive from this material.
            return None, (
                "official page carries the rule set's criterion "
                "specifications but neither a Rules for Combining Criteria "
                "chapter nor a point table; no combination method can be "
                "derived from this material"
            )
        else:
            combination, error = build_combination_material(
                spec_id, version, rule_set_id, page_url, page_text
            )
        if error:
            return None, error
        # Documents the rule set's own Files & Images panel references are
        # rule material: they must be traceable and available, or the rule
        # set cannot be executed from this material.
        referenced, error = resolve_attachments(
            tool, page_text, rule_set_id, page_url, version
        )
        if error:
            return None, f"referenced rule material cannot be verified: {error}"
        attachments = referenced["attachments"]
        # Attachments declared by the API itself (absent in the live detail
        # response) are documents too, and go through the same bounded fetch.
        for attachment in (entry.get("specification") or {}).get("attachments") or []:
            attachment_url = (
                attachment.get("url") if isinstance(attachment, dict) else attachment
            )
            if not isinstance(attachment_url, str) or not attachment_url.strip():
                return None, "an official attachment has no usable URL"
            record, error = fetch_attachment(
                tool,
                {
                    "label": "API attachment",
                    "kind": "file",
                    "required": True,
                    "url": attachment_url,
                    "page_version": version,
                    "linked_from": entry.get("api_url"),
                },
            )
            if record is None:
                return None, f"referenced rule material cannot be verified: {error}"
            attachments.append(record)
        return (
            {
                "official_page": {
                    "url": page_url,
                    "text": page_text,
                    "sha256": hashlib.sha256(page_text.encode("utf-8")).hexdigest(),
                },
                "assertion_method": {
                    "url": assertion_url,
                    "text": assertion_text,
                    "sha256": hashlib.sha256(
                        assertion_text.encode("utf-8")
                    ).hexdigest(),
                },
                "attachments": attachments,
                "attachment_material": referenced["attachment_material"],
                "combination": combination,
            },
            None,
        )
    except Exception as exc:  # noqa: BLE001 - incomplete public material blocks execution
        return None, f"{type(exc).__name__}: {exc}"


def _freeze(
    arguments: Dict[str, Any],
    resolution_status: str,
    search: Dict[str, Any],
    selected: Optional[Tuple[Dict[str, Any], Dict[str, Any]]],
    scene: Dict[str, Any],
    scope_basis: str,
    verified_material: Optional[Dict[str, Any]] = None,
    scope_exclusions: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    criterion = scene.get("criterion")
    entry = selected[0] if selected else None
    rule_set = selected[1] if selected else None
    detail = entry.get("specification") if entry else None
    spec_id = entry.get("specification_id") if entry else None
    version = entry.get("version") if entry else None
    rule_set_id = rule_set.get("rule_set_id") if rule_set else None
    material = {
        "identity": {
            "spec_id": spec_id,
            "version": version,
            "rule_set_id": rule_set_id,
        },
        "scene": scene,
        "search": search,
        "specification": detail,
        "resolution_status": resolution_status,
        "scope_basis": scope_basis,
    }
    # Only present when a known-scope rule set was judged inapplicable, so the
    # material (and the resolution id) of every unaffected scene is unchanged.
    if scope_exclusions:
        material["scope_exclusions"] = scope_exclusions
    if resolution_status == "resolved":
        if not verified_material:
            return _envelope(
                {
                    "resolution_status": "unresolved",
                    "reason": "verified same-version public materials are required",
                    "candidates": [_candidate_receipt(entry)] if entry else [],
                    **(
                        {"scope_exclusions": scope_exclusions}
                        if scope_exclusions
                        else {}
                    ),
                }
            )
        material.update(verified_material)
    material_sha = hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()
    resolution_id = f"cspec_{material_sha}"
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
                "candidates": [_candidate_receipt(entry)] if entry else [],
                **({"scope_exclusions": scope_exclusions} if scope_exclusions else {}),
            }
        )
    data: Dict[str, Any] = {
        "resolution_status": resolution_status,
        "resolution_id": resolution_id,
        "combination_method": (
            (verified_material or {}).get("combination", {}).get("method")
            if resolution_status == "resolved"
            else "tavtigian2020"
        ),
        "historical": False,
        "current_index_reconfirmed": True,
        "spec_id": spec_id,
        "version": version,
        "rule_set_id": rule_set_id,
        "scene": scene,
        "scope_basis": scope_basis,
        "candidates": [],
        "criterion_count": len(criteria),
        "index_provenance": search.get("index_provenance", {}),
        "sources": {
            "index": search.get("request_url"),
            "api": entry.get("api_url") if entry else None,
            "official_page": (verified_material or {})
            .get("official_page", {})
            .get("url"),
            "assertion_method": (verified_material or {})
            .get("assertion_method", {})
            .get("url"),
        },
        "material_sha256": material_sha,
    }
    if scope_exclusions:
        data["scope_exclusions"] = scope_exclusions
    if "attachment_material" in material:
        # The short receipt carries every attachment's provenance; the bounded
        # extracted text stays in the snapshot.
        data["attachment_material"] = material["attachment_material"]
        data["attachments"] = [
            {key: value for key, value in item.items() if key != "text"}
            for item in material.get("attachments") or []
        ]
    if criterion:
        data["criteria"] = criteria
    directory = _cache_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{resolution_id}.json"
    snapshot = {
        "resolution_id": resolution_id,
        "material_sha256": material_sha,
        "scene": scene,
        "response": data,
        "public_material": material,
    }
    if path.exists() or path.is_symlink():
        try:
            load_cspec_snapshot(resolution_id)
        except (OSError, ValueError) as exc:
            return _failed(f"cached CSpec snapshot is invalid: {exc}")
        data["snapshot_reused"] = True
    else:
        data["snapshot_reused"] = False
        snapshot["response"] = data
        path.write_text(_canonical(snapshot) + "\n", encoding="utf-8")
    return _envelope(data)


def _request_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "gene": str(arguments.get("gene") or "").strip().upper(),
        "mondo_id": _mondo(arguments.get("mondo_id")),
        "inheritance_id": _inheritance(arguments.get("inheritance_id")),
        "criterion": _scene_id(arguments.get("criterion")),
    }


def _historical_replay(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    material = snapshot["public_material"]
    if "historical_replay" in material:
        return snapshot
    original_id = snapshot["resolution_id"]
    replay_material = dict(material)
    replay_material["historical_replay"] = {
        "resolution_id": original_id,
        "material_sha256": snapshot["material_sha256"],
    }
    material_sha = hashlib.sha256(
        _canonical(replay_material).encode("utf-8")
    ).hexdigest()
    resolution_id = f"cspec_{material_sha}"
    response = dict(snapshot["response"])
    response.update(
        resolution_id=resolution_id,
        historical=True,
        current_index_reconfirmed=False,
        snapshot_reused=True,
        material_sha256=material_sha,
        replayed_from=original_id,
    )
    replay = {
        "resolution_id": resolution_id,
        "material_sha256": material_sha,
        "scene": snapshot["scene"],
        "response": response,
        "public_material": replay_material,
    }
    directory = _cache_dir()
    path = directory / f"{resolution_id}.json"
    if path.exists() or path.is_symlink():
        return load_cspec_snapshot(resolution_id)
    path.write_text(_canonical(replay) + "\n", encoding="utf-8")
    return replay


def _candidate_receipt(entry):
    """A candidate as a receipt names it.

    Identity, rule sets, gaps and scope are what a reviewer needs to see; the
    specification's whole API detail (hundreds of kilobytes for a rule set with
    many criteria) is not repeated into an unresolved receipt.
    """
    if not isinstance(entry, dict) or "rule_sets" not in entry:
        return entry
    detail = entry.get("specification") or {}
    return {
        "specification_id": entry.get("specification_id"),
        "version": entry.get("version"),
        "url": entry.get("url"),
        "api_url": entry.get("api_url"),
        "vcep": entry.get("vcep"),
        "rule_sets": [
            {
                "rule_set_id": rule_set.get("rule_set_id"),
                "genes": [
                    gene.get("symbol") or gene.get("label")
                    for gene in rule_set.get("genes") or []
                ],
            }
            for rule_set in entry.get("rule_sets") or []
        ],
        "criterion_count": len(entry.get("criterion_modifications") or []),
        "missing_materials": list(entry.get("missing_materials") or []),
        "rule_set_scope": entry.get("rule_set_scope"),
        "scope_basis": entry.get("scope_basis"),
        "specification": {
            "label": detail.get("label"),
            "cspecStatus": detail.get("cspecStatus"),
            "lastUpdated": detail.get("lastUpdated"),
        },
    }


def _unresolved(reason, candidates, **extra):
    return _envelope(
        {
            "resolution_status": "unresolved",
            "reason": reason,
            "candidates": [_candidate_receipt(item) for item in candidates],
            **extra,
        }
    )


# Argument names of neighbouring tools that a caller may reach for by habit.
# Each is reported rather than dropped: a dropped disease would quietly resolve
# a gene-only scene, whose receipt cannot bind the calculator.
_RESOLVER_MISNAMED_ARGUMENTS = {
    "disease": "mondo_id (an exact MONDO id)",
    "disease_id": "mondo_id (an exact MONDO id)",
    "disease_name": "mondo_id (an exact MONDO id)",
    "mondo": "mondo_id (an exact MONDO id)",
    "inheritance": "inheritance_id",
    "inheritance_mode": "inheritance_id",
    "moi": "inheritance_id",
    "variant_context": "gene, mondo_id and inheritance_id",
}


def resolve_cspec(
    tool,
    arguments: Dict[str, Any],
    mtdna_scope: Dict[str, Any],
    mtdna_genes: frozenset,
) -> Dict[str, Any]:
    """Resolve one scene against the current Released index or replay a snapshot.

    Applicability is decided in three layers, each stricter than the one
    before. The search lists explicit gene matches and rule sets whose gene
    scope the index does not state. For those candidates the resolver reads the
    rule set's scope from the page bound to the candidate's exact version: a
    registered rule-set title is a known scope, and a gene outside it makes the
    candidate a *known inapplicable* one, recorded under ``scope_exclusions``.
    Anything else about a candidate -- an unregistered title, a page that does
    not display the requested version, a page that cannot be fetched -- leaves
    its scope unknown and the resolution ``unresolved``. Only when every
    candidate is either verified for the scene or known inapplicable does the
    resolver conclude; it never falls back to generic rules over an unknown.
    """
    scene = _request_scene(arguments)
    gene = scene["gene"]
    if not gene:
        return {"status": "error", "error": "Missing required parameter: gene"}
    misnamed = sorted(
        name for name in arguments if name in _RESOLVER_MISNAMED_ARGUMENTS
    )
    if misnamed:
        return {
            "status": "error",
            "error": (
                "ClinGen_resolve_cspec has no argument "
                f"{', '.join(repr(name) for name in misnamed)}: "
                + "; ".join(
                    f"pass {name} as {_RESOLVER_MISNAMED_ARGUMENTS[name]}"
                    for name in misnamed
                )
                + ". Its arguments are gene, mondo_id, inheritance_id, criterion "
                "and snapshot_id. A misnamed argument is reported instead of "
                "dropped: a dropped one resolves a different scene, and a "
                "gene-only receipt cannot bind ACMG_calculate_classification."
            ),
        }
    snapshot_id = arguments.get("snapshot_id")
    if snapshot_id:
        try:
            snapshot = load_cspec_snapshot(str(snapshot_id))
        except (OSError, ValueError) as exc:
            return _failed(str(exc))
        if snapshot["scene"] != scene:
            return _failed("requested scene does not match the historical snapshot")
        try:
            replay = _historical_replay(snapshot)
        except (OSError, ValueError) as exc:
            return _failed(str(exc))
        return _envelope(dict(replay["response"]))

    scope_members = {MITOCHONDRIAL_SCOPE: mtdna_genes}
    search = tool._search_cspec({"gene": gene}, _internal=True)
    if search.get("status") != "success":
        return _failed(search.get("error", "CSpec lookup failed"))
    entries = list(search.get("data") or [])
    candidates = list(search.get("unresolved_scope_specs") or [])
    scope_exclusions: List[Dict[str, Any]] = []

    # Rule sets the search removed on its local pin: bind each one to the page
    # of its own version before relying on it. A contradiction there is a stale
    # pin and stops the resolution here.
    for pinned in search.get("_scope_prefilter") or []:
        exclusion, contradiction = _traverse_pinned_scope(
            tool, pinned, mtdna_scope, gene
        )
        if contradiction:
            return _unresolved(
                f"{contradiction}. The applicability of that rule set to "
                f"{gene} cannot be decided from this response; this is not a "
                "statement that no specification applies.",
                [
                    {
                        "specification_id": pinned["specification_id"],
                        "version": pinned.get("version"),
                        "rule_set_ids": [pinned["rule_set_id"]],
                        "scope_reason": "pinned_scope_contradicted",
                    }
                ],
            )
        scope_exclusions.append(exclusion)

    selected = _select_entries(entries, scene["mondo_id"], scene["inheritance_id"])
    extra = {"scope_exclusions": scope_exclusions} if scope_exclusions else {}
    if len(selected) > 1:
        return _unresolved(
            "scene matches multiple rule sets; supply mondo_id and inheritance_id",
            [entry for entry, _ in selected],
            **extra,
        )
    if not selected and entries:
        # The gene has Released specifications, but none of their index
        # bindings covers the requested disease or mode. That is a scope gap
        # to review, not a verified "no specification" -- the bindings are
        # listed so the reviewer sees exactly what differs.
        return _unresolved(
            f"Released specification(s) for {gene} bind a different disease or "
            "mode than the requested scene "
            f"({scene['mondo_id']}, inheritance {scene['inheritance_id']})",
            entries,
            bound_scenes=_bound_scenes(entries),
            **extra,
        )

    candidate_matches = []
    for candidate in candidates:
        where = (
            f"candidate {candidate['specification_id']} (version "
            f"{candidate.get('version')}, rule sets "
            f"{candidate.get('rule_set_ids')})"
        )
        entry, error = _candidate_entry(tool, candidate)
        if entry is None:
            return _unresolved(
                error or f"{where}: scope cannot be verified", [candidate], **extra
            )
        if len(entry["rule_sets"]) != 1:
            return _unresolved(
                f"{where}: candidate rule_set_id scope cannot be isolated",
                [entry],
                **extra,
            )
        rule_set = entry["rule_sets"][0]
        where = (
            f"candidate {entry['specification_id']} (version {entry['version']}, "
            f"rule set {rule_set['rule_set_id']})"
        )
        if entry.get("missing_materials"):
            return _unresolved(
                f"{where}: candidate specification materials are incomplete",
                [entry],
                missing_materials=entry["missing_materials"],
                **extra,
            )
        # One page fetch serves both the scope reading and the material check.
        page_url = f"{entry.get('url')}?version={entry['version']}"
        try:
            page_text, page_sha = _fetch_page(tool, page_url)
        except Exception as exc:  # noqa: BLE001 - unknown scope stays unresolved
            return _unresolved(
                f"{where}: scope cannot be verified against its version-bound "
                f"page ({type(exc).__name__}: {exc})",
                [entry],
                **extra,
            )
        scope_record, scope_error = verify_rule_set_scope(
            page_text,
            page_url,
            entry["specification_id"],
            entry["version"],
            rule_set["rule_set_id"],
            page_sha,
        )
        if scope_error:
            return _unresolved(f"{where}: {scope_error}", [entry], **extra)
        if scope_record is not None:
            inside = gene_in_scope(scope_record["scope"], gene, scope_members)
            if inside is False:
                scope_exclusions.append(
                    _scope_exclusion(
                        scope_record, gene, "official_rule_set_title", "verified"
                    )
                )
                extra = {"scope_exclusions": scope_exclusions}
                continue
            if inside is None:
                return _unresolved(
                    f"{where}: scope {scope_record['scope']} has no verified gene "
                    "membership",
                    [entry],
                    **extra,
                )
            entry["rule_set_scope"] = {
                key: scope_record[key]
                for key in ("scope", "scope_statement", "page_url")
            }
        verified, error = _official_material(
            tool,
            entry,
            rule_set,
            scene,
            verify_scope=scope_record is None,
            page_text=page_text,
        )
        if verified is None:
            return _unresolved(
                f"{where}: {error or 'official scope cannot be verified'}",
                [entry],
                **extra,
            )
        entry["verified_material"] = verified
        entry["scope_basis"] = (
            f"official_rule_set_scope:{scope_record['scope']}"
            if scope_record is not None
            else "official_page_scene_binding"
        )
        candidate_matches.append((entry, rule_set))

    if selected and candidate_matches:
        return _unresolved(
            "explicit and candidate rule sets both match the scene",
            [selected[0][0]] + [entry for entry, _ in candidate_matches],
            **extra,
        )
    if candidate_matches:
        if len(candidate_matches) != 1:
            return _unresolved(
                "multiple candidates verify the requested scene",
                [entry for entry, _ in candidate_matches],
                **extra,
            )
        selected = candidate_matches
    if not selected:
        # No explicit binding for the gene, and every unbound candidate was a
        # known-inapplicable rule set (any unknown one returned above): the
        # current index is exhausted for this gene.
        return _freeze(
            arguments,
            "no_applicable_spec",
            search,
            None,
            scene,
            "current_index_exhausted",
            scope_exclusions=scope_exclusions or None,
        )

    entry, rule_set = selected[0]
    where = (
        f"selected specification {entry['specification_id']} (version "
        f"{entry.get('version')}, rule set {rule_set['rule_set_id']})"
    )
    if entry.get("missing_materials"):
        return _unresolved(
            f"{where}: materials are incomplete",
            [entry],
            missing_materials=entry["missing_materials"],
            **extra,
        )
    verified = entry.get("verified_material")
    if verified is None:
        verified, error = _official_material(
            tool, entry, rule_set, scene, verify_scope=False
        )
        if verified is None:
            return _unresolved(
                f"{where}: {error or 'official materials cannot be verified'}",
                [entry],
                **extra,
            )
    scope_basis = entry.get("scope_basis") or "released_index_gene_binding"
    return _freeze(
        arguments,
        "resolved",
        search,
        selected[0],
        scene,
        scope_basis,
        verified,
        scope_exclusions=scope_exclusions or None,
    )
