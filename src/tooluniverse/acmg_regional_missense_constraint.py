"""Offline evidence assessment for published gnomAD missense constraint regions."""

from dataclasses import dataclass
from math import isfinite
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit


_V3 = "2026_v3"
_LEGACY = "2024_pm1"
_TRANSCRIPT = re.compile(r"(ENST[0-9]+)\.[1-9][0-9]*")
_CHROMOSOME = re.compile(r"chr(?:[1-9]|1[0-9]|2[0-2]|X|Y)")
_ACGS_REFS = (
    "ACGS 2026 guidelines (PM1, PP2 and BP1): https://doi.org/10.1136/jmg-2026-111835",
    "ACGS 2026 preprint archive, main and supplementary guidance: "
    "https://doi.org/10.5281/zenodo.21395592",
)
_ACMG_REF = (
    "Richards et al. 2015 (ACMG/AMP criteria): https://doi.org/10.1038/gim.2015.30"
)
_POINTS_REF = (
    "Tavtigian et al. 2020 (evidence points): https://doi.org/10.1002/humu.24088"
)
_PM1_REF = "Pejaver et al. 2022 (combined PP3 and PM1 limit): https://doi.org/10.1016/j.ajhg.2022.10.013"
# ACGS defines each code by its own disease mechanism: PP2 for a gene in which
# missense is a common mechanism, BP1 for one in which primarily truncating
# variants cause disease. The legacy PM1 and BP4 routes have no such requirement.
_REQUIRED_MECHANISM = {"PP2": "common", "BP1": "truncating"}
_MECHANISM_RATIONALE = {
    "PP2": "Confirm that missense is a common disease mechanism for PP2.",
    "BP1": (
        "ACGS BP1 applies to a missense variant in a gene for which primarily "
        "truncating variants are known to cause disease; confirm that context for BP1."
    ),
}


@dataclass(frozen=True)
class Calibration:
    version: str
    assembly: str
    pathogenic: str
    benign: str
    pathogenic_cutoffs: tuple[float, float]
    benign_cutoffs: tuple[float, float]
    reference: str
    warnings: tuple[str, ...]

    def match(self, oe: float) -> tuple[str | None, str | None]:
        for strength, cutoff in zip(
            ("Moderate", "Supporting"), self.pathogenic_cutoffs
        ):
            if oe <= cutoff:
                return self.pathogenic, strength
        for strength, cutoff in zip(("Moderate", "Supporting"), self.benign_cutoffs):
            if oe > cutoff or (self.benign == "BP4" and oe == cutoff):
                return self.benign, strength
        return None, None


_CALIBRATIONS = {
    _V3: Calibration(
        "4.1.1",
        "GRCh38",
        "PP2",
        "BP1",
        (0.36, 0.59),
        (1.23, 0.97),
        "Wang/Chao 2026 v3 preprint (main text, Supplementary Table 13 and Supplementary Figure 12): "
        "https://www.biorxiv.org/content/10.1101/2024.04.11.588920v3",
        ("preprint_research_calibration",),
    ),
    _LEGACY: Calibration(
        "2.1.1",
        "GRCh37",
        "PM1",
        "BP4",
        (0.21, 0.37),
        (1.56, 0.97),
        "Chao/Wang 2024 legacy research calibration: https://pmc.ncbi.nlm.nih.gov/articles/PMC11030311.1/",
        ("superseded_by_v3", "preprint_research_calibration"),
    ),
}


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _positive_int(value: Any) -> bool:
    return type(value) is int and value > 0


def _read_from(field: str, source: Any) -> str:
    """Name where a mismatching value was read, with the citation given for it."""
    url = source.get("url") if isinstance(source, dict) else None
    return f"{field}, {url}" if _text(url) else field


def _url(value: Any):
    if not _text(value):
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme == "https"
            and parsed.hostname
            and not (parsed.username or parsed.password)
        ):
            return parsed
    except ValueError:
        pass
    return None


def _official_mcr_url(value: Any, calibration: Calibration) -> bool:
    parsed = _url(value)
    if parsed is None:
        return False
    path = unquote(parsed.path).lower()
    if parsed.hostname == "gnomad.broadinstitute.org":
        dataset = "gnomad_r4" if calibration.version == "4.1.1" else "gnomad_r2_1"
        url_datasets = parse_qs(parsed.query, keep_blank_values=True).get("dataset")
        return path.startswith(("/gene/", "/region/")) and (
            url_datasets is None or url_datasets == [dataset]
        )
    if calibration.version == "4.1.1":
        release_root = "/gcp-public-data--gnomad/papers/2026-rmc/"
        return parsed.hostname == "storage.googleapis.com" and path in {
            release_root + "gnomad_v4.1.1_all_mcrs.tsv",
            release_root + "gnomad_v4.1.1_non_outlier_mcrs.tsv",
        }
    release_root = {
        "storage.googleapis.com": "/gcp-public-data--gnomad/release/2.1.1/",
        "datasetgnomad.blob.core.windows.net": "/dataset/release/2.1.1/",
    }.get(parsed.hostname)
    return (
        release_root is not None
        and path.startswith(release_root)
        and ("regional_missense_constraint" in path or "_rmc." in path)
        and "without_rmc" not in path
        and "mpc" not in path
    )


def assess_regional_missense_constraint(arguments: dict[str, Any]) -> dict[str, Any]:
    """Assess one released MCR observation and optionally emit a calculator record."""
    result = {
        "criterion": None,
        "status": "error",
        "error": None,
        "strength": None,
        "candidate_strength": None,
        "points": 0,
        "reason": None,
        "rationale": "",
        "rule_refs": [_ACMG_REF, *_ACGS_REFS],
        "warnings": [],
        "fact_id": None,
        "calibration": None,
        "cspec_override": False,
        "evidence_record": None,
    }

    def finish(status: str, reason: str, rationale: str) -> dict[str, Any]:
        result.update(status=status, reason=reason, rationale=rationale)
        if status == "error":
            result["error"] = rationale
        else:
            result.pop("error", None)
        return result

    calibration_id = arguments.get("calibration", _V3)
    calibration = (
        _CALIBRATIONS.get(calibration_id) if isinstance(calibration_id, str) else None
    )
    if calibration is None:
        return finish(
            "error",
            "invalid_calibration",
            "Select 2026_v3 or the explicit 2024_pm1 legacy calibration.",
        )
    result.update(calibration=calibration_id, warnings=list(calibration.warnings))
    result["rule_refs"].append(calibration.reference)

    cspec = arguments.get("cspec")
    if (
        not isinstance(cspec, dict)
        or type(cspec.get("pm1_defined")) is not bool
        or type(cspec.get("calibration_allowed")) is not bool
    ):
        return finish(
            "error",
            "invalid_cspec_context",
            "Supply the CSpec status and both policy flags.",
        )
    cspec_status = cspec.get("status")
    if cspec_status in ("unresolved", "failed"):
        return finish(
            "needs_review",
            "unresolved_cspec",
            "Resolve the applicable CSpec before selecting a calibration.",
        )
    if cspec_status == "released_spec_found":
        source = cspec.get("source")
        if _url(source) is None:
            return finish(
                "needs_review",
                "missing_cspec_source",
                "Cite the applicable Released CSpec before scoring.",
            )
        result["rule_refs"].append(source)
        if cspec["pm1_defined"]:
            result["cspec_override"] = True
            return finish(
                "needs_review",
                "cspec_override",
                "Use the applicable Released CSpec PM1 provision.",
            )
    elif cspec_status != "no_released_spec" or cspec["pm1_defined"]:
        return finish(
            "error",
            "invalid_cspec_context",
            "Supply a consistent Released CSpec status and PM1 policy.",
        )

    transcript = arguments.get("transcript")
    match = _TRANSCRIPT.fullmatch(transcript) if isinstance(transcript, str) else None
    if not _text(arguments.get("gene")) or match is None:
        return finish(
            "error",
            "invalid_variant_identity",
            "Supply an HGNC gene symbol and a versioned MANE Ensembl transcript.",
        )
    if arguments.get("consequence") != "missense_variant":
        return finish(
            "needs_review",
            "non_missense_consequence",
            "Confirm a missense variant on the selected transcript.",
        )
    mechanism = arguments.get("missense_mechanism")
    if mechanism not in ("common", "truncating", "absent", "unknown"):
        return finish(
            "error",
            "invalid_missense_mechanism",
            "Choose common, truncating, absent, or unknown for the disease mechanism.",
        )

    oe = arguments.get("oe")
    if (
        type(oe) not in (int, float)
        or oe < 0
        or (type(oe) is float and not isfinite(oe))
    ):
        return finish(
            "error",
            "invalid_oe",
            "Provide the original finite, nonnegative regional missense OE number.",
        )
    source = arguments.get("oe_source")
    if (
        not isinstance(source, dict)
        or source.get("dataset") != "gnomad_mcr"
        or source.get("metric") != "regional_missense_oe"
    ):
        return finish(
            "error",
            "invalid_oe_source",
            "Use a published gnomAD MCR regional missense OE record.",
        )
    if (
        source.get("version") != calibration.version
        or source.get("assembly") != calibration.assembly
    ):
        return finish(
            "needs_review",
            "source_release_mismatch",
            "Source release mismatch: the "
            f"{calibration_id} calibration was derived from gnomAD "
            f"{calibration.version} on {calibration.assembly} (expected), but "
            "the MCR source reports "
            f"{source.get('version')} on {source.get('assembly')} (received "
            "from "
            f"{_read_from('oe_source.version and oe_source.assembly', source)}). "
            "Use the gnomAD release and assembly matched to the selected "
            "calibration.",
        )
    if not _official_mcr_url(source.get("url"), calibration) or not _text(
        source.get("region_id")
    ):
        return finish(
            "error",
            "invalid_oe_source",
            "Cite the official gnomAD region record and include its ID.",
        )
    published = source.get("transcript")
    if published not in (transcript, match[1]):
        # The published tables carry the stable ID alone, which matches the
        # variant's stable ID. Another version of it does not.
        other = _TRANSCRIPT.fullmatch(published) if isinstance(published, str) else None
        version_note = (
            " That is another version of the same stable ID."
            if other and other[1] == match[1]
            else ""
        )
        return finish(
            "needs_review",
            "transcript_mismatch",
            "Transcript mismatch: the variant is on "
            f"{transcript} (expected), but the MCR source names {published} "
            f"(received from {_read_from('oe_source.transcript', source)})."
            f"{version_note} Confirm that the variant and region use the same "
            "published transcript.",
        )
    region_count = source.get("region_count")
    if not _positive_int(region_count):
        return finish(
            "error", "invalid_region_count", "Supply a positive published region count."
        )

    variant = arguments.get("variant_position")
    declared_assembly = (
        variant.get("reference_genome") if isinstance(variant, dict) else None
    )
    chrom, start, end = (source.get(key) for key in ("chrom", "start", "end"))
    if (
        not isinstance(chrom, str)
        or not _CHROMOSOME.fullmatch(chrom)
        or not (_positive_int(start) and _positive_int(end) and start <= end)
    ):
        return finish(
            "error",
            "invalid_region_coordinates",
            "Supply a valid chromosome and inclusive one-based region boundaries.",
        )
    if (
        not isinstance(variant, dict)
        or not isinstance(variant.get("chrom"), str)
        or not (
            _CHROMOSOME.fullmatch(variant["chrom"])
            and _positive_int(variant.get("position"))
        )
    ):
        return finish(
            "error",
            "invalid_variant_position",
            "Supply a valid chromosome and one-based variant position.",
        )
    if declared_assembly is not None and declared_assembly not in (
        "GRCh37",
        "GRCh38",
    ):
        return finish(
            "error",
            "invalid_variant_position",
            "Supply a valid chromosome and one-based variant position; "
            "variant_position.reference_genome must be GRCh37 or GRCh38, "
            f"received {declared_assembly!r}.",
        )
    # A position in another assembly is not comparable to the region. The
    # check comes before containment, which could only misreport the case as
    # a position outside the region. Callers that omit the assembly are
    # unaffected.
    if declared_assembly is not None and declared_assembly != source["assembly"]:
        return finish(
            "needs_review",
            "variant_assembly_mismatch",
            "Variant assembly mismatch: the MCR source is built on "
            f"{source['assembly']} (expected from "
            f"{_read_from('oe_source.assembly', source)}), but "
            "variant_position.reference_genome is "
            f"{declared_assembly} (received from "
            "variant_position.reference_genome). The variant position and the "
            "region must be in the same assembly; nothing is lifted over.",
        )
    if variant["chrom"] != chrom or not start <= variant["position"] <= end:
        return finish(
            "needs_review",
            "variant_outside_region",
            "The variant position falls outside the supplied MCR.",
        )

    # Release coordinates and the stable transcript identify the observation across
    # variant positions, source links, and equivalent display labels for the region.
    fact_id = f"gnomad_mcr:{calibration.version}:{match[1]}:{calibration.assembly}:{chrom}:{start}-{end}"
    result["fact_id"] = fact_id
    # Every release of one transcript's regional OE is the same observation. The
    # shared id lets the calculator flag it under a second code even when the
    # release-specific fact ids differ.
    observation_id = f"gnomad_mcr_observation:{match[1]}"
    criterion, strength = calibration.match(oe)
    result.update(criterion=criterion, candidate_strength=strength)
    if not cspec["calibration_allowed"]:
        return finish(
            "needs_review",
            "calibration_not_allowed",
            "The applicable rules do not permit this research calibration.",
        )
    if criterion is None:
        return finish(
            "not_met",
            "no_calibrated_threshold_met",
            "The published OE falls outside the evidence thresholds for this calibration.",
        )
    # The 2024 BP4 calibration alone was derived from multi-MCR transcripts.
    if criterion == "BP4" and region_count == 1:
        return finish(
            "needs_review",
            "single_region_transcript",
            "Only the 2024 BP4 calibration was established for transcripts with multiple MCRs.",
        )
    required_mechanism = _REQUIRED_MECHANISM.get(criterion)
    if required_mechanism is not None and required_mechanism != mechanism:
        return finish(
            "needs_review",
            f"{criterion.lower()}_mechanism_unconfirmed",
            _MECHANISM_RATIONALE[criterion],
        )

    source_refs = [source["url"]]
    evidence_ids = [fact_id, observation_id]
    if criterion == calibration.pathogenic:
        depletion = arguments.get("depletion_evidence")
        if (
            not isinstance(depletion, dict)
            or depletion.get("supported") is not True
            or not _text(depletion.get("source"))
        ):
            return finish(
                "needs_review",
                "local_depletion_unconfirmed",
                "Provide sourced evidence of significant local depletion.",
            )
        source_refs.append(depletion["source"])

    rationale = f"Published regional missense OE {oe} meets {criterion} {strength} under {calibration_id}."
    if criterion == "BP1":
        rationale += (
            " The gene is one in which primarily truncating variants are known"
            " to cause disease (ACGS BP1)."
        )
    if criterion == "PM1":
        hotspot = arguments.get("hotspot_or_critical_domain_evidence")
        if not isinstance(hotspot, dict) or not (
            _text(hotspot.get("source"))
            and _text(hotspot.get("fact_id"))
            and hotspot["fact_id"].strip() != fact_id
            and hotspot.get("max_strength") in ("Supporting", "Moderate")
        ):
            return finish(
                "needs_review",
                "pm1_independent_evidence_unconfirmed",
                "Supply a distinct hotspot or critical-domain fact and its supported PM1 strength.",
            )
        result["rule_refs"].append(_PM1_REF)
        source_refs.append(hotspot["source"])
        evidence_ids.append(hotspot["fact_id"].strip())
        if strength == "Moderate" and hotspot["max_strength"] == "Supporting":
            strength = "Supporting"
            rationale += " The independent hotspot or critical-domain evidence limits PM1 to Supporting."

    result["rule_refs"].append(_POINTS_REF)
    points = {"Supporting": 1, "Moderate": 2}[strength]
    evidence_record = {
        "criterion": criterion,
        "status": "met",
        "strength": strength,
        "rationale": rationale,
        "source_refs": list(dict.fromkeys(source_refs)),
        "rule_refs": list(result["rule_refs"]),
        "evidence_ids": evidence_ids,
        "source_facts": [
            {
                "source_id": "gnomAD",
                "subject_id": match[1],
                "observation_type": "regional_missense_constraint",
                "observation_id": observation_id,
            }
        ],
    }
    if len(evidence_ids) > 2:
        evidence_record["source_facts"].append(
            {
                "source_id": hotspot["source"],
                "subject_id": match[1],
                "observation_type": "hotspot",
                "observation_id": evidence_ids[-1],
            }
        )
    result.update(
        strength=strength,
        points=points if criterion == calibration.pathogenic else -points,
        evidence_record=evidence_record,
    )
    return finish("met", "calibrated_threshold_met", rationale)
