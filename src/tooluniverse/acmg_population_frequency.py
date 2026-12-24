"""Independent population-frequency assessment with replayable receipts.

PM2, BA1 and BS1 are evaluated here on their own, away from the scoring
calculator. The assessor reads a validated CSpec resolution snapshot (or an
explicitly selected laboratory policy when no specification applies), binds
stored gnomAD observations to one variant, and applies the released rule
wording with exact rational arithmetic. Every assessment that reaches a
decision issues a receipt binding all of its inputs; the receipt is verified
by evaluating again from the same trusted local material, so its digest is a
convenience and never the proof.

Precedence is fixed: a resolved Released CSpec is the only rule source for its
scene, an unresolved, failed or historical resolution pauses, and no
laboratory policy is used as a fallback. A laboratory policy is consulted only
when the resolver found no applicable specification and the caller named it.
"""

import hashlib
import json
import os
import re
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from .acmg_semantic_validation import (
    allele_specific,
    generic_frequency_reasons,
    missing_source_facts_criteria,
    not_found_observation_problem,
    site_receipt_origin_problem,
    verifies_absence,
)
from .cspec_calculator_runtime import _frequency_rule, verify_attachment_material
from .cspec_rules import _criterion_dom, _criterion_text_without_labels
from .cspec_runtime import (
    _inheritance,
    _mondo,
    _validate_snapshot_object,
    import_cspec_receipt,
    load_cspec_snapshot,
)
from .frequency_evidence import (
    ALLELE_NUMBER_KIND,
    evaluate_frequency_rule,
    generic_observation_problem,
    load_frequency_observation,
    parse_frequency_rule,
)

FORMAT = "tooluniverse.acmg.population_frequency"
RECEIPT_VERSION = 1
CRITERIA = frozenset({"PM2", "BA1", "BS1"})
MODES = frozenset({"formal", "simulation"})
ASSESSMENT_STATUSES = ("assessed", "needs_review", "manual")
STRENGTHS = {
    "PM2": frozenset({"Supporting", "Moderate", "Strong", "VeryStrong"}),
    "BS1": frozenset({"Supporting", "Moderate", "Strong", "VeryStrong"}),
    "BA1": frozenset({"StandAlone"}),
}
OPERATORS = {
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "==": lambda a, b: a == b,
}
MEASURES = frozenset({"af", "ac", "faf95", "faf99"})
CLAUSE_KEYS = frozenset(
    {"dataset", "dataset_release", "callset", "measure", "comparator", "threshold"}
)

GNOMAD = "https://gnomad.broadinstitute.org/api"
PAGE_HOSTS = frozenset({"cspec.genome.network", "cspec.clinicalgenome.org"})

POLICY_DIR_ENV = "TOOLUNIVERSE_FREQUENCY_POLICY_DIR"
POLICY_SCHEMA = "tooluniverse.acmg.frequency_policy/v1"
DRAFT_POLICY_VERSION = "1.0"
AUTOSOMAL_DOMINANT = "HP:0000006"
# Unapproved laboratory SOP examples: policy id -> one gnomAD v4.1 joint clause.
DRAFT_CLAUSES = {
    "lab.ad.strict": ("ac", "==", "0"),
    "lab.ad.reduced_penetrance": ("af", "<", "0.00001"),
}
DRAFT_POLICIES = tuple(sorted(DRAFT_CLAUSES))
DRAFT_SOURCE = "Unapproved laboratory SOP example"

# ClinGen CDH1 (GN007) version 3.1, PM2 at Supporting: gnomAD allele frequency,
# mean CDH1 coverage of the database at least 30x, at most one out of 100,000
# alleles overall and one out of 50,000 in any subpopulation with two or more
# individuals. The wording is pinned so a reworded or re-rendered page pauses.
CDH1_SOURCE = "https://cspec.genome.network/cspec/ui/svi/doc/GN007?version=3.1"
CDH1_IDENTITY = ("GN007", "3.1")
CDH1_GENE = "CDH1"
CDH1_COVERAGE_MINIMUM = Fraction(30)
CDH1_OVERALL_LIMIT = Fraction(1, 100_000)
CDH1_SUBPOPULATION_LIMIT = Fraction(1, 50_000)
CDH1_WORDING = (
    "use gnomad to determine allele frequency. "
    "the mean coverage of cdh1 in the population database used should be at least 30x. "
    "\u2264 one out of 100,000 alleles in gnomad cohort; "
    "if present in \u22652 individuals within a subpopulation, "
    "must be present in \u2264 one out of 50,000 alleles"
)
SIMULATION_DISCLOSURE = (
    "Simulation only: the selected policy is compared as a demonstration. "
    "Bundled draft policies are unapproved examples, and no receipt issued in "
    "simulation mode is accepted by the calculator."
)

REASON_UNAVAILABLE = "frequency_assessment_unavailable"
REASON_PROVIDER = "frequency_observation_provider_unsupported"
REASON_VARIANT_MISMATCH = "frequency_observation_variant_mismatch"
REASON_ASSEMBLY_MISMATCH = "frequency_observation_assembly_mismatch"
REASON_SCENE = "cspec_scene_binding_mismatch"
REASON_RESOLUTION = "cspec_applicability_unresolved"
REASON_INCOMPLETE = "frequency_evidence_incomplete"
REASON_CONFLICT = "frequency_criteria_conflict"
REASON_CDH1_MATERIAL = "cdh1_rule_material_unverified"
REASON_POLICY_UNAVAILABLE = "frequency_policy_unavailable"
REASON_POLICY_INVALID = "frequency_policy_invalid"
REASON_POLICY_SCOPE = "frequency_policy_scope_mismatch"
REASON_RECEIPT_INVALID = "frequency_receipt_invalid"
REASON_EVIDENCE_MISMATCH = "frequency_receipt_evidence_mismatch"
REASON_MISSING_SOURCE_FACTS = "missing_source_facts"
# The calculator's own codes, forwarded by the legacy gates the validator runs.
_LEGACY_REASONS = (
    "frequency_variant_binding_missing",
    "frequency_observation_missing",
    "frequency_observation_mismatch",
    "frequency_observation_invalid_source",
    "frequency_observation_uncertain_detectability",
    "frequency_observation_unverified_absence",
    "rule_material_unverified",
    "attachments_unverified",
)
REVIEW_REASONS = frozenset(
    value
    for name, value in globals().items()
    if name.startswith("REASON_") and isinstance(value, str)
) | frozenset(_LEGACY_REASONS)

CONTEXT_FIELDS = (
    "variant",
    "gene",
    "disease",
    "inheritance_mode",
    "genomic_id",
    "reference_genome",
)
_MONDO_ID = re.compile(r"MONDO:[0-9]{7}")
_HP_ID = re.compile(r"HP:[0-9]{7}")
_GENE = re.compile(r"[A-Z0-9][A-Z0-9-]*")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


class _Unavailable(Exception):
    """A request that cannot be assessed, with the review reason to report."""

    def __init__(self, reason, detail):
        super().__init__(str(detail))
        self.reason = reason
        self.detail = detail


def _json(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _digest(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _reason(reason, detail, affected=()):
    return {
        "reason": reason,
        "detail": detail,
        "affected_criteria": sorted(set(affected)),
    }


def _result(status, mode, **data):
    payload = {"assessment_status": status, "mode": mode}
    if mode == "simulation":
        payload.update(simulation=True, disclosure=SIMULATION_DISCLOSURE)
    payload.update(data)
    return {"status": "success", "data": payload}


def _items(value, name, allowed=None):
    if (
        not isinstance(value, list)
        or not value
        or any(
            not isinstance(x, str)
            or not x.strip()
            or (allowed is not None and x not in allowed)
            for x in value
        )
    ):
        raise _Unavailable(
            REASON_UNAVAILABLE, f"{name} must be a nonempty list of valid names"
        )
    if len(value) != len(set(value)):
        raise _Unavailable(REASON_UNAVAILABLE, f"{name} must not repeat values")
    return sorted(value)


def _context(value):
    """The calculator's variant context, reduced to exact canonical identifiers."""
    if not isinstance(value, dict) or any(
        not isinstance(value.get(k), str) or not value[k].strip()
        for k in CONTEXT_FIELDS
    ):
        raise _Unavailable(
            REASON_UNAVAILABLE, "variant_context requires " + ", ".join(CONTEXT_FIELDS)
        )
    gene = value["gene"].strip().upper()
    disease = _mondo(value["disease"])
    inheritance = _inheritance(value["inheritance_mode"])
    if (
        _GENE.fullmatch(gene) is None
        or disease is None
        or _MONDO_ID.fullmatch(disease) is None
        or inheritance is None
        or _HP_ID.fullmatch(inheritance) is None
        or value["reference_genome"] not in {"GRCh37", "GRCh38"}
    ):
        raise _Unavailable(
            REASON_UNAVAILABLE,
            "copy the resolver's exact MONDO and HP identifiers and supply GRCh37 or GRCh38",
        )
    return {
        "variant": value["variant"].strip(),
        "gene": gene,
        "disease": disease,
        "inheritance_mode": inheritance,
        "genomic_id": value["genomic_id"].strip(),
        "reference_genome": value["reference_genome"],
    }


def _policy_ref(ref):
    """An explicitly named policy, with the bundled drafts' version canonical."""
    if ref is None:
        return None
    if (
        not isinstance(ref, dict)
        or set(ref) != {"policy_id", "version"}
        or any(
            not isinstance(ref[k], str) or _NAME.fullmatch(ref[k]) is None
            for k in ("policy_id", "version")
        )
    ):
        raise _Unavailable(
            REASON_UNAVAILABLE, "policy_ref requires a valid policy_id and version"
        )
    canonical = dict(policy_id=ref["policy_id"], version=ref["version"])
    if canonical["policy_id"] in DRAFT_CLAUSES and canonical["version"] == "1":
        canonical["version"] = DRAFT_POLICY_VERSION
    return canonical


def _num(text):
    """An exact rational read from a decimal literal; never a float artefact."""
    if isinstance(text, bool):
        raise ValueError("boolean is not a frequency")
    try:
        number = Decimal(str(text))
    except (TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError("invalid numeric frequency") from exc
    if not number.is_finite() or abs(number.as_tuple().exponent) > 100:
        raise ValueError("invalid numeric frequency")
    return Fraction(number)


def _counts(value):
    ac, an = value.get("ac"), value.get("an")
    return type(ac) is int and type(an) is int and 0 <= ac <= an and an > 0


# --- Laboratory policies -----------------------------------------------------


def _clause(clause):
    if not isinstance(clause, dict) or set(clause) != CLAUSE_KEYS:
        raise ValueError("invalid frequency policy clause")
    if (
        clause["measure"] not in MEASURES
        or clause["comparator"] not in OPERATORS
        or any(
            not isinstance(clause[k], str) or not clause[k].strip()
            for k in ("dataset", "dataset_release", "callset")
        )
    ):
        raise ValueError("unsupported frequency measure, comparator or dataset")
    threshold = _num(clause["threshold"])
    if (
        threshold < 0
        or (clause["measure"] == "ac" and threshold.denominator != 1)
        or (clause["measure"] != "ac" and threshold > 1)
    ):
        raise ValueError("frequency threshold out of bounds")
    return clause


def _policy_rule(rule, criterion):
    keys = {"strength", "quantifier", "clauses"}
    if (
        not isinstance(rule, dict)
        or not keys <= set(rule)
        or set(rule) - keys - {"basis"}
        or rule["strength"] not in STRENGTHS[criterion]
        or rule["quantifier"] not in {"all", "any"}
        or not isinstance(rule["clauses"], list)
        or not rule["clauses"]
        or (
            "basis" in rule
            and (not isinstance(rule["basis"], str) or not rule["basis"].strip())
        )
    ):
        raise ValueError(
            "policy rule needs a supported strength, an all/any quantifier and clauses"
        )
    for clause in rule["clauses"]:
        _clause(clause)
    return rule


def _text_block(block, keys):
    return (
        isinstance(block, dict)
        and all(isinstance(block.get(k), str) and block[k].strip() for k in keys)
        and not set(block) - set(keys)
    )


def _draft_policy(ref, mode, variant):
    """A bundled, unapproved example: simulation only, autosomal dominant only."""
    if mode != "simulation" or ref["version"] != DRAFT_POLICY_VERSION:
        raise _Unavailable(
            REASON_POLICY_SCOPE,
            f"bundled draft policy {ref['policy_id']} is for explicit "
            f"{DRAFT_POLICY_VERSION} simulation only",
        )
    if variant["inheritance_mode"] != AUTOSOMAL_DOMINANT:
        raise _Unavailable(
            REASON_POLICY_SCOPE,
            "the bundled draft policies are written for autosomal dominant scenes only",
        )
    measure, comparator, threshold = DRAFT_CLAUSES[ref["policy_id"]]
    return {
        "schema": POLICY_SCHEMA,
        "policy_id": ref["policy_id"],
        "version": DRAFT_POLICY_VERSION,
        "status": "draft",
        "authority": "draft_simulation",
        "source": DRAFT_SOURCE,
        "scope": {"inheritance_mode": AUTOSOMAL_DOMINANT},
        "rules": {
            "PM2": {
                "strength": "Supporting",
                "quantifier": "all",
                "clauses": [
                    {
                        "dataset": "gnomad_r4",
                        "dataset_release": "4.1",
                        "callset": "joint",
                        "measure": measure,
                        "comparator": comparator,
                        "threshold": threshold,
                    }
                ],
            }
        },
    }


def _registry_policy(ref, variant):
    """An approved laboratory policy from the deployment owner's directory.

    Nothing is active unless an administrator configures the directory and
    the caller names the policy and version; there is no default policy.
    """
    directory = os.environ.get(POLICY_DIR_ENV)
    if not directory:
        raise _Unavailable(
            REASON_POLICY_UNAVAILABLE,
            f"no local frequency policy registry is configured ({POLICY_DIR_ENV})",
        )
    path = Path(directory).expanduser() / ref["policy_id"] / f"{ref['version']}.json"
    if path.is_symlink() or path.parent.is_symlink():
        raise _Unavailable(
            REASON_POLICY_UNAVAILABLE,
            "policy files and policy ID directories cannot be symlinks",
        )
    try:
        policy = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _Unavailable(
            REASON_POLICY_UNAVAILABLE,
            f"cannot read policy {ref['policy_id']} version {ref['version']}: {exc}",
        ) from exc
    if (
        not isinstance(policy, dict)
        or policy.get("schema") != POLICY_SCHEMA
        or policy.get("authority") != "lab_policy"
        or policy.get("status") != "approved"
        or policy.get("policy_id") != ref["policy_id"]
        or policy.get("version") != ref["version"]
        or not isinstance(policy.get("source"), str)
        or not policy["source"].strip()
        or not _text_block(
            policy.get("clinical_review"), {"reviewed_by", "reviewed_at", "outcome"}
        )
        or policy["clinical_review"]["outcome"] != "approved"
        or not _text_block(
            policy.get("approval"), {"approved_by", "reference", "approved_at"}
        )
        or not isinstance(policy.get("scenes"), list)
        or not policy["scenes"]
        or not isinstance(policy.get("rules"), dict)
        or not policy["rules"]
        or any(
            not isinstance(scene, dict)
            or set(scene) != {"gene", "disease", "inheritance_mode"}
            for scene in policy["scenes"]
        )
    ):
        raise _Unavailable(
            REASON_POLICY_INVALID,
            "policy is not an approved, clinically reviewed, versioned laboratory policy",
        )
    for criterion, rule in policy["rules"].items():
        if criterion not in CRITERIA:
            raise _Unavailable(
                REASON_POLICY_INVALID,
                f"policy names an unsupported criterion {criterion!r}",
            )
        try:
            _policy_rule(rule, criterion)
        except ValueError as exc:
            raise _Unavailable(
                REASON_POLICY_INVALID, f"policy rule {criterion}: {exc}"
            ) from exc
    scenes = {
        (
            scene["gene"].strip().upper(),
            _mondo(scene["disease"]),
            _inheritance(scene["inheritance_mode"]),
        )
        for scene in policy["scenes"]
    }
    if (variant["gene"], variant["disease"], variant["inheritance_mode"]) not in scenes:
        raise _Unavailable(
            REASON_POLICY_SCOPE,
            "policy does not authorize the requested gene/disease/inheritance scene",
        )
    return policy


def _load_policy(ref, mode, variant):
    if ref["policy_id"] in DRAFT_CLAUSES:
        return _draft_policy(ref, mode, variant)
    return _registry_policy(ref, variant)


# --- Stored observations -----------------------------------------------------


def _load_observations(ids, variant):
    """Load content-addressed observations bound to this variant and assembly.

    Only gnomAD evidence is interpretable here. An observation from any other
    provider is refused as indeterminate: it is never read as the absence of
    the variant.
    """
    observations = []
    for observation_id in ids:
        try:
            observation = load_frequency_observation(observation_id)
        except (OSError, ValueError) as exc:
            raise _Unavailable(REASON_UNAVAILABLE, str(exc)) from exc
        if observation.get("variant_id") != variant["genomic_id"]:
            raise _Unavailable(
                REASON_VARIANT_MISMATCH,
                {
                    "observation_id": observation_id,
                    "expected": variant["genomic_id"],
                    "received": observation.get("variant_id"),
                },
            )
        if observation.get("reference_genome") != variant["reference_genome"]:
            raise _Unavailable(
                REASON_ASSEMBLY_MISMATCH,
                {
                    "observation_id": observation_id,
                    "expected": variant["reference_genome"],
                    "received": observation.get("reference_genome"),
                },
            )
        source = observation.get("source")
        if not isinstance(source, dict):
            raise _Unavailable(
                REASON_PROVIDER, f"{observation_id} has no recorded data provider"
            )
        kind = observation.get("observation_kind")
        if kind == ALLELE_NUMBER_KIND:
            # The same origin judgement the calculator's generic gate makes,
            # so a receipt is trusted on one path exactly when it is on the other.
            if site_receipt_origin_problem(observation) is not None:
                raise _Unavailable(
                    REASON_PROVIDER,
                    f"{observation_id} requires an official all-sites allele-number observation",
                )
        elif kind not in (None, "frequency") or source.get("api_url") != GNOMAD:
            raise _Unavailable(
                REASON_PROVIDER,
                f"{observation_id} is not a verified gnomAD observation; evidence from a "
                "data provider this assessor does not support is indeterminate, not absent",
            )
        observations.append(observation)
    return observations


def _split_obs(observations):
    primary = [
        o for o in observations if o.get("observation_kind") in (None, "frequency")
    ]
    sites = [o for o in observations if o.get("observation_kind") == ALLELE_NUMBER_KIND]
    return primary, sites


def _filtered(observation):
    return observation.get("filters") not in (None, [], ["PASS"])


# Whether a per-base allele number speaks for an allele, and whether one site
# receipt verifies one observation's absence, are decided with the calculator's
# generic gate: `allele_specific` and `verifies_absence` in
# acmg_semantic_validation, which bind dataset, release, assembly, callset and
# allele exactly and refuse any source but the official all-sites release.


def _observation_ids(observation, sites, criterion):
    """The observation and every site receipt that turns its zero into an
    absence; nothing else is cited."""
    ids = [observation["observation_id"]]
    if criterion == "PM2" and (observation.get("ac") or 0) == 0:
        ids += [
            site["observation_id"]
            for site in sites
            if verifies_absence(observation, site)
        ]
    return sorted(set(ids))


def _measurement(observation, measure, sites, criterion):
    """The exact value of one measure, or None and why it cannot be used."""
    details = {
        k: observation.get(k)
        for k in (
            "observation_id",
            "dataset",
            "dataset_release",
            "callset",
            "reference_genome",
            "ac",
            "an",
            "af",
            "faf95",
            "faf99",
            "filters",
        )
    }
    detect = observation.get("detectability")
    if isinstance(detect, dict) and detect.get("allele_specific") is False:
        return None, dict(details, reason="uncertain_detectability")
    absent = observation.get("lookup_status") == "not_found"
    if absent:
        problem = not_found_observation_problem(observation)
        if problem:
            return None, dict(details, reason="invalid_observation", problem=problem)
    verified_absence = False
    if criterion == "PM2" and (observation.get("ac") or 0) == 0:
        # gnomAD counts alleles. A zero is an absence only where the allele was
        # callable: a variant missing from gnomAD needs a verified site receipt
        # in the same callset; an indel's zero needs target-specific proof,
        # which a per-base allele number cannot give.
        verified_absence = any(verifies_absence(observation, site) for site in sites)
        if absent and not verified_absence:
            return None, dict(details, reason="absence_unverified")
        if (
            not absent
            and not verified_absence
            and allele_specific(observation) is not True
        ):
            return None, dict(details, reason="callability_unverified")
    problem = generic_observation_problem(observation)
    if problem and not (absent and (criterion != "PM2" or verified_absence)):
        return None, dict(details, reason="invalid_observation", problem=problem)
    if _filtered(observation) and not absent:
        return None, dict(details, reason="filtered_observation")
    if absent:
        # Below every BA1/BS1 cutoff by construction; for PM2, verified above.
        basis = "verified_absence" if criterion == "PM2" else "not_found"
        # The comparison uses the absence boundary, not a measured AF.
        return Fraction(0), dict(details, observed=None, exact=None, basis=basis)
    try:
        if measure == "af":
            number = Fraction(observation["ac"], observation["an"])
        elif measure == "ac":
            number = Fraction(observation["ac"])
        else:
            faf = observation.get(measure)
            if not isinstance(faf, dict) or faf.get("popmax") is None:
                return None, dict(details, reason="measure_missing")
            number = _num(faf["popmax"])
    except (ValueError, TypeError, ZeroDivisionError, KeyError) as exc:
        return None, dict(details, reason="invalid_frequency", problem=str(exc))
    if measure != "ac" and not 0 <= number <= 1:
        return None, dict(details, reason="invalid_frequency")
    if measure == "af":
        shown = float(number)
    elif measure == "ac":
        shown = observation["ac"]
    else:
        shown = observation[measure]["popmax"]
    return number, dict(details, observed=shown, exact=str(number))


def _decision(criterion, status, strength=None, measurements=(), rule=None, ids=()):
    return {
        "criterion": criterion,
        "status": status,
        "strength": strength if status == "met" else None,
        "frequency_observation_ids": sorted(set(ids)),
        "measurements": list(measurements),
        "rule": rule,
    }


def _passes(metric, thresholds):
    return all(OPERATORS[comparator](metric, value) for comparator, value in thresholds)


# --- Laboratory policies: clause evaluation ---------------------------------


def _lab_rule(policy, criterion, observations):
    """Evaluate one criterion of a laboratory policy.

    Every clause names one dataset, release and callset. A clause whose
    observation is missing, ambiguous or unusable is indeterminate. ``all`` is
    met only when every clause is met and not_met once one clause is not met;
    ``any`` is met once one clause is met and not_met only when every clause is
    not met; anything left is needs_review. Missing evidence is never read as
    a met clause.
    """
    rule = policy["rules"].get(criterion)
    if not isinstance(rule, dict):
        return _decision(
            criterion, "needs_review", rule={"reason": "policy_criterion_unavailable"}
        )
    primary, sites = _split_obs(observations)
    outcomes, measurements, used = [], [], set()
    for clause in rule["clauses"]:
        matching = [
            o
            for o in primary
            if all(
                o.get(k) == clause[k] for k in ("dataset", "dataset_release", "callset")
            )
        ]
        if len(matching) != 1:
            measurements.append(
                {"clause": clause, "reason": "required_frequency_missing_or_ambiguous"}
            )
            outcomes.append(None)
            continue
        observation = matching[0]
        metric, details = _measurement(observation, clause["measure"], sites, criterion)
        measurements.append(dict(details, clause=clause))
        if metric is None:
            outcomes.append(None)
            continue
        used.update(_observation_ids(observation, sites, criterion))
        outcomes.append(
            OPERATORS[clause["comparator"]](metric, _num(clause["threshold"]))
        )
    decided = [o for o in outcomes if o is not None]
    complete = len(decided) == len(outcomes)
    if rule["quantifier"] == "all":
        met, not_met = complete and all(decided), False in decided
    else:
        met, not_met = True in decided, complete and not any(decided)
    status = "met" if met else "not_met" if not_met else "needs_review"
    return _decision(criterion, status, rule["strength"], measurements, rule, used)


# --- Released CSpec rules ----------------------------------------------------


def _page_rule(snapshot, criterion):
    """The criterion's own specification text and visible strength, read from
    the snapshot's version-bound official page, as ``(text, url, strength,
    label_free)``.

    ``text`` is the page's complete text for the criterion, labels included.
    ``label_free`` is the same text without the labels the registry sets
    beside the specification's words ("VCEP Specifications:", the name of the
    strength); it is what a closed grammar can read. Both come from the one
    verified page, so the strength markup and whatever is parsed stay bound to
    the same version of the same material.

    None when the stored page cannot be trusted to be the released material
    for this specification id and version, or the criterion has no single
    visible strength on it.
    """
    material = snapshot.get("public_material") or {}
    response = snapshot["response"]
    page = material.get("official_page") or {}
    text, url = page.get("text"), page.get("url")
    if not isinstance(text, str) or not text.strip() or not isinstance(url, str):
        return None
    location = urlsplit(url)
    if (
        location.scheme != "https"
        or location.netloc not in PAGE_HOSTS
        or location.path.rstrip("/").split("/")[-1] != response.get("spec_id")
        or parse_qs(location.query).get("version") != [response.get("version")]
        or hashlib.sha256(text.encode("utf-8")).hexdigest() != page.get("sha256")
    ):
        return None
    # Historical receipts hash the Latin-1 rendering. Verify it above,
    # then recover the original UTF-8 only in this transient parsing view.
    if "â\x89" in text:
        try:
            text = text.encode("latin1").decode("utf-8")
        except UnicodeError:
            return None
    containers = BeautifulSoup(text, "html.parser").find_all(
        id=f"ruleSet-{response.get('rule_set_id')}"
    )
    if len(containers) != 1:
        return None
    dom = _criterion_dom(containers[0])
    if dom is None:
        return None
    rules, visible = dom
    rule_text = rules.get(criterion)
    strengths = list(visible.get(criterion) or [])
    if criterion == "BA1" and strengths == ["?"]:
        # The registry spells BA1's only strength "Stand Alone"; the shared
        # reader leaves it uncategorised. Accept it only when the page shows
        # exactly that one visible strength for BA1.
        standalone = containers[0].select(
            'tr.criteria-code.child[data-cspec-cc-label="BA1"]'
            ' .strength-spec:not(.hide)[data-cspec-strength="Stand Alone"]'
        )
        shown = containers[0].select(
            'tr.criteria-code.child[data-cspec-cc-label="BA1"] .strength-spec:not(.hide)'
        )
        if len(standalone) == 1 and len(shown) == 1:
            strengths = ["StandAlone"]
    if not rule_text or len(strengths) != 1 or strengths[0] not in STRENGTHS[criterion]:
        return None
    label_free = _criterion_text_without_labels(containers[0], criterion)
    if label_free is None:
        return None
    return rule_text, url, strengths[0], label_free


def _pinned_cdh1(text):
    """Case, whitespace and the registry's visible labels and punctuation
    vary with rendering; the same normalisation is applied to the page and to
    the pinned wording."""
    normalized = " ".join(text.casefold().split())
    normalized = re.sub(r"^vcep specifications:\s*", "", normalized)
    normalized = re.sub(r"\bsupporting\b\s*", "", normalized)
    for sign in ("\u2265", "\u2264"):
        normalized = normalized.replace(sign + " ", sign)
    return normalized.rstrip(". ")


def _cdh1_match(text):
    """Pin the released wording, not only the id and version."""
    return _pinned_cdh1(text) == _pinned_cdh1(CDH1_WORDING)


def _coverage_problem(coverage, observation):
    """Why the observation's gene coverage cannot back the CDH1 rule, or None."""
    if (
        not isinstance(coverage, dict)
        or coverage.get("gene") != CDH1_GENE
        or coverage.get("source_url") != GNOMAD
        or any(
            coverage.get(k) != observation.get(k)
            for k in ("dataset", "dataset_release", "callset")
        )
    ):
        return "coverage_unverified"
    try:
        depth = _num(coverage.get("mean_depth"))
    except ValueError:
        return "coverage_unverified"
    if not 0 <= depth <= 100000:
        return "coverage_unverified"
    return None if depth >= CDH1_COVERAGE_MINIMUM else "coverage_below_minimum"


def _subpopulations(observation):
    """Carrier counts per subpopulation, or the reason they cannot be
    established.

    gnomAD reports alleles, not people: one homozygote is two alleles in one
    individual. Individuals are therefore ``ac - homozygote_count``, and a
    partition that cannot explain the observed alleles is not enough to rule
    out a subpopulation with two or more of them.
    """
    populations = observation.get("populations")
    if not isinstance(populations, list) or not populations:
        return None, "population_counts_missing"
    rows = []
    for pop in populations:
        if (
            not isinstance(pop, dict)
            or not _counts(pop)
            or not isinstance(pop.get("id"), str)
            or not pop["id"].strip()
        ):
            return None, "population_counts_missing"
        rows.append(pop)
    if len({pop["id"] for pop in rows}) != len(rows):
        return None, "population_counts_missing"
    groups, counted_global = [], False
    for pop in rows:
        if pop["id"].strip().casefold() == "global":
            # Some registry layouts repeat the overall counts as a "global" row.
            if (
                pop["ac"] == observation["ac"]
                and pop["an"] == observation["an"]
                and not counted_global
            ):
                counted_global = True
                continue
            return None, "incomplete_population_counts"
        groups.append(pop)
    if not groups or sum(pop["ac"] for pop in groups) != observation["ac"]:
        return None, "incomplete_population_counts"
    reported = []
    for pop in groups:
        ac = pop["ac"]
        hom = pop.get("homozygote_count")
        if hom is not None and (type(hom) is not int or not 0 <= 2 * hom <= ac):
            return None, "carrier_count_unverified"
        if hom is None and ac < 2:
            hom = 0  # fewer than two alleles cannot include a homozygote
        if hom is None and ac == 2:
            # One homozygote or two heterozygotes: only matters when the
            # subpopulation already exceeds its limit.
            if Fraction(ac, pop["an"]) > CDH1_SUBPOPULATION_LIMIT:
                return None, "carrier_count_unverified"
            carriers, applies = None, False
        elif hom is None:
            carriers, applies = None, True  # three or more alleles: two or more people
        else:
            carriers, applies = ac - hom, ac - hom >= 2
        reported.append(
            {
                "id": pop["id"],
                "ac": ac,
                "an": pop["an"],
                "homozygote_count": hom,
                "carriers": carriers,
                "condition_applies": applies,
                "exact": str(Fraction(ac, pop["an"])),
            }
        )
    return reported, None


def _cdh1_rule(observations):
    rule = {
        "criterion": "PM2",
        "strength": "Supporting",
        "source_location": CDH1_SOURCE,
        "coverage_minimum": "30x",
        "measure": "af",
        "comparator": "<=",
        "threshold": "1/100000",
        "overall_limit": "1/100000",
        "subpopulation_limit": "1/50000",
        "subpopulation_minimum_individuals": 2,
    }
    primary, sites = _split_obs(observations)
    if len(primary) != 1:
        return _decision(
            "PM2",
            "needs_review",
            rule=rule,
            measurements=[{"reason": "required_frequency_missing_or_ambiguous"}],
        )
    observation = primary[0]
    ids = _observation_ids(observation, sites, "PM2")
    metric, details = _measurement(observation, "af", sites, "PM2")
    if metric is None:
        return _decision(
            "PM2", "needs_review", measurements=[details], rule=rule, ids=ids
        )
    problem = _coverage_problem(observation.get("gene_coverage"), observation)
    if problem:
        return _decision(
            "PM2",
            "needs_review",
            measurements=[dict(details, reason=problem)],
            rule=rule,
            ids=ids,
        )
    details["gene_coverage"] = observation["gene_coverage"]
    if metric > CDH1_OVERALL_LIMIT:
        return _decision("PM2", "not_met", measurements=[details], rule=rule, ids=ids)
    within_subpopulations = True
    if details.get("basis") != "verified_absence" and observation["ac"] > 0:
        # Absent from a verified callset, or observed in nobody: no
        # subpopulation can hold two individuals.
        groups, problem = _subpopulations(observation)
        if problem:
            return _decision(
                "PM2",
                "needs_review",
                measurements=[dict(details, reason=problem)],
                rule=rule,
                ids=ids,
            )
        details["subpopulations"] = groups
        within_subpopulations = all(
            Fraction(group["ac"], group["an"]) <= CDH1_SUBPOPULATION_LIMIT
            for group in groups
            if group["condition_applies"]
        )
    return _decision(
        "PM2",
        "met" if within_subpopulations else "not_met",
        "Supporting",
        [details],
        rule,
        ids,
    )


def _population_cutoff_decision(snapshot, rule, observations):
    """Disprove a necessary condition only. Passing it cannot award evidence."""
    criterion = rule["criterion"]
    scene = snapshot["response"]["scene"]
    gene = str(scene.get("gene") or "").casefold()
    if rule["inherits_ba1"]:
        parent = _page_rule(snapshot, "BA1")
        base = (
            parse_frequency_rule("BA1", parent[2], parent[3], parent[1])
            if parent
            else {}
        )
        if (
            base.get("interpreter") != rule["interpreter"]
            or base.get("required_gene") not in (None, gene)
            or rule["measure"] not in ("faf", base.get("measure"))
        ):
            return _decision(
                criterion,
                "needs_review",
                rule=dict(
                    rule,
                    reason="referenced_ba1_unresolved",
                    resolution_status="unresolved",
                ),
            )
        rule.update(
            measure=base["measure"],
            requires_ad=base["requires_ad"] or rule["requires_ad"],
        )
    if rule["required_gene"] not in (None, gene) or (
        rule["requires_ad"]
        and _inheritance(scene.get("inheritance_id")) != "HP:0000006"
    ):
        return _decision(
            criterion,
            "needs_review",
            rule=dict(
                rule,
                reason="population_rule_scene_mismatch",
                resolution_status="unresolved",
            ),
        )
    cutoff = Fraction(rule["threshold_exact"])
    op = rule["comparator"]
    pm2 = rule["measure"] == "af_upper95"
    # Supported observation profile. Never add overlapping platform counts.
    primary, sites = _split_obs(observations)
    matches = [
        o
        for o in primary
        if o.get("dataset") == "gnomad_r4"
        and o.get("dataset_release") == "4.1"
        and o.get("callset") == "joint"
        and o.get("reference_genome") == "GRCh38"
    ]
    if len(matches) != 1:
        return _decision(
            criterion,
            "needs_review",
            rule=rule,
            measurements=[{"reason": "required_frequency_missing_or_ambiguous"}],
        )
    obs = matches[0]
    value, details = _measurement(
        obs, "ac" if pm2 else rule["measure"], sites, criterion
    )
    status = "needs_review"
    if value is None or details.get("observed") is None:
        details.setdefault("reason", "population_metric_missing")
    elif pm2:
        # A single population above the ceiling disproves PM2 even before
        # computing an upper confidence limit. FAF95 is a LOWER bound.
        details.pop("observed")
        details.pop("exact")
        details["reason"] = "upper95_and_population_conditions_required"
        for pop in obs.get("populations") or []:
            if not isinstance(pop, dict) or pop.get("id") not in (
                "afr",
                "amr",
                "eas",
                "mid",
                "nfe",
                "sas",
            ):
                continue
            ac, an = pop.get("ac"), pop.get("an")
            if (
                type(ac) is int
                and type(an) is int
                and 0 < ac <= an <= obs["an"]
                and ac <= obs["ac"]
                and not OPERATORS[op](Fraction(ac, an), cutoff)
            ):
                status = "not_met"
                details.pop("reason")
                details.update(
                    basis="subpopulation_af_exceeds_upper95_ceiling",
                    population=pop["id"],
                    population_ac=ac,
                    population_an=an,
                    observed=float(Fraction(ac, an)),
                    exact=str(Fraction(ac, an)),
                    verification="observed_af_exceeds_upper95_ceiling",
                    clause=dict(
                        measure="subpopulation_af",
                        comparator=op,
                        threshold=float(cutoff),
                    ),
                )
                break
    else:
        population = obs[rule["measure"]].get("popmax_population")
        if not isinstance(population, str) or not population.strip():
            details["reason"] = "missing_popmax_population"
        elif not OPERATORS[op](value, cutoff):
            details["verification"] = "popmax_faf_outside_threshold"
            status = "not_met"
        else:
            # The observation cannot attest comparable disease prevalence.
            details["reason"] = "population_applicability_required"
    return _decision(
        criterion, status, rule["strength"], [details], rule, [obs["observation_id"]]
    )


def _official_rule(snapshot, criterion, observations):
    """Evaluate one criterion against its Released specification."""
    response = snapshot["response"]
    page_rule = _page_rule(snapshot, criterion)
    identity = (response.get("spec_id"), response.get("version"))
    if criterion == "PM2" and identity == CDH1_IDENTITY:
        # The CDH1 wording is not machine-readable by the generic parser
        # ("one out of 100,000 alleles", a coverage term, a carrier
        # condition); it has its own interpreter, used only once the page is
        # proven to be the released material and still says exactly that.
        if page_rule and page_rule[2] == "Supporting" and _cdh1_match(page_rule[0]):
            return _cdh1_rule(observations)
        return _decision(
            criterion,
            "needs_review",
            rule={"reason": REASON_CDH1_MATERIAL, "source_location": CDH1_SOURCE},
        )
    if page_rule:
        text, url, strength, label_free = page_rule
        rule = parse_frequency_rule(
            criterion,
            strength,
            label_free,
            f"{url}#ruleSet-{response['rule_set_id']}-{criterion}",
        )
        # The rule quotes the page as the registry rendered it, labels included.
        rule["text"] = text
    else:
        material = (
            (snapshot.get("public_material") or {}).get("frequency_rules") or {}
        ).get(criterion) or {}
        strength = material.get("strength")
        if strength not in STRENGTHS[criterion]:
            return _decision(
                criterion,
                "needs_review",
                rule={"reason": "frequency_rule_strength_unverified"},
            )
        rule = _frequency_rule(snapshot, criterion, strength)
    rule = dict(rule, spec_id=identity[0], version=identity[1])
    if rule.get("resolution_status") != "resolved":
        return _decision(criterion, "needs_review", rule=rule)
    if rule.get("interpreter") == "necessary_population_cutoff":
        return _population_cutoff_decision(snapshot, rule, observations)
    primary, sites = _split_obs(observations)
    bound = [
        o
        for o in primary
        if o.get("dataset") in rule["allowed_datasets"]
        and o.get("dataset_release") in rule["allowed_releases"]
        and o.get("callset") == rule["callset"]
    ]
    if len(bound) != 1:
        return _decision(
            criterion,
            "needs_review",
            measurements=[{"reason": "required_frequency_missing_or_ambiguous"}],
            rule=rule,
        )
    observation = bound[0]
    ids = _observation_ids(observation, sites, criterion)
    metric, details = _measurement(observation, rule["measure"], sites, criterion)
    if metric is None:
        return _decision(
            criterion, "needs_review", measurements=[details], rule=rule, ids=ids
        )
    # Reuse the released parser's exact comparison and provenance checks.
    outcome = evaluate_frequency_rule(rule, observation)
    state, why = outcome["status"], outcome.get("reason")
    if state in {"met", "not_met"}:
        status = state
    elif (
        why == "measure_missing"
        and details.get("basis") == "verified_absence"
        and rule["measure"] == "af"
        and rule["metric_scope"] == "overall"
    ):
        bounds = [(rule["comparator"], Fraction(rule["threshold_exact"]))]
        if rule.get("upper_comparator"):
            bounds.append(
                (rule["upper_comparator"], Fraction(rule["upper_threshold_exact"]))
            )
        status = "met" if _passes(metric, bounds) else "not_met"
        why = "verified_absence"
    else:
        status = "needs_review"
    details["verification"] = why or state
    return _decision(criterion, status, strength, [details], rule, ids)


# --- Assessment and receipts -------------------------------------------------

MANUAL_NOTE = (
    "No applicable Released CSpec and no explicit laboratory policy. The "
    "frequency criteria are not scored here: record the manual review and its "
    "rationale at the calculator."
)


def _evaluate(snapshot, variant, ids, criteria, ref, mode):
    """Assess from trusted inputs only. The same inputs give the same
    assessment, in this process or any other."""
    resolution = snapshot.get("response") or {}
    scene = resolution.get("scene") or {}
    expected = {
        "gene": variant["gene"],
        "mondo_id": variant["disease"],
        "inheritance_id": variant["inheritance_mode"],
    }
    if any(scene.get(k) != v for k, v in expected.items()):
        return _result(
            "needs_review",
            mode,
            review_reasons=[
                _reason(
                    REASON_SCENE,
                    {
                        "resolved": {k: scene.get(k) for k in expected},
                        "received": expected,
                    },
                    criteria,
                )
            ],
        )
    state = resolution.get("resolution_status")
    if (
        resolution.get("historical")
        or resolution.get("current_index_reconfirmed") is not True
        or state not in {"resolved", "no_applicable_spec"}
    ):
        return _result(
            "needs_review",
            mode,
            review_reasons=[
                _reason(
                    REASON_RESOLUTION,
                    {
                        "resolution_status": state,
                        "historical": bool(resolution.get("historical")),
                        "current_index_reconfirmed": resolution.get(
                            "current_index_reconfirmed"
                        ),
                    },
                    criteria,
                )
            ],
        )
    note = None
    if state == "resolved":
        gap = verify_attachment_material(snapshot)
        if gap is not None:
            return _result(
                "needs_review",
                mode,
                review_reasons=[
                    dict(reason, affected_criteria=list(criteria))
                    for reason in gap["review_reasons"]
                ],
            )
        authority = {
            "type": "released_cspec",
            "id": resolution["spec_id"],
            "version": resolution["version"],
            "sha256": snapshot["material_sha256"],
            "source": (resolution.get("sources") or {}).get("official_page"),
        }
        if ref is not None:
            note = (
                "policy_ref was not applied: the Released CSpec for this scene "
                "has priority and no laboratory policy substitutes for it."
            )

        def evaluate(criterion, observations):
            return _official_rule(snapshot, criterion, observations)

    else:
        policy = _load_policy(ref, mode, variant) if ref is not None else None
        if policy is None:
            return _result(
                "manual",
                mode,
                authority={"type": "manual"},
                evaluation=[],
                note=MANUAL_NOTE,
            )
        authority = {
            "type": policy["authority"],
            "id": policy["policy_id"],
            "version": policy["version"],
            "sha256": _digest(policy),
            "source": policy["source"],
        }

        def evaluate(criterion, observations):
            return _lab_rule(policy, criterion, observations)

    observations = _load_observations(ids, variant)
    evaluated = [evaluate(criterion, observations) for criterion in criteria]
    unknown = [row for row in evaluated if row["status"] == "needs_review"]
    met = {row["criterion"] for row in evaluated if row["status"] == "met"}
    reasons = []
    if unknown:
        reasons.append(
            _reason(
                REASON_INCOMPLETE,
                {
                    row["criterion"]: [
                        item["reason"]
                        for item in row["measurements"]
                        if item.get("reason")
                    ]
                    or [(row.get("rule") or {}).get("reason")]
                    for row in unknown
                },
                [row["criterion"] for row in unknown],
            )
        )
    if "PM2" in met and met & {"BA1", "BS1"}:
        reasons.append(
            _reason(REASON_CONFLICT, "PM2 conflicts with BA1 or BS1", sorted(met))
        )
    extra = {"note": note} if note else {}
    if reasons:
        return _result(
            "needs_review",
            mode,
            authority=authority,
            evaluation=evaluated,
            review_reasons=reasons,
            **extra,
        )
    receipt = {
        "format": FORMAT,
        "version": RECEIPT_VERSION,
        "mode": mode,
        "authority": authority,
        "variant_context": variant,
        "resolution_id": snapshot["resolution_id"],
        "resolution_material_sha256": snapshot["material_sha256"],
        "frequency_observation_ids": ids,
        "criteria": criteria,
        "policy_ref": ref,
        "evaluation": evaluated,
    }
    receipt["sha256"] = _digest(receipt)
    return _result(
        "assessed",
        mode,
        authority=authority,
        evaluation=evaluated,
        receipt=receipt,
        **extra,
    )


def assess_population_frequency(arguments):
    """Issue a frequency assessment from resolved rules and stored observations."""
    mode = "formal"
    criteria = []
    try:
        if not isinstance(arguments, dict):
            raise _Unavailable(REASON_UNAVAILABLE, "arguments must be an object")
        mode = arguments.get("mode", "formal")
        if not isinstance(mode, str) or mode not in MODES:
            mode = "formal"
            raise _Unavailable(REASON_UNAVAILABLE, "mode must be formal or simulation")
        variant = _context(arguments.get("variant_context"))
        requested = arguments.get("criteria")
        criteria = _items(
            ["PM2"] if requested is None else requested, "criteria", CRITERIA
        )
        ids = _items(
            arguments.get("frequency_observation_ids"), "frequency_observation_ids"
        )
        ref = _policy_ref(arguments.get("policy_ref"))
        resolution_id = arguments.get("resolution_id")
        portable = arguments.get("resolution_receipt")
        if portable is None and not resolution_id:
            raise _Unavailable(
                REASON_UNAVAILABLE, "resolution_id or resolution_receipt is required"
            )
        snapshot = (
            import_cspec_receipt(portable)
            if portable is not None
            else load_cspec_snapshot(resolution_id)
        )
        if resolution_id is not None and snapshot["resolution_id"] != resolution_id:
            raise _Unavailable(
                REASON_UNAVAILABLE, "resolution_receipt does not match resolution_id"
            )
        return _evaluate(snapshot, variant, ids, criteria, ref, mode)
    except _Unavailable as exc:
        return _result(
            "needs_review",
            mode,
            review_reasons=[_reason(exc.reason, exc.detail, criteria)],
        )
    except Exception as exc:  # a tool must never raise
        return _result(
            "needs_review",
            mode,
            review_reasons=[
                _reason(REASON_UNAVAILABLE, f"{type(exc).__name__}: {exc}", criteria)
            ],
        )


def _frequency_validations(rows):
    """The calculator's ``frequency_validations`` shape for every observation
    the assessment actually measured."""
    entries = []
    for row in rows:
        rule = row.get("rule") if isinstance(row.get("rule"), dict) else {}
        for item in row["measurements"]:
            if item.get("observation_id") is None or (
                item.get("exact") is None and item.get("basis") != "verified_absence"
            ):
                continue
            definition = item.get("clause")
            if not isinstance(definition, dict):
                definition = rule
            entries.append(
                {
                    "criterion": row["criterion"],
                    "status": row["status"],
                    "observation_id": item["observation_id"],
                    "observed": item.get("observed"),
                    "exact": item.get("exact"),
                    "threshold": definition.get("threshold"),
                    "comparator": definition.get("comparator"),
                    "measure": definition.get("measure"),
                    "callset": item.get("callset"),
                    "dataset_release": item.get("dataset_release"),
                    "reference_genome": item.get("reference_genome"),
                    "verification": item.get("verification") or item.get("reason"),
                }
            )
    return entries


def _evidence_reasons(rows, evidence, variant):
    """Where the calculator's evidence disagrees with the verified assessment,
    then the legacy generic frequency and source-fact gates. The receipt never
    replaces those gates: a `met` frequency record without observation ids or
    source facts is still reported."""
    records = {}
    for record in evidence if isinstance(evidence, list) else []:
        if isinstance(record, dict) and record.get("criterion") in CRITERIA:
            records[record["criterion"]] = record
    by_criterion = {row["criterion"]: row for row in rows}
    met = {code for code, record in records.items() if record.get("status") == "met"}
    reasons = []
    if "PM2" in met and met & {"BA1", "BS1"}:
        reasons.append(
            _reason(REASON_CONFLICT, "PM2 conflicts with BA1 or BS1", sorted(met))
        )
    for code in sorted(met | by_criterion.keys()):
        row, record = by_criterion.get(code), records.get(code)
        assessed_met = row is not None and row["status"] == "met"
        claimed_met = code in met
        problem = None
        if assessed_met != claimed_met:
            problem = (
                f"{code} is {'met' if claimed_met else 'not met'} in the evidence but "
                f"{'not met' if claimed_met else 'met'} in the verified assessment"
            )
        elif assessed_met:
            accepted = {None, "StandAlone"} if code == "BA1" else {row["strength"]}
            cited = record.get("frequency_observation_ids")
            cited = cited if isinstance(cited, list) else []
            if record.get("strength") not in accepted:
                problem = (
                    f"{code} strength {record.get('strength')!r} does not match the "
                    f"verified {row['strength']!r}"
                )
            elif sorted(set(cited)) != row["frequency_observation_ids"]:
                problem = f"{code} frequency_observation_ids do not match the verified assessment"
        if problem:
            reasons.append(_reason(REASON_EVIDENCE_MISMATCH, problem, [code]))
    met_records = [records[code] for code in sorted(met)]
    try:
        legacy = generic_frequency_reasons(met_records, variant)
        missing = missing_source_facts_criteria(met_records)
    except (TypeError, KeyError, AttributeError) as exc:
        return reasons + [
            _reason(
                REASON_EVIDENCE_MISMATCH,
                f"a met frequency evidence record is malformed ({type(exc).__name__}: {exc})",
                sorted(met),
            )
        ]
    reasons += [
        dict(reason, affected_criteria=list(reason.get("affected_criteria") or ()))
        for reason in legacy
    ]
    if missing:
        reasons.append(
            _reason(
                REASON_MISSING_SOURCE_FACTS,
                "met frequency criteria without source_facts: " + ", ".join(missing),
                missing,
            )
        )
    return reasons


def _review(receipt, snapshot, variant_context, evidence):
    if (
        not isinstance(receipt, dict)
        or receipt.get("format") != FORMAT
        or receipt.get("version") != RECEIPT_VERSION
        or receipt.get("mode") != "formal"
    ):
        raise _Unavailable(
            REASON_RECEIPT_INVALID, "a formal v1 frequency receipt is required"
        )
    variant = _context(variant_context)
    ids = _items(receipt.get("frequency_observation_ids"), "frequency_observation_ids")
    criteria = _items(receipt.get("criteria"), "criteria", CRITERIA)
    ref = _policy_ref(receipt.get("policy_ref"))
    _validate_snapshot_object(snapshot)
    fresh = _evaluate(snapshot, variant, ids, criteria, ref, "formal")["data"]
    if "receipt" not in fresh or _json(receipt) != _json(fresh["receipt"]):
        raise _Unavailable(
            REASON_RECEIPT_INVALID,
            "receipt does not reproduce from the verified variant, CSpec, policy "
            "and observations",
        )
    rows = fresh["evaluation"]
    return {
        "review_reasons": _evidence_reasons(rows, evidence, variant),
        "assessment": fresh,
        "evaluation": rows,
        "frequency_validations": _frequency_validations(rows),
    }


def review_population_frequency_receipt(receipt, snapshot, variant_context, evidence):
    """Verify a formal receipt and hand back what the verification computed.

    ``review_reasons`` is empty when the receipt reproduces from the snapshot,
    the stored observations and the policy registry, the calculator's evidence
    records agree with it, and the legacy generic frequency and source-fact
    gates pass. ``assessment`` and ``evaluation`` are the recomputed result;
    ``frequency_validations`` has the calculator's per-observation shape.
    """
    try:
        return _review(receipt, snapshot, variant_context, evidence)
    except Exception as exc:
        return {
            "review_reasons": [
                _reason(REASON_RECEIPT_INVALID, f"{type(exc).__name__}: {exc}")
            ],
            "assessment": None,
            "evaluation": [],
            "frequency_validations": [],
        }


def validate_population_frequency_receipt(receipt, snapshot, variant_context, evidence):
    """Review reasons for a formal frequency receipt; an empty list means valid.

    The receipt's digest is not trusted: the assessment is computed again from
    the validated snapshot, the observation ids and the policy it names, and
    must equal the receipt exactly. Simulation receipts, altered outcomes with
    a recomputed digest, another variant, scene, assembly, CSpec version or
    policy file, and evidence that disagrees with the assessment are refused.
    """
    return review_population_frequency_receipt(
        receipt, snapshot, variant_context, evidence
    )["review_reasons"]
