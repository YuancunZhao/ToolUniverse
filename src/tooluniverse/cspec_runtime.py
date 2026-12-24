"""Runtime resolution and public-material snapshots for ClinGen CSpec rules."""

import errno
import hashlib
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from .cspec_combination import (
    build_combination_material,
    official_combination_panel,
    page_visible_text,
)
from .cspec_failures import lookup_failed_fields, run_index_search
from .cspec_material import fetch_attachment, resolve_attachments
from .cspec_points import build_gn019_point_material
from .cspec_scope import (
    MITOCHONDRIAL_SCOPE,
    gene_in_scope,
    rule_set_title,
    scope_class,
    verify_rule_set_scope,
)

RECEIPT_FORMAT = "tooluniverse.cspec.resolution_receipt"
RECEIPT_VERSION = 1
_SNAPSHOT_KEYS = frozenset(
    {"resolution_id", "material_sha256", "scene", "response", "public_material"}
)
_RECEIPT_KEYS = _SNAPSHOT_KEYS | {"receipt_format", "receipt_version"}


class CspecReceiptError(ValueError):
    """Refusal of a malformed, tampered, historical, or superseded receipt."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.degraded = True
        self.detail = dict(detail or {})


class CspecReceiptUnavailable(OSError):
    """Receipt could not be confirmed because cache or index is unavailable."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        retryable: bool = False,
        retry: Optional[Dict[str, Any]] = None,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.degraded = True
        self.retryable = retryable
        self.retry = dict(retry) if retry is not None else None
        self.detail = dict(detail or {})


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


def _cache_location() -> Tuple[Path, str]:
    configured = (os.environ.get("TOOLUNIVERSE_CSPEC_RUNTIME_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser(), "TOOLUNIVERSE_CSPEC_RUNTIME_DIR"
    cache_root = (os.environ.get("TOOLUNIVERSE_CACHE_DIR") or "").strip()
    if cache_root:
        return Path(cache_root).expanduser() / "cspec_runtime", "TOOLUNIVERSE_CACHE_DIR"
    xdg_cache = (os.environ.get("XDG_CACHE_HOME") or "").strip()
    if xdg_cache:
        return (
            Path(xdg_cache).expanduser() / "tooluniverse" / "cspec_runtime",
            "XDG_CACHE_HOME",
        )
    return Path.home() / ".tooluniverse" / "cspec_runtime", "default"


def _cache_dir() -> Path:
    return _cache_location()[0]


def _cache_error(
    directory: Path,
    exc: OSError,
    *,
    operation: str = "write",
) -> Dict[str, Any]:
    source = _cache_location()[1]
    verb = "read" if operation == "read" else "write"
    guidance = [
        (
            "Set TOOLUNIVERSE_CSPEC_RUNTIME_DIR to an absolute writable "
            "directory shared by the resolver and calculator (or configure "
            "TOOLUNIVERSE_CACHE_DIR or XDG_CACHE_HOME)."
        ),
        (f"Ensure the active process can {verb} snapshot files in {directory}."),
        (
            "To transfer a resolution across isolated processes, resolve in a "
            "writable environment with include_receipt=true and pass the "
            "portable receipt."
        ),
    ]
    return {
        "status": "error",
        "error_code": "cspec_cache_unwritable",
        "degraded": True,
        "retryable": False,
        "retriable": False,
        "operation": operation,
        "path": str(directory),
        "path_source": source,
        "guidance": guidance,
        "error": (
            f"Cannot {verb} CSpec snapshots in {directory}: {exc}. "
            "Set TOOLUNIVERSE_CSPEC_RUNTIME_DIR to an absolute writable "
            "directory and use it for both the resolver and calculator."
        ),
    }


# ``os.link`` answers these where a filesystem has no hard links (exFAT, some
# SMB shares). A shared or external snapshot directory is a normal thing to
# configure, so the publish step must not report such a directory as unwritable.
_NO_HARD_LINK_ERRNOS = frozenset(
    {
        errno.EPERM,
        errno.EACCES,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
        errno.EMLINK,
    }
)


def _store_snapshot(path: Path, snapshot: Dict[str, Any]) -> bool:
    """Publish one complete snapshot, or report that it is already there.

    The bytes are written to a private temporary file in the snapshot directory
    and linked into place, so a reader never sees a half-written file and a
    snapshot that already exists is never overwritten: two processes resolving
    the same scene at once end with the same content-addressed file. The file
    gets the mode a plain write gives it (``0o666`` less the umask), so a
    calculator running under another account can read what the resolver wrote.

    Returns False when the snapshot already exists; the caller then reads and
    authenticates that copy. Raises ``OSError`` when nothing could be written.
    """
    if path.is_symlink() or path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.pending"
    # O_EXCL: the temporary file is this call's own. 0o666: the kernel applies
    # the umask, exactly as it does for ``Path.write_text``.
    descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write((_canonical(snapshot) + "\n").encode("utf-8"))
        try:
            os.link(pending, path)
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno not in _NO_HARD_LINK_ERRNOS:
                raise
            if path.is_symlink() or path.exists():
                return False
            # Rename is atomic for the reader; only a racing writer of this
            # same content-addressed file could be replaced, with the same bytes.
            os.replace(pending, path)
    finally:
        try:
            os.unlink(pending)
        except FileNotFoundError:
            pass
    return True


def _validate_snapshot_object(
    snapshot: Any, expected_id: Optional[str] = None
) -> Dict[str, Any]:
    """Authenticate an in-memory snapshot dictionary without touching disk."""
    if expected_id is not None and (
        not isinstance(expected_id, str)
        or not re.fullmatch(r"cspec_[0-9a-f]{64}", expected_id)
    ):
        raise ValueError(f"invalid CSpec snapshot_id: {expected_id!r}")
    if not isinstance(snapshot, dict):
        raise ValueError("CSpec snapshot must be an object")
    material = snapshot.get("public_material")
    response = snapshot.get("response")
    if not isinstance(material, dict) or not isinstance(response, dict):
        raise ValueError("CSpec snapshot is missing public material or response")
    material_sha = hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()
    expected_res_id = f"cspec_{material_sha}"
    if (
        snapshot.get("material_sha256") != material_sha
        or response.get("material_sha256") != material_sha
        or (expected_id is not None and expected_id != expected_res_id)
    ):
        raise ValueError("CSpec snapshot material_sha256 does not match its content")
    snapshot_id = expected_id if expected_id is not None else expected_res_id
    if (
        snapshot.get("resolution_id") != snapshot_id
        or response.get("resolution_id") != snapshot_id
    ):
        raise ValueError("CSpec snapshot resolution_id does not match its material")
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
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"unknown CSpec snapshot_id: {snapshot_id} in {directory}. "
            "Use the resolver's TOOLUNIVERSE_CSPEC_RUNTIME_DIR in both processes, "
            "or rerun ClinGen_resolve_cspec for the same scene from the calculator's "
            "environment and use its new resolution_id."
        ) from exc
    except OSError as exc:
        raise OSError(
            f"Cannot read CSpec snapshot {path}: {exc}. "
            "Check read access to TOOLUNIVERSE_CSPEC_RUNTIME_DIR in both processes."
        ) from exc
    return _validate_snapshot_object(snapshot, expected_id=snapshot_id)


def _envelope(data: Dict[str, Any]) -> Dict[str, Any]:
    return {"status": "success", "data": data}


def _failed(
    reason: str,
    *,
    error_code: str = "request_failed",
    retryable: bool = False,
    retry: Optional[Dict[str, Any]] = None,
    **extra,
) -> Dict[str, Any]:
    return _envelope(
        {
            "resolution_status": "lookup_failed",
            "reason": reason,
            **lookup_failed_fields(error_code, retryable, retry),
            **extra,
        }
    )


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
    # Requests defaults text/html without a charset to ISO-8859-1. CSpec
    # publishes UTF-8 HTML and JSON. Decode strictly before hashing either.
    raw = getattr(response, "content", None)
    text = (
        raw.decode("utf-8")
        if isinstance(raw, bytes)
        else getattr(response, "text", None)
    )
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


def _receipt_from_snapshot(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(
        _canonical(
            {
                "receipt_format": RECEIPT_FORMAT,
                "receipt_version": RECEIPT_VERSION,
                "resolution_id": snapshot["resolution_id"],
                "material_sha256": snapshot["material_sha256"],
                "scene": snapshot["scene"],
                "response": snapshot["response"],
                "public_material": snapshot["public_material"],
            }
        )
    )


def _parse_include_receipt(raw: Any) -> Tuple[Optional[bool], Optional[str]]:
    if raw is None:
        return False, None
    if isinstance(raw, bool):
        return raw, None
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned == "true":
            return True, None
        if cleaned == "false":
            return False, None
    return (
        None,
        f"include_receipt must be a boolean (true or false), got {raw!r}",
    )


def export_cspec_receipt(
    snapshot_id: str, cache_dir: Optional[Path] = None
) -> Dict[str, Any]:
    """Export one locally verified current snapshot as a portable JSON receipt."""
    snapshot = load_cspec_snapshot(snapshot_id, cache_dir)
    if (
        "historical_replay" in snapshot["public_material"]
        or snapshot["response"].get("historical") is True
    ):
        raise CspecReceiptError(
            "historical CSpec replay snapshots cannot be exported as portable "
            "receipts for formal classification",
            code="receipt_historical",
        )
    return _receipt_from_snapshot(snapshot)


def _freeze(
    arguments: Dict[str, Any],
    resolution_status: str,
    search: Dict[str, Any],
    selected: Optional[Tuple[Dict[str, Any], Dict[str, Any]]],
    scene: Dict[str, Any],
    scope_basis: str,
    verified_material: Optional[Dict[str, Any]] = None,
    scope_exclusions: Optional[List[Dict[str, Any]]] = None,
    *,
    include_receipt: bool = False,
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
    path = directory / f"{resolution_id}.json"
    data["snapshot_reused"] = False
    snapshot = {
        "resolution_id": resolution_id,
        "material_sha256": material_sha,
        "scene": scene,
        "response": data,
        "public_material": material,
    }
    try:
        stored = _store_snapshot(path, snapshot)
    except OSError as exc:
        return _cache_error(directory, exc, operation="write")
    if stored:
        trusted_snapshot = snapshot
    else:
        try:
            trusted_snapshot = load_cspec_snapshot(resolution_id, directory)
        except OSError as exc:
            return _cache_error(directory, exc, operation="read")
        except ValueError as exc:
            return _failed(
                f"cached CSpec snapshot is invalid: {exc}",
                error_code="snapshot_invalid",
                retryable=False,
            )
        data["snapshot_reused"] = True
    payload = dict(data)
    if include_receipt:
        payload["resolution_receipt"] = _receipt_from_snapshot(trusted_snapshot)
    return _envelope(payload)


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
    if _store_snapshot(path, replay):
        return replay
    return load_cspec_snapshot(resolution_id, directory)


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
                "and snapshot_id (plus optional include_receipt). A misnamed "
                "argument is reported instead of dropped: a dropped one "
                "resolves a different scene, and a gene-only receipt cannot "
                "bind ACMG_calculate_classification."
            ),
        }
    include_receipt, receipt_arg_error = _parse_include_receipt(
        arguments.get("include_receipt")
    )
    if receipt_arg_error is not None:
        return {"status": "error", "error": receipt_arg_error}
    snapshot_id = arguments.get("snapshot_id")
    if snapshot_id:
        directory = _cache_dir()
        try:
            snapshot = load_cspec_snapshot(str(snapshot_id))
        except FileNotFoundError as exc:
            return _failed(str(exc), error_code="snapshot_unavailable", retryable=False)
        except OSError as exc:
            return _cache_error(directory, exc, operation="read")
        except ValueError as exc:
            return _failed(str(exc), error_code="snapshot_invalid", retryable=False)
        if snapshot["scene"] != scene:
            return _failed(
                "requested scene does not match the historical snapshot",
                error_code="snapshot_scene_mismatch",
                retryable=False,
            )
        try:
            replay = _historical_replay(snapshot)
        except OSError as exc:
            return _cache_error(directory, exc, operation="write")
        except ValueError as exc:
            return _failed(str(exc), error_code="snapshot_invalid", retryable=False)
        payload = dict(replay["response"])
        if include_receipt:
            payload["resolution_receipt"] = None
        return _envelope(payload)

    scope_members = {MITOCHONDRIAL_SCOPE: mtdna_genes}
    search, failure = run_index_search(
        lambda: tool._search_cspec({"gene": gene}, _internal=True)
    )
    if failure is not None:
        return _envelope({"resolution_status": "lookup_failed", **failure})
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
            include_receipt=bool(include_receipt),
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
        include_receipt=bool(include_receipt),
    )


def import_cspec_receipt(receipt: Any, *, tool: Any = None) -> Dict[str, Any]:
    """Validate and confirm a portable CSpec receipt against a trusted source.

    Returns a validated snapshot dict with the exact shape of
    ``load_cspec_snapshot``. The returned object is always loaded from a
    trusted source -- either an existing verified snapshot in the local
    runtime directory under the same content ID, or a fresh authoritative
    resolution against the current ClinGen CSpec index whose content ID
    matches the receipt -- never the untrusted imported payload itself.

    Raises:
        CspecReceiptError (ValueError): if the receipt is malformed, tampered,
            historical, or superseded/forged relative to the current index.
        CspecReceiptUnavailable (OSError): if the local snapshot is unusable,
            the runtime directory cannot be read/written, or the current
            index cannot be reached to confirm the receipt.
    """
    if isinstance(receipt, str):
        try:
            parsed = json.loads(receipt)
        except ValueError as exc:
            raise CspecReceiptError(
                f"CSpec receipt is not valid JSON: {exc}",
                code="receipt_malformed",
            ) from exc
    else:
        parsed = receipt
    if not isinstance(parsed, dict):
        raise CspecReceiptError(
            "CSpec receipt must be a JSON object", code="receipt_malformed"
        )
    if parsed.get("receipt_format") != RECEIPT_FORMAT:
        raise CspecReceiptError(
            f"CSpec receipt has unsupported receipt_format: "
            f"{parsed.get('receipt_format')!r}",
            code="receipt_malformed",
        )
    version = parsed.get("receipt_version")
    if type(version) is not int or version != RECEIPT_VERSION:
        raise CspecReceiptError(
            f"CSpec receipt has unsupported receipt_version: {version!r}",
            code="receipt_malformed",
        )
    actual_keys = set(parsed.keys())
    if actual_keys != _RECEIPT_KEYS:
        missing = sorted(_RECEIPT_KEYS - actual_keys)
        extra = sorted(actual_keys - _RECEIPT_KEYS)
        parts = []
        if missing:
            parts.append(f"missing {', '.join(missing)}")
        if extra:
            parts.append(f"unexpected {', '.join(extra)}")
        raise CspecReceiptError(
            f"CSpec receipt structure is invalid ({'; '.join(parts)})",
            code="receipt_malformed",
        )

    snapshot_view = {key: parsed[key] for key in _SNAPSHOT_KEYS}
    try:
        _validate_snapshot_object(snapshot_view)
    except ValueError as exc:
        raise CspecReceiptError(str(exc), code="receipt_tampered") from exc

    material = snapshot_view["public_material"]
    response = snapshot_view["response"]
    if (
        "historical_replay" in material
        or response.get("historical") is True
        or response.get("current_index_reconfirmed") is not True
    ):
        raise CspecReceiptError(
            "historical CSpec replay receipts cannot be imported for formal "
            "classification; resolve the scene against the current index "
            "instead.",
            code="receipt_historical",
        )

    method = response.get("combination_method")
    if not isinstance(method, str) or not method.strip():
        raise CspecReceiptError(
            "CSpec receipt is missing a verified combination_method",
            code="receipt_tampered",
        )

    scene = snapshot_view["scene"]
    raw_gene = scene.get("gene")
    if not isinstance(raw_gene, str) or not raw_gene.strip():
        raise CspecReceiptError(
            "CSpec receipt scene is missing a gene symbol",
            code="receipt_tampered",
        )
    for optional_key in ("mondo_id", "inheritance_id", "criterion"):
        val = scene.get(optional_key)
        if val is not None and not isinstance(val, str):
            raise CspecReceiptError(
                f"CSpec receipt scene.{optional_key} must be a string or null",
                code="receipt_tampered",
            )
    if scene != _request_scene(scene):
        raise CspecReceiptError(
            "CSpec receipt scene is not in canonical normalized form",
            code="receipt_tampered",
        )
    gene = scene["gene"]

    resolution_id = snapshot_view["resolution_id"]
    directory = _cache_dir()
    path_source = _cache_location()[1]
    local_path = directory / f"{resolution_id}.json"

    try:
        trusted = load_cspec_snapshot(resolution_id, directory)
    except FileNotFoundError:
        trusted = None
    except ValueError as exc:
        raise CspecReceiptUnavailable(
            f"local CSpec snapshot {local_path} failed verification and will "
            f"not be bypassed: {exc}",
            code="snapshot_unusable",
            retryable=False,
            detail={"path": str(local_path)},
        ) from exc
    except OSError as exc:
        raise CspecReceiptUnavailable(
            f"Cannot read CSpec snapshots in {directory}: {exc}. "
            "Set TOOLUNIVERSE_CSPEC_RUNTIME_DIR to an absolute writable "
            "directory and use it for both the resolver and calculator.",
            code="cspec_cache_unwritable",
            retryable=False,
            detail={
                "path": str(directory),
                "path_source": path_source,
                "operation": "read",
            },
        ) from exc

    if trusted is not None:
        # Authenticated by load_cspec_snapshot. A current id can only name a
        # current snapshot: the validator binds the historical labels to the
        # material, so a replay can never sit under a current id.
        return trusted

    from .clingen_tool import (
        _MTDNA_ONLY_SCOPE,
        _MTDNA_REFERENCE_GENOME_GENES,
        ClinGenTool,
    )

    resolver_tool = tool or ClinGenTool(
        {"name": "ClinGen_resolve_cspec", "fields": {"operation": "resolve_cspec"}}
    )
    resolve_args: Dict[str, Any] = {"gene": gene}
    if scene.get("mondo_id") is not None:
        resolve_args["mondo_id"] = scene["mondo_id"]
    if scene.get("inheritance_id") is not None:
        resolve_args["inheritance_id"] = scene["inheritance_id"]
    if scene.get("criterion") is not None:
        resolve_args["criterion"] = scene["criterion"]

    resolved = resolve_cspec(
        resolver_tool,
        resolve_args,
        _MTDNA_ONLY_SCOPE,
        _MTDNA_REFERENCE_GENOME_GENES,
    )
    if resolved.get("status") != "success":
        error_code = resolved.get("error_code") or "request_failed"
        detail: Dict[str, Any] = {}
        for key in ("path", "path_source", "operation", "guidance"):
            if key in resolved:
                detail[key] = resolved[key]
        raise CspecReceiptUnavailable(
            resolved.get("error") or "CSpec resolution failed",
            code=error_code,
            retryable=bool(resolved.get("retryable", False)),
            detail=detail,
        )

    fresh = resolved["data"]
    fresh_status = fresh.get("resolution_status")
    if fresh_status == "lookup_failed":
        raise CspecReceiptUnavailable(
            fresh.get("reason") or "CSpec index lookup failed",
            code=fresh.get("error_code") or "request_failed",
            retryable=bool(fresh.get("retryable", False)),
            retry=fresh.get("retry"),
            detail={"guidance": fresh.get("guidance")},
        )

    fresh_id = fresh.get("resolution_id")
    # The id is the hash of the whole public material (identity, scene, rule
    # content, index provenance), so an equal id is an equal resolution.
    if fresh_status != response["resolution_status"] or fresh_id != resolution_id:
        detail = {
            "receipt_resolution_id": resolution_id,
            "receipt_resolution_status": response["resolution_status"],
            "current_resolution_status": fresh_status,
            "current_resolution_id": fresh_id,
            "current_spec_id": fresh.get("spec_id"),
            "current_version": fresh.get("version"),
            "reason": fresh.get("reason"),
        }
        if fresh_id:
            version_note = (
                f" (version {fresh.get('version')})" if fresh.get("version") else ""
            )
            message = (
                f"imported CSpec receipt {resolution_id} does not match the "
                f"current authoritative index resolution {fresh_id}"
                f"{version_note}; the receipt is superseded or forged and is "
                "refused."
            )
        else:
            message = (
                f"imported CSpec receipt {resolution_id} cannot be confirmed "
                f"against the current authoritative index (status "
                f"{fresh_status!r}: {fresh.get('reason')}); the receipt is "
                "superseded or forged and is refused."
            )
        raise CspecReceiptError(message, code="receipt_superseded", detail=detail)

    try:
        return load_cspec_snapshot(resolution_id, directory)
    except ValueError as exc:
        raise CspecReceiptUnavailable(
            f"newly stored CSpec snapshot {local_path} failed verification: {exc}",
            code="snapshot_unusable",
            retryable=False,
            detail={"path": str(local_path)},
        ) from exc
    except OSError as exc:
        raise CspecReceiptUnavailable(
            f"Cannot read newly stored CSpec snapshot {local_path}: {exc}",
            code="cspec_cache_unwritable",
            retryable=False,
            detail={
                "path": str(directory),
                "path_source": path_source,
                "operation": "read",
            },
        ) from exc
