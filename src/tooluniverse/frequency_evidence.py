"""Structured CSpec frequency rules and their gnomAD observation binding."""

import contextlib
import hashlib
import json
import math
import operator
import os
import re
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, Optional


def observation_location() -> tuple[Path, str]:
    """The directory observations are stored in, and the setting that chose it.

    One order in every entry point: ``TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR``,
    ``TOOLUNIVERSE_CACHE_DIR/frequency_observations``,
    ``XDG_CACHE_HOME/tooluniverse/frequency_observations``, then
    ``~/.tooluniverse/frequency_observations``. A blank setting is no setting
    and falls through, as it does for the CSpec snapshot directory; taken
    literally, ``"   "`` was a relative directory of that name in the working
    directory. The explicit setting is what lets a process with a read-only
    home directory, or read-only shared cache data, still store observations.
    """
    configured = (
        os.environ.get("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR") or ""
    ).strip()
    if configured:
        return (
            Path(configured).expanduser(),
            "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR",
        )
    cache = (os.environ.get("TOOLUNIVERSE_CACHE_DIR") or "").strip()
    if cache:
        return (
            Path(cache).expanduser() / "frequency_observations",
            "TOOLUNIVERSE_CACHE_DIR",
        )
    xdg = (os.environ.get("XDG_CACHE_HOME") or "").strip()
    if xdg:
        return (
            Path(xdg).expanduser() / "tooluniverse" / "frequency_observations",
            "XDG_CACHE_HOME",
        )
    return Path.home() / ".tooluniverse" / "frequency_observations", "default"


def _observation_dir() -> Path:
    return observation_location()[0]


OBSERVATION_STORE_ERROR_CODE = "frequency_observation_store_unwritable"

_REPAIR = (
    "Set TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR to a directory this process can "
    "write to, or point TOOLUNIVERSE_CACHE_DIR or XDG_CACHE_HOME at one."
)


class FrequencyObservationStorageError(OSError):
    """The store could not take a record: where, why, and what to do.

    A directory that cannot be written used to surface as a bare
    ``PermissionError`` naming a temporary file, which the engine reported as a
    retriable server error ("Retry the request"). This carries the directory,
    the setting that chose it and the repair. It is an ``OSError``, so callers
    that already catch one keep catching it, and the whole guidance is in
    ``str()`` because that is what those callers record. Nothing is stored and
    no ``observation_id`` is issued: an id handed out here would not resolve.
    """

    error_code = OBSERVATION_STORE_ERROR_CODE

    def __init__(
        self, directory: Path, source: str, operation: str, exc: OSError
    ) -> None:
        reason = exc.strerror or str(exc)
        chosen = (
            "the default location" if source == "default" else f"chosen by {source}"
        )
        message = (
            f"Cannot store the frequency observation in {directory} "
            f"({chosen}): {reason}. This is a storage "
            "configuration problem on this machine, not a failed lookup. No "
            "observation was stored and no observation_id was issued. "
            f"{_REPAIR}"
        )
        super().__init__(message)
        self.message = message
        self.directory = str(directory)
        self.path_source = source
        self.operation = operation
        # OSError.__init__ resets both from its arguments, so they follow it.
        self.errno = exc.errno
        self.strerror = reason
        self.guidance = [
            _REPAIR,
            (
                "A read-only store can still serve the observations already in "
                "it; only storing a new one needs a writable directory."
            ),
        ]

    def __str__(self) -> str:
        # An OSError with an errno prints "[Errno N] <strerror>" and drops
        # everything else; the message is the part a caller can act on.
        return self.message

    @property
    def details(self) -> Dict[str, Any]:
        """The failure as a caller can report it: the same facts as the message."""
        return {
            "error_code": self.error_code,
            "operation": self.operation,
            "directory": self.directory,
            "path_source": self.path_source,
            "errno": self.errno,
            "guidance": list(self.guidance),
        }


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _content_id(observation: Dict[str, Any]) -> str:
    content = {
        key: value for key, value in observation.items() if key != "observation_id"
    }
    return "gnomad_" + hashlib.sha256(_canonical(content).encode("utf-8")).hexdigest()


def store_frequency_observation(observation: Dict[str, Any]) -> str:
    """Persist one public gnomAD observation and return its content id.

    The id is returned only once the record is in the store, or was already
    there. A directory that cannot take it raises
    :class:`FrequencyObservationStorageError`; an observation that is already
    stored needs no write, so a read-only directory still serves it.
    """
    observation_id = _content_id(observation)
    if observation.get("observation_id") not in {None, observation_id}:
        raise ValueError("frequency observation_id does not match its content")
    observation = dict(observation, observation_id=observation_id)
    directory, source = observation_location()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise FrequencyObservationStorageError(
            directory, source, "create_directory", exc
        ) from exc
    path = directory / f"{observation_id}.json"
    if path.is_symlink():
        raise ValueError("frequency observation symlinks are not allowed")
    if path.is_file():
        load_frequency_observation(observation_id)
    else:
        # The bytes and the content id are unchanged, so observations stored
        # before this landed keep validating and are never rewritten.
        try:
            _write_atomically(path, json.dumps(observation, sort_keys=True))
        except OSError as exc:
            raise FrequencyObservationStorageError(
                directory, source, "write", exc
            ) from exc
    return observation_id


def _write_atomically(path: Path, text: str) -> None:
    """Land a whole file under its final name; a reader never sees a partial one."""
    temporary = path.parent / f".{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    try:
        # Exclusive creation, 0o666 through the umask: the mode write_text gave.
        with open(temporary, "x", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def load_frequency_observation(observation_id: str) -> Dict[str, Any]:
    if not isinstance(observation_id, str) or not re.fullmatch(
        r"gnomad_[0-9a-f]{64}", observation_id
    ):
        raise ValueError(f"invalid frequency observation_id: {observation_id!r}")
    path = _observation_dir() / f"{observation_id}.json"
    if path.is_symlink():
        raise ValueError("frequency observation symlinks are not allowed")
    if not path.is_file():
        raise FileNotFoundError(f"unknown frequency observation_id: {observation_id}")
    observation = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(observation, dict):
        raise ValueError("frequency observation must be an object")
    if (
        observation.get("observation_id") != observation_id
        or _content_id(observation) != observation_id
    ):
        raise ValueError("frequency observation_id does not match its content")
    return observation


def generic_observation_problem(observation: Dict[str, Any]) -> Optional[str]:
    """Check provenance and counts, without selecting any clinical threshold."""
    from .gnomad_tool import request_bound_assembly

    source = observation.get("source")
    if (
        not isinstance(source, dict)
        or source.get("api_url") != "https://gnomad.broadinstitute.org/api"
    ):
        return "missing or untrusted frequency source"
    if any(
        block.get("degraded")
        or block.get("error")
        or block.get("error_code")
        or block.get("lookup_status", "found") != "found"
        or block.get("status", "success") not in ("success", "found")
        for block in (source, observation)
    ):
        return "unsuccessful lookup cannot establish a frequency"
    dataset = observation.get("dataset")
    if not isinstance(dataset, str) or request_bound_assembly(
        dataset
    ) != observation.get("reference_genome"):
        return "frequency dataset and assembly do not agree"
    if not observation.get("dataset_release") or observation.get("callset") not in (
        "joint",
        "exome",
        "genome",
    ):
        return "frequency release or callset missing"
    ac, an = observation.get("ac"), observation.get("an")
    if type(ac) is not int or type(an) is not int or an <= 0 or ac < 0 or ac > an:
        return "a verified AC and positive AN are required"
    af = observation.get("af")
    if af is not None and (
        type(af) not in (float, int)
        or not 0 <= af <= 1
        or not math.isclose(af, ac / an, rel_tol=1e-6)
    ):
        return "allele frequency and counts do not agree"
    return None


_COUNT = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
_FRACTION = rf"{_COUNT}(?:\s*/\s*|\s+(?:out\s+of|in)\s+){_COUNT}"
_DECIMAL = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:e[+-]?[0-9]+)?"
_FREQUENCY_LITERAL = rf"(?:{_FRACTION}|{_DECIMAL}(?:\s*%)?)(?![\w%/+-]|\.[\w.]|,[0-9])"
_COMPARISON = re.compile(
    rf"(?P<op><=|>=|<|>)\s*(?P<value>{_FREQUENCY_LITERAL})"
    rf"(?:\s*\(\s*(?P<alias>{_FREQUENCY_LITERAL})\s*\))?"
)
_MEASURE = re.compile(
    r"\b(?:filtering allele frequency(?:\s*\(faf(?:95|99)?\))?|"
    r"minor allele frequency(?:\s*\(maf\))?|"
    r"allele frequency(?:\s*\(af\))?|faf95|faf99|faf|af)(?!\w)"
)
_DATASET = re.compile(r"\b(?:gnomad\s+v(?P<release>[0-9]+(?:\.[0-9]+)*)|exac)\b")
_CALLSET = re.compile(r"\b(?:joint|exomes?|genomes?)\b")
# "joint exomes and genomes" and "exomes/genomes (joint)" each name one
# callset, the joint one; "exomes and genomes" alone stays ambiguous.
_JOINT_CALLSET = re.compile(
    r"\b(?:joint\s*\(?\s*exomes?\s*(?:/|and|&)\s*genomes?"
    r"|exomes?\s*(?:/|and|&)\s*genomes?\s*\(?\s*joint)\s*\)?"
)
_SCOPE = re.compile(r"\b(?:overall|global|grpmax|popmax)\b")
_ANCESTRY = re.compile(r"\bancestry\s+([a-z0-9_-]+)\b")
_FOUNDER_EXCLUSION = re.compile(
    r"[,;\s]+except\s+(?:for\s+)?((?:documented\s+)?founder variants?)\Z"
)
# Punctuation standing alone separates the modelled terms; it qualifies nothing.
_SEPARATORS = frozenset({"(", ")", "[", "]", ",", ";", ":", "/"})
_NORMALIZE = str.maketrans(
    {"≤": "<=", "≥": ">=", "＜": "<", "＞": ">", "−": "-", "％": "%"}
)
_COMPARATORS = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}


def _ratio_literal(text: str) -> Fraction:
    """Read a full, bounded frequency literal as an exact ratio."""
    # Limit both exponent magnitude and the mantissa before constructing integers.
    if len(text) > 64:
        raise ValueError("frequency literal too large")
    pieces = re.split(r"\s*/\s*|\s+out\s+of\s+|\s+in\s+", text.replace(",", ""))
    if len(pieces) == 2:
        value = Fraction(int(pieces[0]), int(pieces[1]))
    else:
        decimal = Decimal(text.removesuffix("%").strip())
        if not decimal.is_finite() or abs(decimal.adjusted()) > 324:
            raise ValueError("unsupported frequency magnitude")
        value = Fraction(decimal)
        if text.endswith("%"):
            value /= 100
    if not 0 <= value <= 1 or (value != 0 and float(value) == 0.0):
        raise ValueError("frequency must be representable between zero and one")
    return value


def _comparison_value(match: re.Match) -> Fraction:
    value = _ratio_literal(match["value"])
    if match["alias"] is not None and _ratio_literal(match["alias"]) != value:
        raise ValueError("frequency displays disagree")
    return value


def _frequency_terms(text: str):
    """Extract each supported binding once and reject unconsumed text.

    A binding named twice by the same word is only repetition; two different
    words for one binding leave the rule ambiguous.
    """
    terms = []
    for pattern in (_MEASURE, _DATASET, _CALLSET, _SCOPE, _ANCESTRY):
        matches = list(pattern.finditer(text))
        if len({match[0].removesuffix("s") for match in matches}) > 1:
            raise ValueError("ambiguous frequency rule")
        terms.append(matches[0] if matches else None)
        text = pattern.sub(" ", text)
    if any(word != "in" and word not in _SEPARATORS for word in text.split()):
        raise ValueError("unsupported frequency qualifier")
    return terms


# A narrative can prove that a necessary cutoff failed without proving
# eligibility. Never send that limited result through the simple AF evaluator.
_POPMAX = r"(?:the )?subpopulation with the highest frequency(?: \(popmax\))?"
_FAF_CLAUSE = re.compile(
    rf"allele frequency is {_COMPARISON.pattern}(?: for (?P<gene>[a-z][a-z0-9-]*))?"
    rf" based on (?:the )?filtering allele frequency \(faf(?P<confidence>95|99)?\)"
    rf" in gnomad in {_POPMAX}"
)
_UPPER_CLAUSE = re.compile(
    rf"a threshold of {_COMPARISON.pattern} in {_POPMAX} "
    r"when using the upper bound of (?:the )?95% ci activates this rule"
)
# Recognize explanatory material by its function, never by a document ID.
# Unrecognized sentences, exceptions and conflicting restatements stop parsing.
_CONTEXT = re.compile(
    r"(?:the values used to calculate (?:the )?(?:ba1|bs1|pm2) thresholds? were derived from studies |"
    r"if a subpopulation specific faf other than the popmax is needed, |"
    r"using the inverse af tab, |the faf by platform \(e\.g\., exome vs\. genome; |"
    r"caution is needed when considering |despite this conservative nature |"
    r"traditionally, once a variant is classified |see svi guidance \(|"
    r"confidence interval tools, such as |due to current technical limitations |"
    r"caution should be used when |population databases may contain )[^<>]+"
)
_APPLICATION = re.compile(
    r"these thresholds can be applied to any population where disease prevalence "
    r"is considered comparable \(1/[0-9,]+ or lower\)"
    r"(?:, where the most frequent pathogenic variant accounts for no more than "
    r"[\d.]+% of cases \(e\.g\., has an allele frequency of <=[\d.]+ in cases "
    r"based on the upper bound of 95% ci\), and where the penetrance of a pathogenic "
    r"variant is expected to be at least [\d.]+% \([^<>]+\))?"
)
_UPPER_TABLE = re.compile(
    rf"applying a threshold of {_COMPARISON.pattern} "
    r"\(upper bound of 95% ci of the allele frequency in gnomad\) is equivalent to "
    r"the variant being seen in a single subpopulation and that subpopulation meets "
    r"any of the following: allele count \(ac\) in allele number \(an\)"
    r"(?: <=\d+ in >=[\d,]+)+ gnomad is the preferred database for this calculation, "
    r"but currently only displays the filtering allele frequency \(faf\), which is "
    r"equivalent to a lower bound estimate of the 95% ci, when the upper bound is what is needed"
)


def _population_cutoff(expression, criterion):
    """Extract a required popmax comparison, retaining applicability gates."""
    if len(expression) > 16384 or "gnomad" not in expression:
        return None
    upper = criterion == "PM2"
    grammar = _UPPER_CLAUSE if upper else _FAF_CLAUSE
    bounds, genes, confidence = set(), set(), set()
    dependency = ad = primary = False
    for clause in re.split(r"(?<!\bvs)\. (?=[a-z])", expression):
        if len(clause) > 1024 or re.search(
            r"\b(?:except|unless|instead|do not|must|only if|override|not applicable|coverage|requires?|separately|but not|alternatively use)\b",
            clause,
        ):
            return None
        match = grammar.fullmatch(clause)
        if match:
            primary = True
            if not upper:
                if match["gene"]:
                    genes.add(match["gene"])
                if match["confidence"]:
                    confidence.add(match["confidence"])
        elif upper and (match := _UPPER_TABLE.fullmatch(clause)):
            pass
        elif not upper and (
            match := re.fullmatch(
                rf"if the faf is {_COMPARISON.pattern}, this rule can be applied",
                clause,
            )
        ):
            pass
        elif not upper and clause == "set confidence to 0.95 (95%)":
            confidence.add("95")
            continue
        elif (
            criterion == "BS1"
            and clause == "see ba1 for additional specifications that also apply to bs1"
        ):
            dependency = True
            continue
        elif re.fullmatch(
            r"the threshold is applicable when assessing variants in the context of autosomal dominant [a-z-]+",
            clause,
        ):
            ad = True
            continue
        elif upper and re.fullmatch(
            r"alternatively, this is equivalent to the variant not being observed more than once "
            r"\(<=1 allele\) in gnomad v\.[\d.]+ in one of the non-founder populations "
            r"\(e\.g\., absence required from the other and ashkenazi jewish subpopulations\)",
            clause,
        ):
            continue
        elif (
            _CONTEXT.fullmatch(clause)
            or _APPLICATION.fullmatch(clause)
            or clause
            in {
                "disease-specific",
                "gene-specific",
                "disease-specific,gene-specific",
                "gnomad is the preferred database for this calculation",
            }
            or (
                criterion == "BS1"
                and clause
                == "criterion bs1 may only be used as standalone evidence to classify a variant as likely benign in the absence of conflicting data"
            )
        ):
            continue
        else:
            return None
        bounds.add((match["op"], _comparison_value(match)))
    if not primary or len(bounds) != 1 or len(genes) > 1 or len(confidence) > 1:
        return None
    op, cutoff = bounds.pop()
    if op not in (("<", "<=") if upper else (">", ">=")):
        return None
    if not upper and not confidence and not dependency:
        return None
    return dict(
        interpreter="necessary_population_cutoff",
        comparator=op,
        threshold=float(cutoff),
        threshold_exact=str(cutoff),
        measure="af_upper95" if upper else "faf" + next(iter(confidence), ""),
        metric_scope="grpmax",
        required_gene=next(iter(genes), None),
        requires_ad=ad,
        inherits_ba1=dependency,
        resolution_status="resolved",
        evaluation_scope="exclusion_only",
    )


def _simple_frequency_expression(expression):
    """Normalize explicit definitions without conflating independent measures."""
    # Preserve every clause. Repeated sentences must agree, and a second
    # condition, exception or unsupported qualifier still fails closed.
    if len(expression) > 16384:
        return expression
    sentences = set(expression.split(". "))
    if len(sentences) == 1:
        expression = sentences.pop()
    if len(expression) > 1024:
        return expression
    definition = re.fullmatch(
        rf"(?:allele frequency|af) (?:is )?(?P<comparison>{_COMPARISON.pattern}) "
        r"(?:based on|using|as measured by) (?:the )?"
        r"(?:filtering allele frequency \((?P<long>faf95|faf99)\)|(?P<short>faf95|faf99)) "
        r"(?P<binding>in gnomad v[\d.]+ (?:exomes?|genomes?|joint)(?: (?:popmax|grpmax))?)",
        expression,
    )
    if definition:
        measure = definition["long"] or definition["short"]
        return f"{measure} {definition['comparison']} {definition['binding']}"
    return re.sub(
        r"\b(af|allele frequency|faf95|faf99) is (?=[<>])", r"\1 ", expression
    )


def parse_frequency_rule(
    criterion: str, strength: str, text: str, source_location: str
) -> Dict[str, Any]:
    """Compile a bounded grammar for simple, fully specified public rules."""
    rule: Dict[str, Any] = {
        "criterion": criterion,
        "strength": strength,
        "source_location": source_location,
        "text": text,
    }
    if criterion not in {"BA1", "BS1", "PM2"}:
        rule["resolution_status"] = "not_applicable"
        return rule

    expression = " ".join(text.casefold().translate(_NORMALIZE).split())
    expression = re.sub(
        r"\*\*([<>]=?\s*" + _FREQUENCY_LITERAL + r")\*\*", r"\1", expression
    )
    expression = _JOINT_CALLSET.sub(" joint ", expression.removesuffix("."))
    expression = " ".join(expression.split())
    exclusion = _FOUNDER_EXCLUSION.search(expression)
    if exclusion:
        expression = expression[: exclusion.start()]
    # A rule that stays unresolved carries the same fields as a parsed one.
    rule.update(
        resolution_status="unresolved",
        threshold=None,
        threshold_exact=None,
        comparator=None,
        upper_threshold=None,
        upper_threshold_exact=None,
        upper_comparator=None,
        measure=None,
        metric_scope="overall",
        callset=None,
        ancestry=None,
        allowed_datasets=[],
        allowed_releases=[],
        reference_genome=None,
        exception=exclusion[1] if exclusion else None,
    )

    if not exclusion and ("based on" in expression or "upper bound" in expression):
        try:
            cutoff = _population_cutoff(expression, criterion)
        except (ArithmeticError, ValueError):
            return rule
        if cutoff:
            rule.update(cutoff)
            return rule

    expression = _simple_frequency_expression(expression)
    # The length bound is applied before the scan, not after it.
    comparisons = (
        list(_COMPARISON.finditer(expression)) if len(expression) <= 1024 else []
    )
    if not 1 <= len(comparisons) <= 2:
        return rule
    lower, *upper = comparisons
    upper = upper[0] if upper else None
    bounds = [None, None]
    try:
        bounds[0] = _comparison_value(lower)
        if upper is not None:
            if (
                expression[lower.end() : upper.start()].strip() != "and"
                or lower["op"] not in (">", ">=")
                or upper["op"] not in ("<", "<=")
            ):
                raise ValueError("unsupported frequency interval")
            bounds[1] = _comparison_value(upper)
            if bounds[0] > bounds[1] or (
                bounds[0] == bounds[1] and (lower["op"], upper["op"]) != (">=", "<=")
            ):
                raise ValueError("empty frequency interval")
        bound_text = (
            expression[: lower.start()] + " " + expression[comparisons[-1].end() :]
        )
        metric, dataset, callset, scope, ancestry = _frequency_terms(bound_text)
    except (ArithmeticError, ValueError):
        return rule
    threshold, upper_threshold = bounds

    metric = metric[0] if metric else ""
    if "faf95" in metric:
        measure = "faf95"
    elif "faf99" in metric:
        measure = "faf99"
    elif metric.startswith(("af", "allele frequency", "minor allele frequency")):
        measure = "af"
    else:
        measure = None
    callset = callset[0].removesuffix("s") if callset else None
    ancestry = ancestry[1] if ancestry else None
    metric_scope = (
        "grpmax"
        if (scope and scope[0] not in ("overall", "global"))
        or (scope is None and measure in {"faf95", "faf99"})
        else "overall"
    )
    allowed_datasets = []
    allowed_releases = []
    release = dataset["release"] if dataset else None
    if release:
        major = release.split(".", 1)[0]
        dataset_id = {"2": "gnomad_r2_1", "3": "gnomad_r3", "4": "gnomad_r4"}.get(major)
        if dataset_id is not None:
            allowed_datasets = [dataset_id]
            allowed_releases = [release]
    elif dataset:
        allowed_datasets = ["exac"]
        allowed_releases = ["1.0"]
    reference_genome = None
    if allowed_datasets:
        reference_genome = (
            "GRCh37" if allowed_datasets[0] in {"gnomad_r2_1", "exac"} else "GRCh38"
        )

    rule.update(
        threshold=float(threshold),
        threshold_exact=str(threshold),
        comparator=lower["op"],
        upper_threshold=float(upper_threshold) if upper_threshold is not None else None,
        upper_threshold_exact=str(upper_threshold)
        if upper_threshold is not None
        else None,
        upper_comparator=upper["op"] if upper is not None else None,
        measure=measure,
        metric_scope=metric_scope,
        callset=callset,
        ancestry=ancestry,
        allowed_datasets=allowed_datasets,
        allowed_releases=allowed_releases,
        reference_genome=reference_genome,
        exception=exclusion[1] if exclusion else None,
    )
    # A pooled AF cannot substitute for an ancestry or max-population AF.
    # The stored gnomAD FAF fields carry population maxima only.
    supported_metric = (
        measure == "af" and metric_scope == "overall" and ancestry is None
    ) or (measure in {"faf95", "faf99"} and metric_scope == "grpmax")
    if supported_metric and allowed_releases and callset:
        rule["resolution_status"] = "resolved"
    return rule


def _observed_frequency(
    rule: Dict[str, Any], observation: Dict[str, Any]
) -> tuple[Optional[Fraction], str]:
    measure = rule["measure"]
    if measure in {"faf95", "faf99"}:
        faf = observation.get(measure)
        if not isinstance(faf, dict):
            return None, "measure_missing"
        if rule.get("ancestry") and faf.get("popmax_population") != rule["ancestry"]:
            return None, "required_ancestry_missing"
        reported = faf.get("popmax")
    else:
        reported = observation.get("af")

    if reported is not None and (
        type(reported) not in {int, float} or not 0 <= reported <= 1
    ):
        return None, "invalid_frequency_measure"
    if measure == "af" and any(
        observation.get(key) is not None for key in ("ac", "an")
    ):
        ac, an = observation.get("ac"), observation.get("an")
        if type(ac) is not int or type(an) is not int or not 0 <= ac <= an or an == 0:
            return None, "invalid_allele_counts"
        if reported is not None and not math.isclose(reported, ac / an, rel_tol=1e-6):
            return None, "frequency_counts_mismatch"
        return Fraction(ac, an), ""
    return (
        (Fraction(str(reported)), "")
        if reported is not None
        else (None, "measure_missing")
    )


def evaluate_frequency_rule(
    rule: Dict[str, Any], observation: Dict[str, Any]
) -> Dict[str, Any]:
    """Evaluate one observation without substituting another measure or callset."""
    # Specialist rules carry additional conditions. Never reinterpret their
    # metrics (in particular a confidence limit) as an ordinary allele frequency.
    if rule.get("interpreter"):
        return {
            "status": "unresolved",
            "reason": "specialist_rule_required",
            "rule": rule,
        }
    if rule.get("resolution_status") != "resolved":
        return {"status": "unresolved", "rule": rule}
    if observation.get("observation_kind") not in {None, "frequency"}:
        # An allele-number receipt shares this store and id scheme but carries
        # no frequency; even one that claims an `af` is never scored.
        return {
            "status": "unresolved",
            "reason": "observation_kind_mismatch",
            "rule": rule,
        }
    if observation.get("dataset") not in rule["allowed_datasets"]:
        return {
            "status": "unresolved",
            "reason": "dataset_version_mismatch",
            "rule": rule,
        }
    if observation.get("dataset_release") not in rule["allowed_releases"]:
        return {
            "status": "unresolved",
            "reason": "dataset_release_mismatch",
            "rule": rule,
        }
    if observation.get("reference_genome") != rule["reference_genome"]:
        return {"status": "unresolved", "reason": "assembly_mismatch", "rule": rule}
    if observation.get("callset") != rule["callset"]:
        return {
            "status": "evidence_missing",
            "reason": "required_callset_missing",
            "rule": rule,
        }

    if rule.get("exception"):
        if observation.get("founder") is True:
            return {
                "status": "not_met",
                "reason": "founder_variant_excluded",
                "exception": rule["exception"],
                "rule": rule,
            }
        if observation.get("founder") is not False:
            return {
                "status": "unresolved",
                "reason": "founder_status_unknown",
                "exception": rule["exception"],
                "rule": rule,
            }

    value, reason = _observed_frequency(rule, observation)
    if value is None:
        return {"status": "evidence_missing", "reason": reason, "rule": rule}

    threshold = rule["threshold"]
    comparator = rule["comparator"]
    exact = Fraction(rule.get("threshold_exact") or str(threshold))
    passed = _COMPARATORS[comparator](value, exact)
    if rule.get("upper_threshold") is not None:
        upper = Fraction(
            rule.get("upper_threshold_exact") or str(rule["upper_threshold"])
        )
        passed = passed and _COMPARATORS[rule["upper_comparator"]](value, upper)
    return {
        "status": "met" if passed else "not_met",
        "observed_value": float(value),
        "threshold": threshold,
        "comparator": comparator,
        "measure": rule["measure"],
        "metric_scope": rule["metric_scope"],
        "callset": rule["callset"],
        "dataset_release": observation["dataset_release"],
        "reference_genome": observation["reference_genome"],
        "rule": rule,
    }


# --- All-sites allele numbers -------------------------------------------------
#
# A site allele number (AN) is a different kind of fact from a frequency: it
# says how many alleles were callable at a locus in one callset, not how often
# an allele occurs. It lives in the same content-addressed store as the
# frequency observations and uses the same binding keys -- dataset, release,
# assembly, callset, variant -- so a consumer can bind it with the same
# exactness, and it is tagged `observation_kind="allele_number"` so it can never
# be mistaken for a frequency measure.

ALLELE_NUMBER_KIND = "allele_number"

AN_STATUSES = (
    "positive",
    "zero",
    "no_row",
    "unavailable",
    "mismatch",
    "transport_error",
    "source_error",
)

ALTERNATE_STATUSES = (
    "observed",
    "ac_zero",
    "absent_from_callset",
    "not_found",
    "not_requested",
    "unavailable",
    "mismatch",
    "transport_error",
)

_VERIFIED_ABSENCES = frozenset({"ac_zero", "absent_from_callset", "not_found"})


def classify_allele_number(
    an_status: str, alternate_status: str, allele_specific: bool = True
) -> str:
    """One word for a callset's site AN plus, when known, the allele's presence.

    ``covered_no_alternate`` is reserved for the case that earns it: a
    single-nucleotide allele at a locus with a verified positive AN where the
    allele is verified absent from that callset. A rate limit, a mismatch, an
    unknown source or an indel (whose detectability the per-base AN cannot
    show) all stop at ``verified_positive_an``, so none can be read as a
    verified absence.
    """
    if an_status != "positive":
        return {"zero": "zero_denominator"}.get(an_status, an_status)
    if alternate_status == "observed":
        return "alternate_observed"
    if allele_specific and alternate_status in _VERIFIED_ABSENCES:
        return "covered_no_alternate"
    return "verified_positive_an"


def build_allele_number_observation(
    *,
    locus: str,
    chrom: str,
    pos: int,
    dataset: str,
    dataset_release: str,
    reference_genome: str,
    callset: str,
    an: Optional[int],
    an_status: str,
    alternate_status: str,
    alternate_ac: Optional[int] = None,
    alternate_an: Optional[int] = None,
    variant_id: Optional[str] = None,
    detectability: Optional[Dict[str, Any]] = None,
    source: Optional[Dict[str, Any]] = None,
    row: Optional[Dict[str, Any]] = None,
    semantic_note: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the receipt for one callset's site allele number.

    Only deterministic facts go in: the lookup time is reported on the response,
    never here, because the id is the content hash and the same observation must
    resolve to the same id on every lookup. ``observation_id`` is assigned by
    :func:`store_frequency_observation`.
    """
    if an_status not in AN_STATUSES or alternate_status not in ALTERNATE_STATUSES:
        raise ValueError("unknown allele-number status")
    allele_specific = bool((detectability or {}).get("allele_specific"))
    return {
        "observation_kind": ALLELE_NUMBER_KIND,
        "variant_id": variant_id,
        "locus": locus,
        "chrom": chrom,
        "pos": pos,
        "dataset": dataset,
        "dataset_release": dataset_release,
        "reference_genome": reference_genome,
        "callset": callset,
        "an": an,
        "an_status": an_status,
        "alternate_status": alternate_status,
        "alternate_ac": alternate_ac,
        "alternate_an": alternate_an,
        "status": classify_allele_number(an_status, alternate_status, allele_specific),
        "detectability": detectability,
        "source": source,
        "row": row,
        "semantic_note": semantic_note,
    }


def evaluate_allele_number_observation(
    expectation: Dict[str, Any], observation: Dict[str, Any]
) -> Dict[str, Any]:
    """Bind a stored allele-number receipt to what the caller expects, exactly.

    Dataset, release, assembly and callset must equal the expectation; a
    variant id or locus, when expected, must equal it too. Nothing is filled
    from another callset or release, and a receipt of another kind is refused.
    """
    observation_id = observation.get("observation_id")
    if observation.get("observation_kind") != ALLELE_NUMBER_KIND:
        return {
            "status": "mismatch",
            "reason": "observation_kind_mismatch",
            "observation_id": observation_id,
        }
    exact = (
        ("dataset", "dataset_version_mismatch"),
        ("dataset_release", "dataset_release_mismatch"),
        ("reference_genome", "assembly_mismatch"),
        ("callset", "callset_mismatch"),
    )
    for key, reason in exact:
        if expectation.get(key) != observation.get(key):
            return {
                "status": "mismatch",
                "reason": reason,
                "expected": expectation.get(key),
                "found": observation.get(key),
                "observation_id": observation_id,
            }
    for key, reason in (
        ("variant_id", "variant_mismatch"),
        ("locus", "locus_mismatch"),
    ):
        if expectation.get(key) is not None and expectation.get(key) != observation.get(
            key
        ):
            return {
                "status": "mismatch",
                "reason": reason,
                "expected": expectation.get(key),
                "found": observation.get(key),
                "observation_id": observation_id,
            }
    return {
        "status": "verified",
        "observation_id": observation_id,
        "callset": observation.get("callset"),
        "an": observation.get("an"),
        "an_status": observation.get("an_status"),
        "alternate_status": observation.get("alternate_status"),
        "allele_number_status": observation.get("status"),
        "detectability": observation.get("detectability"),
    }
