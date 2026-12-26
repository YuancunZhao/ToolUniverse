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
from typing import Any, Dict, List, Optional, Tuple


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
# "1:10,000" is one ratio; the colon may not be preceded by a space, so a
# label such as "gnomAD v4.1 joint: AF" never opens a ratio.
_RATIO = rf"{_COUNT}:{_COUNT}"
# "3x10 -4", "5.0 x 10^-4": a superscript exponent arrives as "10 -4".
_SCI = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)\s*[x*]\s*10\s*\^?\s*[-+]?\s*[0-9]+"
_DECIMAL = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:e[+-]?[0-9]+)?"
_FREQUENCY_LITERAL = rf"(?:{_FRACTION}|{_RATIO}|{_SCI}(?:\s*%)?|{_DECIMAL}(?:\s*%)?)"
_FREQUENCY_LITERAL = rf"(?:{_FREQUENCY_LITERAL})(?![\w%/+-]|\.[\w.]|,[0-9])"
# One bound may be written more than once beside itself: "(0.001%)",
# "(≥ 0.01% or 0.0001)". Every display must say the same value.
_DISPLAYS = (
    rf"(?:\s*(?:or|and|=|,)\s*)?(?:<=|>=|<|>)?\s*{_FREQUENCY_LITERAL}"
    rf"(?:\s*(?:or|,|and|=)\s*(?:<=|>=|<|>)?\s*{_FREQUENCY_LITERAL})*"
)
_COMPARISON = re.compile(
    rf"(?P<op><=|>=|<|>)\s*(?P<value>{_FREQUENCY_LITERAL})"
    rf"(?:\s*\(\s*(?P<alias>{_DISPLAYS})\s*\))?"
)
_SCI_VALUE = re.compile(
    r"^(?P<mantissa>[0-9]+(?:\.[0-9]+)?|\.[0-9]+)\s*[x*]\s*10\s*\^?\s*"
    r"(?P<sign>[-+])?\s*(?P<exponent>[0-9]+)$"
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
    {
        "≤": "<=",
        "≥": ">=",
        "＜": "<",
        "＞": ">",
        "−": "-",
        "％": "%",
        "×": "x",
        "⁻": "-",
        "⁺": "+",
        "⁰": "0",
        "¹": "1",
        "²": "2",
        "³": "3",
        "⁴": "4",
        "⁵": "5",
        "⁶": "6",
        "⁷": "7",
        "⁸": "8",
        "⁹": "9",
    }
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
    flat = text.replace(",", "")
    percent = flat.endswith("%")
    flat = flat.removesuffix("%")
    power = _SCI_VALUE.fullmatch(flat)
    if power:
        exponent = int(power["exponent"])
        if exponent > 400:
            raise ValueError("unsupported frequency magnitude")
        value = Fraction(Decimal(power["mantissa"])) * Fraction(10) ** (
            -exponent if power["sign"] == "-" else exponent
        )
    elif ":" in flat:
        numerator, denominator = flat.split(":", 1)
        value = Fraction(int(numerator), int(denominator))
    else:
        pieces = re.split(r"\s*/\s*|\s+out\s+of\s+|\s+in\s+", flat)
        if len(pieces) == 2:
            value = Fraction(int(pieces[0]), int(pieces[1]))
        else:
            decimal = Decimal(flat.strip())
            if not decimal.is_finite() or abs(decimal.adjusted()) > 324:
                raise ValueError("unsupported frequency magnitude")
            value = Fraction(decimal)
    if percent:
        value /= 100
    if not 0 <= value <= 1 or (value != 0 and float(value) == 0.0):
        raise ValueError("frequency must be representable between zero and one")
    return value


def _comparison_value(match: re.Match) -> Fraction:
    value = _ratio_literal(match["value"])
    if match["alias"] and any(
        op != match["op"] for op in re.findall(r"[<>]=?", match["alias"])
    ):
        raise ValueError("frequency comparators disagree")
    if match["alias"] is not None and any(
        _ratio_literal(display) != value
        for display in re.findall(_FREQUENCY_LITERAL, match["alias"])
    ):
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
    # Registry modification labels are metadata. Keep all actual qualifiers.
    expression = re.sub(r" (?:gene-specific|disease-specific|no change)$", "", expression)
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


# --- Descriptive grammar ------------------------------------------------------
#
# ``parse_frequency_rule`` answers one question about a public rule: can it run
# exactly as written? For nearly every Released BA1/BS1/PM2 rule the answer is
# no -- the page names no exact release or callset, reads a FAF without its
# confidence, or attaches conditions no observation can settle -- and until now
# "unresolved, every field empty" was all a caller could learn.
# ``describe_frequency_rule`` answers the next question: what does the rule
# state, exactly, and what keeps it from running?
#
# It describes; it never decides. A description carries no resolution status of
# its own and is never read by the evaluator. Three rules hold throughout:
#
# * Nothing is supplied. A measure without its confidence stays without one, a
#   release is reported as written ("4.1.0" is not "4.1"), "most recent
#   version" is unbounded, and "either exomes or genomes" is an alternative.
# * Nothing is chosen. Every own threshold is reported in order; two bounds
#   that are not one closed range are ``multiple_thresholds``. A comparison
#   attached to another criterion's name is reported beside, never as this
#   rule's threshold. A bare literal gets no comparator.
# * Nothing unread is assumed. The rule is cut into sentences and a sentence
#   is read only when every word is consumed by the closed vocabulary below;
#   anything else is returned verbatim under ``unparsed``.
#
# The vocabulary recognises forms, never identities: there is no branch on a
# specification, gene, version or hash.

DESCRIPTOR_VERSION = 1
_DES_CRITERIA = frozenset({"BA1", "BS1", "PM2"})
_DES_MAX_TEXT = 16384
_DES_MAX_SENTENCE = 1500

_DES_TRANSLATE = str.maketrans(
    {
        "\u2013": "-",
        "\u2014": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u00a0": " ",
        "\u2009": " ",
        "\u202f": " ",
    }
)

# Sentence ends, read before casefolding so that capitals can tell a new
# sentence from a footnote marker the registry renders as a bare digit.
_SENTENCE_CUT = re.compile(
    r"[.!?;]\s+|[.!?;](?=\d{1,2}(?:\s+\d{1,2})*\s+[A-Z])"
    r"|(?<=[0-9%)\]])\s+(?=\d{1,2}(?:\s+\d{1,2})*\s+[A-Z][a-z(\u201c\"])"
    r"|(?<=%)\s+(?=[A-Z][a-z])"
)
# A sentence that follows a closing bracket without a full stop: "(v2.1.1)
# GnomAD Popmax ...". A bracket that opens with a number is a display of the
# bound before it, and what follows is the same statement: "(0.000156%)
# GroupMax Filtering Allele Frequency".
_AFTER_BRACKET = re.compile(r"\([^()]{1,80}\)\s+(?=[A-Z][a-z])")
# A statement that follows another without a full stop, as the registry
# renders joined blocks: "... for disorder Met for GrpMax ...", "... in gnomAD
# Use the ethnic population ...". Dataset, scope and measure names are not
# starters -- nor is "Allele", which begins "Allele Frequency": "in gnomAD
# v4.1.0" and "Filtering Allele Frequency" are the middle of a statement,
# and a measure after an article is too: "The MAF in gnomAD is absent".
_STATEMENT_START = re.compile(
    r"(?<=[a-z]) (?:Met|Use|Used|Absent|Absence|Variants?|Any|Common|Rare|Low)\b"
    # "Not Applicable" is the template's value, not a statement.
    r"|(?<=[a-z)])(?<!Not)(?<!not) Applicable\b"
    # "... cutoff for PM2_Supporting PM2_Supporting may be applied if ..."
    r"|(?<=[a-z]) (?=(?:PVS1|PS[1-4]|PM[1-6]|PP[1-5]|BA1|BS[1-4]|BP[1-7])(?:_[A-Za-z]+)?"
    r"\s+(?:may|can|should|must|will)\b)"
    r"|(?<=[a-z]) Exception:"
    r"|(?<=[a-z]) Unless\b"
)
_ABBREVIATED = re.compile(
    r"(?:\bvs|\be\.g|\bi\.e|\bal|\bv|\bver|\bno|\bfig|\bapprox|\bca|\bcf|\bet|"
    r"\bspp|\bdr|\bmr|\bms|\bst|\bincl)\Z\.?",
    re.IGNORECASE,
)
# A rationale clause glued to a statement without a full stop.
_FRACTURE = re.compile(
    r"\s+-\s+(?=[A-Za-z(\u201c\"])|,\s+(?=which\b)|,\s+(?=because\b)|"
    r"\s+(?=which\s+is\b)|\s+(?=because\b)",
    re.IGNORECASE,
)
_FOOTNOTE = re.compile(r"^\d{1,2}(?:\s*,\s*\d{1,2})*\s+(?=[A-Z])")
# The same marker glued to the end of a statement: "(0.02%) -4". Not "8x10 -4":
# a scientific notation ends the same way.
_TRAILING_MARK = re.compile(r"(?<!10)\s+[-\u2013\u2014]\s*\d{1,2}\s*$")
# A point value the template shows after the rule's last words: "... at the
# time of curation 1 Disease-specific". Read only after a template value was
# cut from the end, and never after a word a number could belong to.
_TRAILING_VALUE = re.compile(r"\s+\d{1,2}\s*$")
_NOT_A_VALUE_AFTER = frozenset(
    "of at least than or and to by in from with is are be >= <= > < x".split()
)
# How a threshold was derived, joined to it without a full stop: "... >0.00400
# Maximum credible population allele frequency threshold determined using ...".
_RATIONALE_START = re.compile(
    r"(?<=[0-9%)\]])\s+(?=(?:The\s+)?Maximum\s+credible\b)"
    # The calculator's parameters, each with its label: "Prevalence: 1:5,000"
    # "Allelic heterogeneity: 1" "Penetrance: 50% gnomAD popmax ... >0.00721"
    r"|(?<=[0-9a-z%)\]])\s+(?=[A-Z][a-z]+(?:\s+heterogeneity)?:\s)"
    r"|\s+OR\s+(?=[A-Z])"
    r"|(?<=\))\s+(?=The\s+[0-9]+(?:\.[0-9]+)?%?\s+(?:cutoff|threshold)\s+is\s+based\s+on\b)"
    # "(version # ...) BA1 minor allele frequency cut-off calculated using ..."
    r"|(?<=\))\s+(?=(?:PVS1|PS[1-4]|PM[1-6]|PP[1-5]|BA1|BS[1-4]|BP[1-7])\b)"
    # "<0.02%, 0.0002 an order of magnitude below the BS1 threshold"
    r"|\s+(?=an order of magnitude\b)"
)

# Values the registry template shows under "Modification Type", and the point
# values and footnote markers it renders as bare digits. They are the
# template's words, not the specification's, and sit at either end of a rule.
_REGISTRY_RUN = (
    r"(?:not applicable|disease specific|gene specific|strength|clarification|"
    r"general recommendation|other|none)"
)
_REGISTRY_SEP = r"(?:\s*[,/]?\s*)"
_REGISTRY_ONLY = re.compile(
    rf"^(?:{_REGISTRY_RUN}|-?\d{{1,3}})(?:{_REGISTRY_SEP}(?:{_REGISTRY_RUN}|-?\d{{1,3}}))*$"
)
_REGISTRY_TAIL = re.compile(rf"\s+{_REGISTRY_RUN}(?:{_REGISTRY_SEP}{_REGISTRY_RUN})*\s*\Z")
_REGISTRY_HEAD = re.compile(r"^(?:none|other)(?:\s*[,/]?\s*(?:none|other|-?\d{1,3}))*\s+(?=\S)")
# The same two on the text as written, where the template writes "Disease-specific"
# and starts a value with a capital. The sentence is reported without the value.
_REGISTRY_RUN_RAW = _REGISTRY_RUN.replace(" specific", "[-\\s]+specific")
_REGISTRY_TAIL_RAW = re.compile(
    rf"\s+(?=[A-Z]){_REGISTRY_RUN_RAW}(?:{_REGISTRY_SEP}{_REGISTRY_RUN_RAW})*\s*\Z", re.IGNORECASE
)
_REGISTRY_HEAD_RAW = re.compile(
    r"^(?:none|other)(?:\s*[,/]?\s*(?:none|other|-?\d{1,3}))*\s+(?=\S)", re.IGNORECASE
)
_LABEL = re.compile(r"^(?=[a-z0-9 _-]*[a-z])(?P<label>[a-z0-9][a-z0-9 _-]{0,39}):\s*")
# "gnomAD v4.1 joint: AF ..." names a dataset, not a heading.
_LABEL_DATA = re.compile(
    r"\b(?:gnomad|exac|af|maf|faf|faf95|faf99|grpmax|popmax|joint|exome|exomes|genome|genomes|"
    r"frequency|frequencies)\b"
)
_REGISTRY_DIGITS = re.compile(r"^-?\d{1,3}(?:\s*[,/]?\s*-?\d{1,3})*$")

_LIT = _FREQUENCY_LITERAL
# The same spellings without the trailing guard, so "0.01-0.1%" can be a range.
_LIT_RAW = rf"(?:{_FRACTION}|{_RATIO}|{_SCI}(?:\s*%)?|{_DECIMAL}(?:\s*%)?)"
_NWORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15,
    "twenty": 20, "thirty": 30, "fifty": 50, "hundred": 100, "thousand": 1000,
}  # fmt: skip
_NWORD_RE = "(?:" + "|".join(_NWORDS) + ")"
_GE = (
    r"(?:>=|greater than or equal to|more than or equal to|greater or equal(?: to)?|"
    r"equal to or greater than|equal to or above|at least|no less than|at or above)"
)
_GT = r"(?:>|greater than|more than|above|exceeding|exceeds|exceed|beyond|higher than|larger than)"
_LE = (
    r"(?:<=|less than or equal to|equal to or less than|at most|no more than|"
    r"no greater than|up to|at or below)"
)
_LT = r"(?:<|less than|below|under|fewer than|lower than)"
_UNIT = (
    r"alleles?(?:\s+counts?)?|observations?|individuals?|people|carriers?|"
    "homozygotes?|hemizygotes?|heterozygotes?|zygotes?|persons?|subjects?|x"
)
_AN_UNITS = frozenset({"alleles", "allele", "allele count", "allele counts"})
_AC_UNITS = frozenset(
    {
        "observations",
        "observation",
        "carriers",
        "carrier",
        "homozygotes",
        "homozygote",
        "hemizygotes",
        "hemizygote",
        "heterozygotes",
        "heterozygote",
        "zygotes",
        "zygote",
    }
)
_ALTERNATE_CONTEXT = re.compile(r"(?:present|observed|seen)\s+in\s*\Z|total\s*\Z")
_ALTERNATE_AFTER = re.compile(r"\s+(?:variant\s+)?alleles?\s+(?:present|observed|seen|in\s+total)\b|\s+in\s+total\b")
_TESTED_AFTER = re.compile(r"\s+(?:tested|assessed|studied|screened|examined)\b")
_DEPTH_CONTEXT = re.compile(r"(?:read\s+)?depth\s*(?:of|at|around|is|was|<|<=|>|>=)?\s*\Z")

# Comparators written as words are read here only. ``_COMPARISON`` keeps its
# symbols: that is the grammar the evaluator binds, and it does not move.
_WORD_FRACTION = rf"(?:{_NWORD_RE}|[0-9]+)\s+out\s+of\s+{_COUNT}"
_CMP_TOKEN = re.compile(
    rf"(?P<op>(?:{_GE})|(?:{_GT})|(?:{_LE})|(?:{_LT}))(?![a-z])\s*(?:(?:the|a|an|of)\s+)?"
    rf"(?P<value>{_LIT}|(?P<out_of>{_WORD_FRACTION})|(?P<word>{_NWORD_RE}))(?!\w)"
    rf"(?P<displays>\s*\(\s*(?:{_DISPLAYS})\s*\))?"
    rf"(?:\s*\(\s*(?P<sex>female|male)\s*\))?"
    rf"(?:\s+(?P<adj>observed|variant|tested|studied|total))?"
    rf"(?:\s+(?P<unit>{_UNIT}))?(?![a-z])"
)
_BARE_TOKEN = re.compile(rf"(?P<value>{_LIT})(?!\w)(?P<displays>\s*\(\s*(?:{_DISPLAYS})\s*\))?")
_RANGE_TOKEN = re.compile(
    rf"(?:between\s+(?P<a>{_LIT})(?!\w)(?P<da>\s*\(\s*(?:{_DISPLAYS})\s*\))?"
    rf"\s+(?:and|to|or)\s+(?P<b>{_LIT})(?!\w)(?P<db>\s*\(\s*(?:{_DISPLAYS})\s*\))?"
    rf"|(?P<c>{_LIT_RAW})\s*-\s*(?P<d>{_LIT_RAW}))(?P<percent>\s*%)?"
    rf"(?P<displays>\s*\(\s*(?:(?:{_DISPLAYS})|{_LIT}\s*-\s*{_LIT})\s*\))?"
)
_POSTFIX_TOKEN = re.compile(r"(?:(?:or|and)\s+)?(?P<post>above|higher|greater|more|less|lower|fewer|below)(?![a-z])")
_POSTFIX_OPS = {
    "above": ">=",
    "higher": ">=",
    "greater": ">=",
    "more": ">=",
    "less": "<=",
    "lower": "<=",
    "fewer": "<=",
    "below": "<=",
}
_COUNT_PHRASE = re.compile(
    rf"(?:(?:a|the)\s+)?(?:minimum(?:\s+number)?|min)\s+of\s+(?P<value>[0-9]+|{_NWORD_RE})(?!\w)"
    rf"(?:\s+(?:observed|variant|tested|studied))?(?:\s+(?P<unit>{_UNIT}))?(?![a-z])"
)
# A whole number on its own: "20 x coverage", "5 alleles". Never a frequency.
_COUNT_BARE = re.compile(
    rf"(?P<value>[0-9]+)(?![0-9A-Za-z_.%:/-])"
    rf"(?:\s+(?P<adj>observed|variant|tested|studied|total))?(?:\s+(?P<unit>{_UNIT}))?(?![a-z])"
)
_ALLOWANCE_TOKEN = re.compile(
    r"(?:one or fewer alleles?|(?:one|1)\s+(?:alleles?|observations?)\s+(?:is\s+)?allowed)"
)
_FAF_NAME = (
    r"(?:filtering allele frequenc(?:y|ies)|filtering allele freq|filter allele frequenc(?:y|ies)|"
    r"filtering af|filter af)"
)
_AF_NAME = r"(?:allele frequenc(?:y|ies)|allele freq)"
_MEASURE_FAF = re.compile(
    rf"(?P<measure>{_FAF_NAME}|faf)(?:\s*\(\s*faf\s*(?P<c>95|99)?\s*\))?(?![a-z0-9])"
)
_MEASURE_FAF_CONF = re.compile(r"faf(?P<c>95|99)(?![a-z])")
_MEASURE_AF_MAX = re.compile(
    rf"(?P<max>highest|maximum)\s+(?:(?:population|variant)\s+)?(?:minor\s+)?"
    rf"(?P<name>{_FAF_NAME}|{_AF_NAME}|maf)(?![a-z])"
    r"|\bhmaf\b"
)
_MEASURE_AF_TOTAL = re.compile(rf"total\s+(?:minor\s+)?{_AF_NAME}(?![a-z])")
_MEASURE_AF = re.compile(rf"(?:variant\s+)?(?:minor\s+)?(?:{_AF_NAME}|maf|af|frequencies|frequency)(?![a-z])")
_CREDIBLE = re.compile(
    r"(?:maximum |max )credible\s+(?:population\s+|genetic ancestry group\s+)?"
    r"(?:allele\s+frequenc(?:y|ies)|af)(?:\s+threshold)?(?![a-z])"
)
_BOUND_LOWER = re.compile(
    r"(?:the\s+)?lower bound of the (?P<c1>95|99)%(?:\s+confidence interval|\s*ci)?"
    r"(?:\s*,\s*lower bound)?"
    r"|lower bound (?P<c2>95|99)(?:%ile|%)?"
    r"|(?P<c5>95|99)%\s+confidence interval\s*,\s*\s*lower bound"
)
_BOUND_UPPER = re.compile(
    r"(?:the\s+)?upper bound of the (?P<c3>95|99)%(?:\s+confidence interval|\s*ci)?"
    r"(?:\s*,\s*upper bound)?(?![a-z])"
)
_CI = re.compile(r"(?P<c4>[0-9]+(?:\.[0-9]+)?)\s*%\s*ci\b")

_SCOPES = (
    ("grpmax", re.compile(r"(?:total\s+)?(?:grpmax|grp max|groupmax|group max|popmax|pop max|population max)(?![a-z])")),
    ("subpopulation_max", re.compile(
        r"(?:the\s+|an\s+)?(?:ethnic\s+|genetic ancestry\s+|ancestry matched\s+|ancestry\s+)?"
        r"(?:sub\s*population|population|genetic ancestry group)\s+with\s+the\s+highest\s+"
        r"(?:variant\s+|allele\s+)*frequenc(?:y|ies)(?:\s*\(\s*popmax\s*\))?(?![a-z])"
    )),
    ("continental_population", re.compile(
        r"(?:(?:any|any given|any single|each|one of the|the|all|five|5|in any|in one of the|among the)\s+)?"
        r"(?:validated\s+)?(?:general\s+)?(?:(?:five|5)\s+)?(?:major\s+)?continental\s+"
        r"(?:sub\s*populations?|populations?(?:\s+datasets?)?|ancestry groups?)(?![a-z])"
    )),
    ("all_populations", re.compile(
        r"(?:(?:in|across|among)\s+)?all\s+(?:(?:continental|gnomad|major continental|five major continental)\s+)?populations?(?![a-z])"
    )),
    ("subpopulation", re.compile(
        r"(?:(?:any|any single|each|one|a|the|in any|across all|all)\s+)?sub\s*populations?(?![a-z])"
    )),
    ("ancestry_group", re.compile(
        r"(?:(?:any|any single|each|one|a|the|in any|single)\s+)?(?:genetic\s+)?ancestry groups?(?![a-z])"
    )),
    ("population", re.compile(
        r"(?:(?:a|any|the|each|one|in a|in any|across)\s+)?(?:studied\s+|general\s+|validated\s+)?"
        r"populations?(?!\s+(?:databases?|datasets?|samples?)\b|[a-z])"
    )),
    ("overall", re.compile(r"overall|global")),
)
# What the evaluator can bind: a FAF at its population maximum, a pooled AF.
_SUPPORTED_SCOPE = {
    "faf": frozenset({"grpmax", "subpopulation_max"}),
    "af": frozenset({"overall"}),
}
_EVALUATOR_DATASETS = frozenset({"gnomad", "exac"})

# Tried before the numeric tokens: "1000 Genomes" begins with a number.
_DATASET_1000G = re.compile(r"1000\s*g(?:enomes(?:\s+project)?)?(?![a-z])")
_DATASETS = (
    ("gnomad", "unbounded", re.compile(
        r"(?:(?:the\s+)?(?:most\s+)?(?:recent|current|up to date|latest|newest)(?:\s+most\s+comprehensive)?"
        r"\s+(?:version\s+of\s+(?:the\s+)?)?gnomad(?:\s+population database)?(?:\s+version)?"
        r"(?:\s+available at the time of curation)?"
        r"|(?:the\s+)?(?:current|most recent|latest|most up to date)\s+(?:gnomad\s+)?version)(?![a-z])"
    )),
    ("exac", None, re.compile(r"exome aggregation consortium|exac(?![a-z])")),
    ("esp", None, re.compile(r"exome sequencing project|\besp\b")),
    ("1000g", None, _DATASET_1000G),
    ("gnomad", None, re.compile(r"genome aggregation database|gnomad(?![a-z])")),
    ("other", None, re.compile(
        r"togo ?var|uk biobank|\bukbb\b|database of genomic variants|\bdgv\b|gnomad svs|gnomad cnvs|gnomad sv(?![a-z])"
    )),
    ("sequenced_population", None, re.compile(r"another large sequenced population")),
    ("population_database", None, re.compile(
        r"(?:(?:another|other|any|a|an|the|large|major|validated|general|sequenced|non founder|outbred|"
        r"independent|bottlenecked|bottle necked|ethnically matched|ethnic matched|ancestry matched|cohort|"
        r"most comprehensive|earlier|early)\s+)*(?:population|control|sequenced)\s+"
        r"(?:databases?|datasets?|samples?)(?![a-z])"
    )),
    ("controls", None, re.compile(r"controls?(?![a-z])")),
)
# A version belongs to the dataset it follows: "gnomAD v4.1.0", "gnomAD (v2.1.1)",
# "gnomAD (based on gnomAD v4 release)", "gnomAD (e.g. v.4.1.1 on GRCh38)".
_RELEASE_AFTER = (
    ("release", re.compile(
        r"\s*\(\s*(?:based on\s+)?(?:gnomad\s+)?v(?:er(?:sion)?)?\.?\s*(?P<r>[0-9]+(?:\.[0-9]+)*)(?:\s+release)?\s*\)"
    )),
    ("release_example", re.compile(r"\s*\(\s*e\.?\s*g\.?,?\s*v\.?\s*(?P<r>[0-9]+(?:\.[0-9]+)*)\s+on\s+grch38\s*\)")),
    ("release", re.compile(r"\s*\(\s*v(?:er(?:sion)?)?\.?\s*(?P<r>[0-9]+(?:\.[0-9]+)*)\s*\)")),
    ("release", re.compile(r"\s+v(?:er(?:sion)?)?\.?\s*(?P<r>[0-9]+(?:\.[0-9]+)*)(?![\w.])(?:\s+release)?")),
    ("release", re.compile(r"\s+(?P<r>[0-9]+\.[0-9]+(?:\.[0-9]+)*)(?![\w.])")),
)
_RELEASE_MORE = re.compile(r"(?:(?:or|and|to)\s+)?v\.?[0-9]+(?:\.[0-9]+)*(?![\w.])")

_CALLSETS = (
    ("exome_only_subset", re.compile(r"exome only subset")),
    ("exome_or_genome", re.compile(
        r"(?:considering\s+)?exomes?\s+(?:and|or)\s+genomes?(?:\s+data)?(?:\s+separately)?(?![a-z])"
        r"|either\s+exomes?\s+or\s+genomes?(?![a-z])"
    )),
    ("combined", re.compile(r"combined(?:\s+frequenc(?:y|ies))?(?![a-z])")),
    ("exome", re.compile(r"exomes?(?![a-z])")),
    ("genome", re.compile(r"genomes?(?![a-z])")),
    ("joint", re.compile(r"joint(?![a-z])")),
)

_CODE = (
    r"(?P<code>pvs1|ps[1-4]|pm[1-6]|pp[1-5]|ba1|bs[1-4]|bp[1-7])"
    r"(?:_(?P<tier>very strong|supporting|moderate|strong|p|m|s|v))?(?![a-z0-9])"
)
# Every marker is a condition the evaluator cannot settle. They are tried
# longest first, and before the negation words several of them begin with.
_MARKERS = (
    ("founder_exclusion", re.compile(
        r"(?:well established pathogenic founder variants|founder pathogenic variants?|pathogenic founder variants?|"
        r"pathogenic founder mutations?|founder variants?|founder effects?|founder mutations?|founder)(?![a-z])"
    )),
    ("population_restriction", re.compile(
        r"(?:non founder populations?|non founder|non bottleneck(?:ed)?(?: populations?)?|"
        r"outbred populations?|bottlenecked populations?|"
        r"bottle necked populations?|bottleneck|ethnically matched|ethnic matched|ancestry matched|"
        r"independent populations?|population specific|subpopulation specific)(?![a-z])"
    )),
    ("population_restriction", re.compile(
        r"(?:european finnish|ashkenazi jewish|finnish|ashkenazi|amish|middle eastern|remaining individuals|"
        r"remaining|other populations?|non continental populations?)(?![a-z])"
    )),
    ("variant_exception_list", re.compile(
        r"(?:exclusion variants?|exclusion list|exceptions? list|benign frequency exceptions|"
        r"not applicable to|does not apply to|do not apply to|excluded|exclude|excluding|exempt|"
        r"exceptions?)(?![a-z])"
    )),
    # "Appendix 4", "Supplemental Table 3": the number names the reference.
    ("external_reference", re.compile(
        r"(?:appendix|supplement(?:al|ary)?(?:\s+(?:file|table|information|data))?|supplementary information|"
        r"see table|table)(?:\s+\d+)?(?![a-z])"
    )),
    ("population_restriction", re.compile(
        r"\(\s*(?:in\s+)?(?:one of the\s+)?(?:(?:five|5)\s+)?(?:major\s+)?continental\s+"
        r"populations?\s*[;:]\s*[^()]{0,400}\)"
        r"|\(\s*(?:african|east asian|european|latino|south asian|asian|non finnish|finnish|"
        r"ashkenazi|amish|middle eastern|remaining|other)\b[^()]{0,400}\)"
    )),
    ("zygote_condition", re.compile(
        r"(?:homo-?\s+or\s+hemizygotes?|homozygotes?|hemizygotes?|heterozygotes?|zygotes?|"
        r"homozygous|hemizygous|heterozygous)(?![a-z])"
    )),
    ("sex_restriction", re.compile(r"(?:hemizygous males|in males|in females|males and females|males|females|male|female)(?![a-z])")),
    ("coverage_depth", re.compile(r"(?:read depth|mean coverage|coverage|depth)(?![a-z])")),
    ("quality_filters", re.compile(
        r"(?:pass(?:es)? quality control filters?|quality control filters?|qc metrics|qc filters?|qc|"
        r"filtered alleles|genotype metrics|flagged|filters?|filtered|filter)(?![a-z])"
    )),
    ("inheritance_condition", re.compile(
        r"(?:autosomal recessive|autosomal dominant|(?:for|in)\s+(?:ar|ad)\s+variants?|(?:ar|ad)\s+variants?|"
        r"if recessive|recessive condition|dominant condition)(?![a-z])"
    )),
    ("variant_type_restriction", re.compile(
        r"(?:indels?|insertions?|deletions?|delins|duplications?|missense|synonymous|nonsense|frameshift|"
        r"single or multi exon|p\.\s*lof|lof)(?![a-z])"
    )),
    ("classification_condition", re.compile(
        r"(?:likely benign|likely pathogenic|benign variants?|pathogenic variants?|pathogenic alleles?|"
        r"benign alleles?|benign criteria|benign classification|benign|pathogenic|"
        r"classif(?:y|ied|ication|ies)|vus|uncertain significance|hypomorph\w*|in trans)(?![a-z])"
    )),
    ("review_required", re.compile(
        r"(?:review(?:ed)?|brought to the attention|discussed with an expert|vcep|curators?|case by case|experts?)(?![a-z])"
    )),
    ("strength_restriction", re.compile(
        r"(?:very strong|stand alone|standalone|strength|levels? of evidence|evidence levels?|downgraded|"
        r"upgraded|scored|points?|strong|moderate|supporting)(?![a-z])"
    )),
    ("callset_selection", re.compile(r"(?:(?:larger|largest|highest)\s+(?:denominator|allele number)|largest population|separately)(?![a-z])")),
    ("dataset_subset", re.compile(r"non cancer(?:\s+(?:dataset|subset))?(?![a-z])")),
    ("conditional_fallback", re.compile(r"(?:(?:if|when) available|not listed|not calculated|if no)(?![a-z])")),
    ("other_condition", re.compile(r"(?:artifacts?|clonal|chip|reduced penetrance|late onset)(?![a-z])")),
    ("negation_or_restriction", re.compile(
        r"(?:cannot|can not|do not|does not|dont|not|no|none|never|only|unless|except|without|avoid|neither|nor)(?![a-z])"
    )),
)
_QUALITATIVE = re.compile(
    r"(?:greater than expected(?:\s+for\s+(?:the\s+)?(?:disease|disorder))?|extremely rare|very rare|"
    r"low frequency|common|rare|low)(?![a-z])"
)
_ABSENCE = re.compile(
    r"(?:absent(?:\s+(?:from|in))?|absence|not observed|not been observed|not present|not identified|"
    r"not seen|not found|zero observations?|no observations?)(?![a-z])"
)
_SEXES_INCLUDED = re.compile(r"males and females (?:are |is )?included(?: for this code)?")
_CODE_TOKEN = re.compile(_CODE)
_TIER = re.compile(r"(?:very strong|stand alone|standalone|strong|moderate|supporting)(?![a-z])")
# A parenthetical that explains a number's derivation. Its content is not read;
# it is returned with the statement instead of being assumed harmless.
_PARENTHETICAL = re.compile(
    r"\(\s*(?:(?:based on|calculated|determined|derived|estimated|assuming|the estimated|with a prevalence|"
    r"excluding|except(?:\s+for)?|pmid\s*:?\s*#?\s*\d+|"
    r"max(?:imum)?\s+(?:allelic|genetic)\s+contribution)\b|version\s+#(?!\d))"
    r"(?:[^()]|\([^()]*\))*\)"
)

# "for MYH7 based on the filtering allele frequency", "variants in OTC with": the
# word a threshold is
# stated for is a name (a gene, a disease). It is kept as written and never read.
_NAMED_FOR = re.compile(r"(?P<name>[a-z][a-z0-9-]{1,19})\s+(?=(?:based\s+on|with)\b)")

# Function words and words of application. They never change a comparison;
# every other word must be one of the typed tokens above.
_LIGHT = frozenset(
    """
    a an the this that these those it its their there they we our any each every such all which
    of in on at for to with by as from into per via than then and or either both also
    across among including extremely within cohort allele alleles s
    is are be been being was were has have had do does did will can would could should must might may
    if when where while
    applies apply applied applying application use used using utilize utilized recommended
    appropriate appropriately applicable meeting meet meets met
    criterion criteria code codes rule rules threshold thresholds cutoff cutoffs cut off value values
    variant variants evidence level levels based present listed shown given defined determined calculated
    derived follow around position region site tested studied assessed observed set taken directly assess general
    but consider additional requirement requirements known activates w completely seen
    total well established data dataset details see file list g e i ie vs eg both
    """.split()
)
_SKIP = re.compile(r"(?:[\s,;|\"'\[\]{}?!]+|\.(?=\s|$)|\.(?=[a-z](?:[\s,.]|$))|(?<!\d):|:(?!\s*\d))*")
_LIGHT_TOKEN = re.compile(r"[a-z]+")

# A sentence the vocabulary could not read is "regulatory" when it carries a
# word that could condition application, and "rationale" otherwise. The list is
# deliberately broad: a sentence wrongly called regulatory is only reported.
_REGULATORY = re.compile(
    r"(?:<=|>=|<|>|\b(?:"
    r"not|no|none|never|without|unless|except\w*|exclud\w*|only|must|should|shall|may|might|can|could|would|"
    r"avoid\w*|if|when|whenever|required?|requiring|minimum|maximum|min|max|least|most|fewer|more|less|greater|"
    r"above|below|over|under|exceed\w*|sufficient|founder\w*|bottleneck\w*|outbred|homozyg\w*|hemizyg\w*|"
    r"heterozyg\w*|male\w*|female\w*|depth|coverage|qc|filter\w*|quality|pass\w*|fail\w*|flag\w*|review\w*|"
    r"caution|caveat|consider\w*|exception\w*|appendix|supplement\w*|allow\w*|acceptable|recommend\w*|guidance|"
    r"instead|rather|alternative\w*|unclear|conservative|confirm\w*|curator\w*|vcep|case.by.case|use|uses|version|"
    r"current|recent\w*|latest|up.to.date|dataset\w*|databases?|controls?|ancestry|ethnic\w*|indel\w*|insertion|"
    r"deletion|delins|artifact\w*|hypomorph\w*|recalculat\w*|re.?evaluat\w*|reassess\w*|revise\w*|list|see|"
    r"meet\w*|met|classif\w*|benign|pathogenic|larger|denominator|separately|combined|exomes?|genomes?|joint|"
    r"taken|equivalent|points?|alleles?|observations?"
    r")\b)"
)
_IS_GE = re.compile(rf"(?:{_GE})")
_IS_LE = re.compile(rf"(?:{_LE})")
_IS_GT = re.compile(rf"(?:{_GT})")
_SCAN_COMPARISON = re.compile(rf"(?:<=|>=|<|>|(?:{_GE})|(?:{_GT})|(?:{_LE})|(?:{_LT}))\s*{_LIT}")
# "... the BS1 lower cutoff (> 0.0016) ...": a comparison that another
# criterion's name introduces, inside a sentence the vocabulary cannot read.
_FOREIGN_IN_UNREAD = re.compile(
    rf"(?P<code>pvs1|ps[1-4]|pm[1-6]|pp[1-5]|ba1|bs[1-4]|bp[1-7])(?![a-z0-9_])"
    rf"(?:(?!(?:pvs1|ps[1-4]|pm[1-6]|pp[1-5]|ba1|bs[1-4]|bp[1-7])(?![a-z0-9_]))[^.>;]){{0,60}}?"
    rf"(?:cutoff|cut off|threshold|value|limit|bound)[^.;<>]{{0,30}}?"
    rf"(?P<op><=|>=|<|>)\s*(?P<value>{_FREQUENCY_LITERAL})"
)

# Token order: a longer phrase is tried before the word it begins with.
_TOKENS = (
    ("comparison", _CMP_TOKEN),
    ("ci", _CI),
    ("bound_lower", _BOUND_LOWER),
    ("bound_upper", _BOUND_UPPER),
    ("allowance", _ALLOWANCE_TOKEN),
    ("count_phrase", _COUNT_PHRASE),
    ("dataset:1000g:", _DATASET_1000G),
    ("range", _RANGE_TOKEN),
    ("bare", _BARE_TOKEN),
    ("count_bare", _COUNT_BARE),
    ("measure_faf_conf", _MEASURE_FAF_CONF),
    ("measure_faf", _MEASURE_FAF),
    ("measure_af_max", _MEASURE_AF_MAX),
    ("measure_af_total", _MEASURE_AF_TOTAL),
    ("credible", _CREDIBLE),
    ("measure_af", _MEASURE_AF),
) + tuple((f"scope:{name}", pattern) for name, pattern in _SCOPES) + tuple(
    (f"dataset:{label}:{flag or ''}", pattern) for label, flag, pattern in _DATASETS
) + (
    ("postfix", _POSTFIX_TOKEN),
    ("release_more", _RELEASE_MORE),
    ("parenthetical", _PARENTHETICAL),
) + tuple((f"callset:{name}", pattern) for name, pattern in _CALLSETS) + (
    ("sexes_included", _SEXES_INCLUDED),
    # A word that names a strength is typed as one wherever it stands.
    ("tier", _TIER),
) + tuple(
    (f"marker:{name}", pattern) for name, pattern in _MARKERS
) + (
    ("qualitative", _QUALITATIVE),
    ("absence", _ABSENCE),
    ("code", _CODE_TOKEN),
    ("sep", re.compile(r"[()\[\]{}]")),
    ("light", _LIGHT_TOKEN),
)


def _normalise_sentence(raw: str) -> Tuple[str, Optional[str]]:
    """Casefolded, regularised text of one sentence, and its leading label.

    A label ("Caveat:", "BA1:", "Threshold:") is the registry's or the page's
    heading for what follows. It is kept beside the sentence: a comparison
    under another criterion's label is not this rule's.
    """
    sentence = " ".join(_JOINT_CALLSET.sub(" joint ", raw.casefold()).split())
    sentence = sentence.translate(_NORMALIZE).translate(_DES_TRANSLATE)
    sentence = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", sentence)
    sentence = re.sub(r"/(?!\s*\d)", " ", sentence)
    sentence = re.sub(r"(?<=[a-z])-(?=[a-z])", " ", sentence)
    sentence = sentence.replace("(", " ( ").replace(")", " ) ")
    sentence = re.sub(r"(?<=\d)\s*x(?!\s*10)(?![a-z])", " x ", sentence)
    sentence = " ".join(sentence.split())
    label = None
    for _ in range(2):
        found = _LABEL.match(sentence)
        if not found or _LABEL_DATA.search(found["label"]):
            break
        label = found["label"].strip()
        sentence = sentence[found.end():]
    return sentence, label


def _rule_sentences(text: str) -> List[Tuple[str, str, Optional[str]]]:
    """Cut a rule into ``(as written, normalised, label)`` sentences.

    Cuts fall after sentence punctuation, before a capitalised sentence that
    follows a number or a closing bracket without a full stop, and around the
    footnote digits the registry renders beside numbers. A rationale clause
    joined to a statement by a dash or by ", which" / "because" is cut too, so
    that it is judged on its own. What the registry adds at either end of the
    rule -- a modification type such as "Gene-specific", a point or footnote
    value -- is removed: it is the template's text, not the specification's.
    """
    flat = " ".join(text.split())
    # Each candidate cut with "is it inside brackets?". A semicolon there
    # separates items of one parenthetical, and no statement starts there.
    candidates: List[Tuple[int, bool]] = []
    depth, at = 0, 0
    for match in _SENTENCE_CUT.finditer(flat):
        depth += flat.count("(", at, match.start()) - flat.count(")", at, match.start())
        at = match.start()
        if flat[match.start()] in ".!?;":
            if _ABBREVIATED.search(flat[max(0, match.start() - 8):match.start()]):
                continue
            # A footnote digit glued to the full stop opens the next piece,
            # which drops it.
            glued = match[0][1:2].isdigit()
            candidates.append(
                (match.start() + 1 if glued else match.end(), flat[match.start()] == ";" and depth > 0)
            )
        else:
            candidates.append((match.start(), depth > 0))

    def inside_brackets(position: int) -> bool:
        return flat.count("(", 0, position) > flat.count(")", 0, position)

    for match in _AFTER_BRACKET.finditer(flat):
        if not match[0][1].isdigit():
            position = match.end() - len(match[0]) + len(match[0].rstrip())
            candidates.append((position, inside_brackets(match.start())))
    for pattern in (_STATEMENT_START, _RATIONALE_START):
        for match in pattern.finditer(flat):
            candidates.append((match.start() + 1, inside_brackets(match.start())))
    cuts = sorted({0} | {position for position, inside in candidates if not inside}) + [len(flat)]
    sentences: List[List[Any]] = []
    for start, end in zip(cuts, cuts[1:]):
        for part in _FRACTURE.split(flat[start:end]):
            part = _FOOTNOTE.sub("", _TRAILING_MARK.sub("", part.strip())).strip(" .!?;:,-")
            if not part:
                continue
            sentence, label = _normalise_sentence(part)
            if sentence and not _REGISTRY_DIGITS.fullmatch(sentence):
                sentences.append([part, sentence, label])
    # The template's values sit at either end of the rule, never inside it.
    while len(sentences) > 1 and _REGISTRY_ONLY.fullmatch(sentences[-1][1]):
        sentences.pop()
    while len(sentences) > 1 and _REGISTRY_ONLY.fullmatch(sentences[0][1]):
        sentences.pop(0)
    for edge, pattern in ((-1, _REGISTRY_TAIL_RAW), (0, _REGISTRY_HEAD_RAW)):
        item = sentences[edge]
        trimmed = pattern.sub("", item[0])
        if edge == -1:
            template_followed = trimmed != item[0]
            trimmed = _TRAILING_MARK.sub("", trimmed)
            value = _TRAILING_VALUE.search(trimmed) if template_followed else None
            words = trimmed[: value.start()].split() if value else []
            if value and (not words or words[-1].casefold() not in _NOT_A_VALUE_AFTER):
                trimmed = trimmed[: value.start()]
        if trimmed.rstrip() != item[0]:
            # The value is cut from the sentence as written too: the sentence is
            # reported, and it should not carry the template's word.
            item[0] = trimmed.rstrip()
            item[1], item[2] = _normalise_sentence(item[0])
    for edge in (-1, 0):
        sentences[edge][1] = (
            _REGISTRY_TAIL if edge == -1 else _REGISTRY_HEAD
        ).sub("", sentences[edge][1]).strip()
    return [tuple(item) for item in sentences if item[1]]


_EXEMPLIFYING = (["such", "as"], ["e", "g"], ["eg"])


def _instance_of_previous(tokens: List[Dict[str, Any]], index: int) -> bool:
    """Whether the dataset at ``index`` is named as an instance of the one before
    it: "population databases, such as gnomAD", "databases (e.g. gnomAD)". It is
    then not a second dataset the rule offers a choice of."""
    words = [
        t["text"] for t in tokens[:index] if t["kind"] == "light" and t["text"] not in ("the", "a", "an")
    ][-2:]
    return words in _EXEMPLIFYING


def _op(symbol: str) -> str:
    if _IS_GE.fullmatch(symbol):
        return ">="
    if _IS_LE.fullmatch(symbol):
        return "<="
    return ">" if _IS_GT.fullmatch(symbol) else "<"


def _read_displays(text: Optional[str], value: Fraction) -> Tuple[List[str], bool]:
    """Every display beside a bound, and whether any of them says another value."""
    if not text:
        return [], False
    displays = re.findall(_FREQUENCY_LITERAL, text)
    return displays, any(_ratio_literal(display) != value for display in displays)


def _count_role(
    token: Dict[str, Any], before: str, after: str, phrase: bool = False
) -> str:
    """What a count is a count of: alleles tested at a site, the variant's own
    alleles, zygotes, or reads of depth.

    "2000 alleles tested" and "at least 2,000 observed alleles" count a site's
    alleles; "present in >= 5 alleles", "a minimum of 5 alleles present" and
    ">1 observation" count the variant's. A count with neither marking --
    "with >2000 alleles", "must be greater than or equal to 5 alleles" -- is
    reported as unmarked: the sentence does not say which it is, and the text
    is kept beside the condition.
    """
    unit = token.get("unit")
    if unit == "x" or _DEPTH_CONTEXT.search(before[-30:]):
        return "depth"
    zygotes = {"zygotes", "zygote", "homozygotes", "homozygote", "hemizygotes", "hemizygote",
               "heterozygotes", "heterozygote"}
    if unit in zygotes or "homo" in before[-16:] or token.get("sex"):
        return "zygote"
    if token.get("adj") in ("observed", "tested", "studied") or _TESTED_AFTER.match(after):
        return "site"
    if (
        unit in _AC_UNITS
        or token.get("adj") in ("variant", "total")
        or _ALTERNATE_CONTEXT.search(before[-30:])
        or _ALTERNATE_AFTER.match(after)
        or (phrase and re.match(r"\s+(?:present|observed|seen)\b", after))
    ):
        return "alternate"
    if unit in _AN_UNITS and re.search(r"alleles?\s+(?:tested|assessed|studied|screened|observed)|"
                                       r"observed\s+alleles?|studied\s+alleles?|(?:individuals|people)\s*\Z|"
                                       r"(?:dataset|database|population)s? of\s*\Z", before[-40:] + " "):
        return "site"
    return "unmarked"


def _make_token(kind: str, match: re.Match, sentence: str) -> Dict[str, Any]:
    token: Dict[str, Any] = {
        "kind": kind,
        "text": " ".join(match[0].split()),
        "index": None,
    }
    groups = match.groupdict()
    before = sentence[: match.start()]
    if kind == "comparison":
        word = groups["word"]
        # "2000 alleles" is a count; only a frequency goes through the reader
        # that keeps a literal between zero and one.
        integer = word is not None or re.fullmatch(r"[0-9]+", groups["value"]) is not None
        if word is not None:
            value: Any = _NWORDS[word]
        elif re.fullmatch(r"[0-9]+", groups["value"]):
            value = int(groups["value"])
        elif groups["out_of"]:
            # "one out of 100,000 alleles": a frequency written as a count ratio.
            head, tail = re.split(r"\s+out\s+of\s+", groups["out_of"])
            value = Fraction(
                int(head) if head.isdigit() else _NWORDS[head], int(tail.replace(",", ""))
            )
        else:
            value = _ratio_literal(groups["value"])
        # An integer compared without a unit -- "( >=1 )", "more than 2" -- is a
        # count of something, not a frequency; it is kept as a condition whose
        # quantity the sentence does not name.
        role = "count" if integer else "frequency"
        if integer and (groups["unit"] or _DEPTH_CONTEXT.search(before[-30:])):
            role = _count_role(groups, before, sentence[match.end():])
        displays, disagree = _read_displays(groups["displays"], value)
        token.update(
            op=_op(groups["op"]),
            value=value,
            exact=str(value),
            displays=displays,
            disagree=disagree,
            role=role,
            quantity=groups["unit"] or ("x" if role == "depth" else None),
            sex=groups["sex"],
        )
    elif kind == "count_bare":
        # "20 x coverage", "5 alleles": what the number counts is read from the
        # words beside it; the number itself is never a frequency.
        token.update(
            op=None,
            value=int(groups["value"]),
            exact=groups["value"],
            quantity=groups["unit"],
            role=_count_role(groups, before, sentence[match.end():]),
        )
    elif kind == "bare":
        value = _ratio_literal(groups["value"])
        displays, disagree = _read_displays(groups["displays"], value)
        token.update(
            value=value,
            exact=str(value),
            displays=displays,
            disagree=disagree,
            # "0.001 (>0.1%)": the bracket annotates the number with a comparator.
            annotated=re.findall(r"(?:<=|>=|<|>)", groups["displays"] or ""),
        )
    elif kind == "range":
        first = groups["a"] if groups["a"] is not None else groups["c"]
        second = groups["b"] if groups["b"] is not None else groups["d"]
        if groups["c"] is not None and all(
            re.fullmatch(r"[0-9]+", side) for side in (first, second)
        ):
            # "1-2" is a footnote or a count, not a frequency written as a range.
            raise ValueError("integer pair")
        if groups["percent"] or "%" in first or "%" in second:
            # "0.01-0.1%", "between 0.01 and 0.1%": one percent sign carries both ends.
            first = first.replace("%", "").strip() + "%"
            second = second.replace("%", "").strip() + "%"
        low, high = sorted((_ratio_literal(first), _ratio_literal(second)))
        shown = re.findall(
            _FREQUENCY_LITERAL,
            " ".join(groups[name] or "" for name in ("da", "db", "displays")),
        )
        token.update(
            value=low,
            exact=str(low),
            upper=high,
            upper_exact=str(high),
            displays=shown,
            disagree=bool(shown)
            and sorted(_ratio_literal(display) for display in shown) != [low, high],
            as_written=[first, second],
        )
    elif kind == "postfix":
        token["op"] = _POSTFIX_OPS[groups["post"]]
    elif kind == "count_phrase":
        value = int(groups["value"]) if groups["value"].isdigit() else _NWORDS[groups["value"]]
        token.update(op=">=", value=value, exact=str(value), quantity=groups["unit"] or "alleles",
                     role=_count_role(
                         {"unit": groups["unit"], "adj": None, "sex": None}, before,
                         sentence[match.end():], phrase=True,
                     ))
    elif kind == "allowance":
        token["max_alleles"] = 1
    elif kind == "measure_faf":
        token.update(measure="faf", confidence=groups["c"], scope=None)
    elif kind == "measure_faf_conf":
        token.update(measure="faf", confidence=groups["c"], scope=None)
    elif kind == "measure_af_max":
        if "filter" in (groups["name"] or ""):
            token.update(measure="faf", confidence=None, scope="grpmax")
        else:
            token.update(measure="af", confidence=None, scope="max")
    elif kind == "measure_af_total":
        token.update(measure="af", confidence=None, scope="overall")
    elif kind == "measure_af":
        token.update(measure="af", confidence=None, scope=None)
    elif kind == "bound_lower":
        token.update(bound="lower", confidence=groups["c1"] or groups["c2"] or groups["c5"])
    elif kind == "bound_upper":
        token.update(bound="upper", confidence=groups["c3"])
    elif kind.startswith("scope:"):
        word = "popmax" if "pop" in token["text"] else kind[6:]
        token.update(scope=kind[6:], word=word)
    elif kind.startswith("dataset:"):
        _, label, flag = kind.split(":")
        token.update(dataset=label, unbounded=flag == "unbounded")
    elif kind == "release":
        token.update(release=groups["r"])
    elif kind == "release_example":
        token.update(release=groups["r"], example=True)
    elif kind == "release_more":
        token.update(release=re.sub(r"^(?:or|and|to)\s*v\.?", "", match[0]), more=True)
    elif kind.startswith("callset:"):
        name = kind[8:]
        if name == "exome_only_subset":
            token.update(callsets=["exome"], note="exome only subset")
        elif name == "exome_or_genome":
            token.update(callsets=["exome", "genome"], note=token["text"])
        else:
            token.update(callsets=[name], note=None)
    elif kind.startswith("marker:"):
        token.update(marker=kind[7:])
    elif kind == "ci":
        token.update(confidence_interval=groups["c4"])
    elif kind == "named":
        token.update(name=groups["name"])
    elif kind == "code":
        token.update(code=groups["code"], tier=groups["tier"])
    elif kind == "tier":
        token.update(tier=token["text"])
    return token


def _tokenise(sentence: str) -> Optional[List[Dict[str, Any]]]:
    """Every word of a sentence as a typed token, or None if one is unknown."""
    tokens: List[Dict[str, Any]] = []
    pos = 0
    while True:
        pos = _SKIP.match(sentence, pos).end()
        if pos >= len(sentence):
            return tokens
        found = None
        for kind, pattern in _TOKENS:
            if kind == "postfix" and not (tokens and tokens[-1]["kind"] == "bare"):
                continue
            match = pattern.match(sentence, pos)
            if match is None or (kind == "light" and match[0] not in _LIGHT):
                continue
            if kind == "bare" and match["value"].isdigit():
                # A whole number alone is a count; it is read further down.
                continue
            found = (kind, match)
            break
        if found is None:
            named = (
                _NAMED_FOR.match(sentence, pos)
                if tokens and tokens[-1]["kind"] == "light" and tokens[-1]["text"] in ("for", "in")
                else None
            )
            if named is None:
                return None
            found = ("named", named)
        kind, match = found
        try:
            token = _make_token(kind, match, sentence)
        except (ArithmeticError, ValueError):
            return None
        if kind == "release_more" and not any(t["kind"].startswith("dataset:") for t in tokens):
            return None
        tokens.append(token)
        pos = match.end()
        if kind.startswith("dataset:"):
            for attach, pattern in _RELEASE_AFTER:
                attached = pattern.match(sentence, pos)
                if attached:
                    tokens.append({"kind": attach, "release": attached["r"], "text": attached[0]})
                    pos = attached.end()
                    break
    return tokens


_NEUTRAL = frozenset({"light", "sep", "ci", "credible"})
_COUNT_KINDS = {
    "site": "site_allele_number",
    "alternate": "alternate_count",
    "zygote": "zygote_count",
    "depth": "coverage_depth",
    "count": "count_unspecified",
    "unmarked": "allele_count_unmarked",
}


def _sentence_semantics(
    tokens: List[Dict[str, Any]], raw: str, own_base: str, label: Optional[str]
) -> Dict[str, Any]:
    """What one fully tokenised sentence states.

    The sentence's bindings -- measure, scope, dataset and release as written,
    callset -- are shared by every statement in it. Its markers are conditions
    whatever else it says: a threshold that arrives with "with >2000 alleles"
    is a threshold with a condition, not a threshold.
    """
    label_code = _CODE_TOKEN.match(label)["code"] if label and _CODE_TOKEN.match(label) else None
    foreign = (label_code is not None and label_code != own_base) or any(
        token["kind"] == "code" and token["code"] != own_base for token in tokens
    )

    def is_own(index: int) -> bool:
        # Another criterion's name between the comparison and the start of the
        # sentence, nearer than this rule's own, makes the comparison that
        # criterion's ("the BS1 lower cutoff (> 0.0016)" inside a BA1 rule).
        if not foreign:
            return True
        preceding = [label_code] if label_code else []
        preceding += [t["code"] for t in tokens[:index] if t["kind"] == "code"]
        return bool(preceding) and preceding[-1] == own_base

    # "Filtering Allele Frequency (AF)" names one measure: the abbreviation
    # in brackets is the measure just named, not a second one.
    measure_tokens = [
        token
        for index, token in enumerate(tokens)
        if token["kind"].startswith("measure_")
        and not (
            token["kind"] == "measure_af"
            and index >= 2
            and tokens[index - 1]["kind"] == "sep"
            and tokens[index - 2]["kind"].startswith("measure_faf")
        )
    ]
    measures = sorted({t["measure"] for t in measure_tokens})
    scopes = [t["scope"] for t in tokens if t["kind"].startswith("scope:")]
    scopes += [t["scope"] for t in measure_tokens if t["scope"]]
    scopes = sorted(set(scopes))
    # A FAF is a population maximum and a plain AF is pooled when the page
    # names no scope -- the reading ``parse_frequency_rule`` binds -- but the
    # page did not write it, so the scope is marked as implied.
    implied = not scopes and measures in (["faf"], ["af"])
    if implied:
        scopes = ["grpmax" if measures == ["faf"] else "overall"]
    ambiguous = sorted(
        t["word"] for t in tokens if t["kind"] == "scope:grpmax" and not measures
    )
    confidences = sorted(
        {
            t["confidence"]
            for t in measure_tokens
            if t["kind"].startswith("measure_faf") and t["confidence"]
        }
    )
    bounds = sorted(
        {(t["bound"], t["confidence"]) for t in tokens if t["kind"].startswith("bound_")}
        | {
            ("interval", t["confidence_interval"])
            for t in tokens
            if t["kind"] == "ci" and not any(x["kind"].startswith("bound_") for x in tokens)
        }
    )
    datasets: List[Dict[str, Any]] = []
    for index, token in enumerate(tokens):
        if token["kind"].startswith("dataset:"):
            entry = {
                "dataset": token["dataset"],
                "releases": [],
                "unbounded": token["unbounded"],
                "example": False,
            }
            if datasets and _instance_of_previous(tokens, index):
                entry["instance_of_previous"] = True
            datasets.append(entry)
        elif datasets and token["kind"] in ("release", "release_example", "release_more"):
            if token["release"] not in datasets[-1]["releases"]:
                datasets[-1]["releases"].append(token["release"])
            datasets[-1]["example"] = datasets[-1]["example"] or token["kind"] == "release_example"
    unique: List[Dict[str, Any]] = []
    for dataset in datasets:
        if dataset not in unique:
            unique.append(dataset)
    callsets: List[str] = []
    subsets: List[str] = []
    for token in tokens:
        if token["kind"] == "callset:exome_only_subset":
            subsets.append(token["text"])
        elif token["kind"].startswith("callset:"):
            callsets += [name for name in token["callsets"] if name not in callsets]

    conditions: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def condition(key: Tuple[str, str], item: Dict[str, Any]) -> None:
        conditions.setdefault(key, dict(item, sentence=raw))

    for token in tokens:
        kind = token["kind"]
        if kind.startswith("marker:"):
            condition(
                (token["marker"], token["text"]),
                {"kind": token["marker"], "text": token["text"]},
            )
        elif kind in ("comparison", "count_bare", "count_phrase") and token.get("role") != "frequency":
            count_kind = _COUNT_KINDS[token["role"]]
            condition(
                (count_kind, token["text"]),
                {
                    "kind": count_kind,
                    "comparator": token["op"],
                    "value": int(token["value"]),
                    "quantity": token["quantity"],
                    "text": token["text"],
                },
            )
        elif kind == "comparison" and token.get("sex"):
            condition(
                ("sex_restriction", token["sex"]),
                {"kind": "sex_restriction", "sex": token["sex"], "text": token["sex"]},
            )
        elif kind == "tier" or (kind == "code" and token.get("tier")):
            tier = token.get("tier") or token["text"]
            condition(
                ("strength_restriction", tier),
                {"kind": "strength_restriction", "tier": tier, "text": token["text"]},
            )
        elif kind == "code" and token["code"] != own_base:
            condition(
                ("other_criterion", token["code"]),
                {"kind": "other_criterion", "criterion": token["code"].upper(), "text": token["text"]},
            )
    for subset in subsets:
        condition(
            ("dataset_subset", subset),
            {"kind": "dataset_subset", "text": subset},
        )
    kinds = {item["kind"] for item in conditions.values()}
    if "negation_or_restriction" in kinds and kinds - {"negation_or_restriction"}:
        for key in [k for k, v in conditions.items() if v["kind"] == "negation_or_restriction"]:
            del conditions[key]
    elif "negation_or_restriction" in kinds:
        for key, item in list(conditions.items()):
            if item["kind"] == "negation_or_restriction":
                del conditions[key]
                item = dict(item, kind="unmodelled_restriction")
                conditions[("unmodelled_restriction", key[1])] = item

    bindings = {
        "measure": measures[0] if len(measures) == 1 else (ambiguous[0] if ambiguous else None),
        "measures": measures or ambiguous,
        "confidence": confidences[0] if len(confidences) == 1 and not ambiguous else None,
        "bound": bounds[0][0] + bounds[0][1] if len(bounds) == 1 else None,
        "scope": scopes[0] if len(scopes) == 1 else None,
        "scope_implied": implied,
        "scopes": scopes,
        "datasets": unique,
        "callsets": callsets,
    }
    stated = bool(measures or ambiguous or scopes or unique)

    def threshold(lower: Dict[str, Any], upper: Optional[Dict[str, Any]] = None,
                  op: Optional[str] = None, annotated: Tuple[str, ...] = ()) -> Dict[str, Any]:
        return dict(
            bindings,
            comparator=op or lower["op"],
            threshold=float(lower["value"]),
            threshold_exact=lower["exact"],
            upper_comparator=upper["op"] if upper else None,
            upper_threshold=float(upper["value"]) if upper else None,
            upper_threshold_exact=upper["exact"] if upper else None,
            displays=lower["displays"] + (upper["displays"] if upper else []),
            displays_disagree=lower["disagree"] or bool(upper and upper["disagree"]),
            annotated_comparators=list(annotated),
            sentences=[raw],
        )

    groups: List[List[Tuple[int, Dict[str, Any]]]] = []
    last = None
    for index, token in enumerate(tokens):
        piece = token["kind"] in ("comparison", "bare", "range", "postfix", "absence", "allowance")
        if piece and (token["kind"] != "comparison" or token["role"] == "frequency"):
            if last is not None and all(t["kind"] in _NEUTRAL for t in tokens[last + 1:index]):
                groups[-1].append((index, token))
            else:
                groups.append([(index, token)])
            last = index

    def beside_measure(index: int) -> bool:
        # "MAF cutoff of 0.2%": a number with no comparator is this rule's
        # threshold only when the measure is named right beside it.
        index -= 1
        while index >= 0 and tokens[index]["kind"] in _NEUTRAL:
            index -= 1
        return index >= 0 and tokens[index]["kind"].startswith("measure_")

    def offers_alternative(index: int) -> bool:
        # "either absent from gnomAD or with <= ...", "<6 total alleles or
        # <0.00004" offer two statements; "absent in hemizygotes AND has a
        # maximum allele frequency of < ..." adds one to the other. The "or"
        # must join the two statements themselves: "in GnomAD or other large
        # population database, must be greater than or equal to 5 alleles"
        # offers a choice of dataset and adds a condition.
        def word(item: Dict[str, Any], *words: str) -> bool:
            return item["kind"] == "light" and item["text"] in words

        def names_a_dataset(item: Dict[str, Any]) -> bool:
            return item["kind"].startswith("dataset:") or item["kind"].startswith("release")

        for position, token in enumerate(tokens):
            if token["kind"] not in ("absence", "allowance") and not (
                token["kind"] == "comparison" and token.get("role") != "frequency"
            ):
                continue
            lo, hi = sorted((position, index))
            if any(word(item, "either") for item in tokens[max(0, lo - 2):hi]):
                return True
            for k in range(lo + 1, hi):
                # An "or" with a dataset on both sides chooses a dataset.
                if word(tokens[k], "or") and not (
                    names_a_dataset(tokens[k - 1])
                    and k + 1 < len(tokens)
                    and names_a_dataset(tokens[k + 1])
                ):
                    return True
        return False

    thresholds, absence, others, numbers = [], [], [], []
    alternative = False
    stated_elsewhere = any(
        t["kind"] in ("absence", "allowance")
        or (t["kind"] == "comparison" and t.get("role") != "frequency")
        for t in tokens
    )
    for group in groups:
        pieces = [token for _, token in group]
        comparisons = [t for t in pieces if t["kind"] == "comparison"]
        bares = [t for t in pieces if t["kind"] == "bare"]
        ranges = [t for t in pieces if t["kind"] == "range"]
        absent = [t for t in pieces if t["kind"] in ("absence", "allowance")]
        posts = [t for t in pieces if t["kind"] == "postfix"]
        numeric = comparisons + bares + ranges
        rest = bares + ranges
        if absent:
            absence.append(
                dict(
                    bindings,
                    max_alleles=max((t.get("max_alleles", 0) for t in absent), default=0),
                    sentence=raw,
                )
            )
            if not numeric:
                continue
        first_index = next(i for i, t in group if t["kind"] in ("comparison", "bare", "range"))
        if stated_elsewhere and offers_alternative(first_index):
            alternative = True
        if not is_own(group[0][0]):
            others += [
                {
                    "comparator": t.get("op"),
                    "threshold_exact": t["exact"],
                    "upper_threshold_exact": t.get("upper_exact"),
                    "sentence": raw,
                    "read": True,
                }
                for t in numeric
            ]
            continue
        # Text order decides: "0.001 (>0.1%)" is a number annotated in brackets,
        # "(>0.1%) 0.001" a comparison with the number written again beside it.
        first = next(t["kind"] for t in pieces if t["kind"] in ("comparison", "bare", "range"))
        if first == "comparison" and len(comparisons) == 1 and not ranges:
            # One comparison; a number written again beside it is a display.
            item = dict(comparisons[0])
            item["displays"] = item["displays"] + [b["text"] for b in bares]
            item["disagree"] = item["disagree"] or any(b["value"] != item["value"] for b in bares)
            thresholds.append(threshold(item))
        elif len(comparisons) == 2 and all(
            r["value"] in {c["value"] for c in comparisons}
            and (r["kind"] == "bare" or r["upper"] in {c["value"] for c in comparisons})
            for r in rest
        ):
            low, high = comparisons
            if low["op"] in (">", ">=") and high["op"] in ("<", "<=") and low["value"] <= high["value"]:
                # "≥ 0.0001 and < 0.001 (0.01-0.1%)": a closed range, its two
                # bounds written again beside it.
                low = dict(
                    low,
                    displays=low["displays"] + high["displays"]
                    + [d for x in rest for d in [x["text"]] + x["displays"]],
                    disagree=low["disagree"] or high["disagree"] or any(x["disagree"] for x in rest),
                )
                thresholds.append(threshold(low, high))
            else:
                thresholds += [threshold(low), threshold(high)]
                thresholds += [threshold(dict(x, op=x.get("op"))) for x in rest]
        elif (
            first == "bare"
            and len(bares) == 1
            and not ranges
            and all(c["value"] == bares[0]["value"] for c in comparisons)
        ):
            # "0.001 (>0.1%)", "0.01% or above", "MAF cutoff of 0.2%". The
            # comparator in brackets is the page's annotation; none is read
            # into the number itself.
            bare = bares[0]
            op = posts[0]["op"] if posts else None
            annotated = [c["op"] for c in comparisons] + list(bare.get("annotated") or [])
            if op or annotated or beside_measure(group[0][0]):
                thresholds.append(
                    threshold(
                        dict(
                            bare,
                            op=op,
                            displays=bare["displays"] + [c["text"] for c in comparisons],
                        ),
                        annotated=tuple(annotated),
                    )
                )
            else:
                numbers.append(bare["text"])
                numbers += [c["text"] for c in comparisons]
        elif first == "range" and len(ranges) == 1 and not comparisons and not bares:
            # "between a and b", "a - b": no comparator is stated for either end.
            item = ranges[0]
            if stated or item["displays"]:
                thresholds.append(
                    threshold(
                        dict(item, op=None),
                        dict(item, op=None, value=item["upper"], exact=item["upper_exact"], displays=[]),
                    )
                )
            else:
                numbers.append(item["text"])
        else:
            thresholds += [threshold(dict(t, op=t.get("op"))) for t in numeric]
    return {
        "thresholds": thresholds,
        "absence": absence,
        "conditions": list(conditions.values()),
        "foreign": others,
        "alternative": alternative,
        "numbers": numbers,
        "parentheticals": [t["text"] for t in tokens if t["kind"] == "parenthetical"],
        "names": [t["name"] for t in tokens if t["kind"] == "named"],
        "bindings": bindings,
    }


def _binding_reasons(statements: List[Dict[str, Any]]) -> set:
    """Which bindings the statements leave open. Nothing here is filled in."""
    reasons = set()
    for item in statements:
        measures, scopes = item["measures"], item["scopes"]
        if not measures:
            reasons.add("measure_unspecified")
        if any(m in ("grpmax", "popmax") for m in measures):
            reasons.add("measure_ambiguous")
        if len(measures) > 1:
            reasons.add("measure_alternatives")
        if set(measures) & {"faf", "grpmax", "popmax"} and item["confidence"] is None:
            # "the lower bound of the 95% confidence interval" names the
            # confidence by a bound; it is reported as that bound, not read as
            # a FAF95 label.
            reasons.add(
                "measure_confidence_in_bound"
                if (item["bound"] or "").startswith("lower")
                else "measure_confidence_unspecified"
            )
        if (item["bound"] or "").startswith("upper"):
            reasons.add("measure_upper_bound")
        elif (item["bound"] or "").startswith("interval"):
            reasons.add("measure_confidence_interval")
        if not scopes:
            reasons.add("scope_unspecified")
        elif measures and measures[0] in _SUPPORTED_SCOPE and not set(scopes) <= _SUPPORTED_SCOPE[measures[0]]:
            reasons.add("scope_unsupported")
        datasets = item["datasets"]
        named = [d for d in datasets if not d.get("instance_of_previous")]
        names = {d["dataset"] for d in named}
        releases = [release for d in named for release in d["releases"]]
        unbounded = any(d["unbounded"] for d in named)
        if not datasets:
            reasons.add("dataset_unspecified")
        else:
            if len(names) > 1 or len(releases) > 1 or (unbounded and releases):
                reasons.add("dataset_alternatives")
            if names - _EVALUATOR_DATASETS:
                reasons.add("dataset_unsupported")
            if names <= _EVALUATOR_DATASETS:
                if unbounded and not releases:
                    reasons.add("dataset_release_unbounded")
                elif not releases:
                    reasons.add("dataset_release_unspecified")
                if any(d["example"] for d in named):
                    reasons.add("dataset_release_example")
        if not item["callsets"]:
            reasons.add("callset_unspecified")
        elif len(item["callsets"]) > 1:
            reasons.add("callset_alternatives")
    return reasons


_THRESHOLD_AMBIGUOUS = frozenset(
    {"comparator_unspecified", "threshold_displays_disagree", "alternative_statements"}
)


def describe_frequency_rule(criterion: str, text: str) -> Dict[str, Any]:
    """What a frequency rule states, and why it cannot run as written.

    For BA1, BS1 and PM2 only. The result describes; it carries no resolution
    status and the evaluator never reads it. ``parse_frequency_rule`` remains
    the only authority on whether a rule can run, and a rule described here is
    unresolved there unless it says so otherwise.

    The text is cut into sentences; a sentence is read only if every word is
    one the vocabulary knows (measures, scopes, datasets and releases as
    written, callsets, comparators, exact literals, named conditions, function
    words). Anything else is reported verbatim under ``unparsed`` and never
    interpreted. Nothing is filled in: a measure without its confidence keeps
    ``confidence: None``, and a release is kept exactly as written.

    Keys, always present:

    ``descriptor_version``, ``criterion``
        The grammar's version and the criterion the text is read for.
    ``form``
        ``not_applicable``, ``unrecognised`` (no threshold statement was
        read), ``absence`` (only "absent from ..." was read),
        ``single_threshold``, ``threshold_range``, ``multiple_thresholds``.
    ``blocker``
        The first reason the rule cannot run: ``not_applicable``,
        ``unrecognised``, ``absence_rule``, ``multiple_thresholds``,
        ``threshold_ambiguous``, ``unread_text`` (a sentence the vocabulary
        could not read), ``unsupported_conditions``, ``binding_incomplete``
        (only bindings are missing), or ``none``.
    ``reasons``
        Sorted machine codes: binding codes (``measure_*``, ``scope_*``,
        ``dataset_*``, ``callset_*``), threshold codes
        (``comparator_unspecified``, ``threshold_displays_disagree``,
        ``multiple_thresholds``, ``alternative_statements``), one
        ``condition_<kind>`` per condition kind, ``absence_rule`` or
        ``absence_statement``, ``other_criterion_threshold_only``,
        ``comparison_in_unread_text``, ``parenthetical_not_interpreted``
        and ``text_unparsed``.
    ``thresholds``
        Every own threshold statement, in order. The same bound stated twice
        with the same bindings is one entry with two ``sentences``. Each
        entry carries ``comparator``, ``threshold_exact`` and ``threshold``
        (and ``upper_*`` for a range), ``displays`` and ``displays_disagree``,
        ``annotated_comparators`` (a comparator the page wrote only in
        brackets: "0.001 (>0.1%)" -- the number itself then has
        ``comparator: None``), ``measure``/``measures``/``confidence``/``bound``,
        ``scope``/``scopes`` (``scope_implied`` is True when the page named no
        scope and the description follows the parser's reading of a FAF or a
        plain AF), ``datasets`` (``dataset``, ``releases``, ``unbounded``,
        ``example``; ``instance_of_previous`` when the text says "such as"),
        ``callsets`` and ``sentences``.
    ``absence``
        Statements of absence, with ``max_alleles`` (0, or the allowance the
        text states) and the sentence's bindings.
    ``conditions``
        What the text states that the evaluator cannot settle, one per
        statement that carries it: ``kind``, the words (``text``), and for a
        count its ``comparator``, ``value`` and ``quantity``.
    ``guidance``
        Datasets, releases, scopes and callsets named by sentences that state
        no threshold, as written (for example ``gnomad (version unbounded;
        e.g. v4.1.1)``).
    ``named_for``
        Names (genes, diseases) the text states a threshold for, as the page
        writes them. They are kept, never read.
    ``other_criterion_comparisons``
        Comparisons the text attaches to another criterion's name (its label,
        or a code nearer than this rule's own). Reported beside, never counted
        as this rule's threshold; ``read`` is False when the sentence around
        it could not be read.
    ``unparsed``, ``unread_comparisons``
        Sentences left unread, with role ``regulatory`` (a word that could
        condition application), ``rationale``, ``number`` (a number that is
        not a threshold) or ``oversized``; and the comparisons that appear
        inside unread sentences, uninterpreted.
    ``text_fully_read``, ``binding_complete``
        Whether nothing was left unparsed; whether every binding is stated.
    """
    if not isinstance(text, str):
        raise TypeError("frequency rule text must be a string")
    described: Dict[str, Any] = {
        "descriptor_version": DESCRIPTOR_VERSION,
        "criterion": criterion,
        "form": "not_applicable",
        "blocker": "not_applicable",
        "reasons": [],
        "thresholds": [],
        "absence": [],
        "conditions": [],
        "guidance": {},
        "named_for": [],
        "other_criterion_comparisons": [],
        "unparsed": [],
        "unread_comparisons": [],
        "text_fully_read": False,
        "binding_complete": False,
    }
    if criterion not in _DES_CRITERIA:
        described["text_fully_read"] = True
        return described

    own_base = criterion.casefold()
    oversized = len(text) > _DES_MAX_TEXT
    sentences = _rule_sentences(text) if text.strip() and not oversized else []
    thresholds: List[Dict[str, Any]] = []
    absence: List[Dict[str, Any]] = []
    conditions: Dict[Tuple[str, str], Dict[str, Any]] = {}
    foreign: List[Dict[str, Any]] = []
    unparsed: List[Dict[str, Any]] = [{"text": text, "role": "oversized"}] if oversized else []
    unread: List[str] = []
    parentheticals: List[str] = []
    alternative = False
    guidance: Dict[str, List[str]] = {"datasets": [], "scopes": [], "callsets": []}
    named_for: List[str] = []

    def noted(name: str, value: str) -> None:
        if value not in guidance[name]:
            guidance[name].append(value)

    for raw, sentence, label in sentences:
        if len(sentence) > _DES_MAX_SENTENCE:
            unparsed.append({"text": raw, "role": "oversized"})
            continue
        tokens = _tokenise(sentence)
        if tokens is None:
            unparsed.append(
                {"text": raw, "role": "regulatory" if _REGULATORY.search(sentence) else "rationale"}
            )
            unread += _SCAN_COMPARISON.findall(sentence)
            for found in _FOREIGN_IN_UNREAD.finditer(sentence):
                if found["code"] != own_base:
                    try:
                        exact = str(_ratio_literal(found["value"]))
                    except (ArithmeticError, ValueError):
                        continue
                    foreign.append(
                        {
                            "comparator": found["op"],
                            "threshold_exact": exact,
                            "upper_threshold_exact": None,
                            "sentence": raw,
                            "read": False,
                        }
                    )
            continue
        read = _sentence_semantics(tokens, raw, own_base, label)
        # The same bound stated twice -- in a restatement, or in a second
        # sentence -- is one threshold with two sentences behind it.
        for item in read["thresholds"]:
            key = _canonical({name: value for name, value in item.items() if name != "sentences"})
            for existing in thresholds:
                if existing.get("_key") == key:
                    for stated in item["sentences"]:
                        if stated not in existing["sentences"]:
                            existing["sentences"].append(stated)
                    break
            else:
                thresholds.append(dict(item, _key=key))
        for parenthetical in read["parentheticals"]:
            if parenthetical not in parentheticals:
                parentheticals.append(parenthetical)
        for item in read["absence"]:
            if item not in absence:
                absence.append(item)
        if read["numbers"]:
            unparsed.append({"text": raw, "role": "number"})
            unread += read["numbers"]
        foreign += read["foreign"]
        alternative = alternative or read["alternative"]
        for name in read["names"]:
            # The name as the page writes it, not its casefolded form.
            written = re.search(
                rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", raw, re.IGNORECASE
            )
            name = written[0] if written else name
            if name not in named_for:
                named_for.append(name)
        for item in read["conditions"]:
            conditions.setdefault((item["kind"], item.get("text", "")), item)
        if not read["thresholds"]:
            bound = read["bindings"]
            for dataset in bound["datasets"]:
                if dataset["example"]:
                    shown = (
                        dataset["dataset"]
                        + (" (version unbounded; " if dataset["unbounded"] else " (")
                        + "e.g. v"
                        + ", ".join(dataset["releases"])
                        + ")"
                    )
                elif dataset["releases"]:
                    shown = ", ".join(
                        f"{dataset['dataset']} v{release}" for release in dataset["releases"]
                    )
                else:
                    shown = dataset["dataset"] + (
                        " (version unbounded)" if dataset["unbounded"] else ""
                    )
                if dataset.get("instance_of_previous") and guidance["datasets"]:
                    guidance["datasets"][-1] += f" (such as {shown})"
                else:
                    noted("datasets", shown)
            for scope in bound["scopes"]:
                noted("scopes", scope)
            for callset in bound["callsets"]:
                noted("callsets", callset)

    for item in thresholds:
        item.pop("_key", None)
    bounds = {
        (item["comparator"], item["threshold_exact"], item["upper_comparator"], item["upper_threshold_exact"])
        for item in thresholds
    }
    if thresholds:
        form = (
            "single_threshold" if len(bounds) == 1 and thresholds[0]["upper_threshold_exact"] is None
            else "threshold_range" if len(bounds) == 1
            else "multiple_thresholds"
        )
    else:
        form = "absence" if absence else "unrecognised"
    binding = _binding_reasons(thresholds)
    reasons = set(binding)
    if thresholds:
        if any(
            item["comparator"] is None
            or (item["upper_threshold_exact"] is not None and item["upper_comparator"] is None)
            for item in thresholds
        ):
            reasons.add("comparator_unspecified")
        if any(item["displays_disagree"] for item in thresholds):
            reasons.add("threshold_displays_disagree")
        if form == "multiple_thresholds":
            reasons.add("multiple_thresholds")
        if alternative:
            reasons.add("alternative_statements")
        if absence:
            reasons.add("absence_statement")
    else:
        if absence:
            reasons.add("absence_rule")
            reasons |= _binding_reasons(absence) & {"dataset_unspecified", "dataset_unsupported",
                                                     "dataset_alternatives", "callset_unspecified"}
        if foreign:
            reasons.add("other_criterion_threshold_only")
        if unread:
            reasons.add("comparison_in_unread_text")
    for kind in {item["kind"] for item in conditions.values()}:
        same_kind = [item for item in conditions.values() if item["kind"] == kind]
        if any("comparator" in item for item in same_kind):
            for item in same_kind:
                if "comparator" not in item:
                    conditions.pop((kind, item.get("text", "")))
    kinds = {item["kind"] for item in conditions.values()}
    reasons |= {"condition_" + kind for kind in kinds}
    if unparsed:
        reasons.add("text_unparsed")
    if parentheticals:
        reasons.add("parenthetical_not_interpreted")

    if form == "unrecognised":
        blocker = "unrecognised"
    elif form == "absence":
        blocker = "absence_rule"
    elif form == "multiple_thresholds":
        blocker = "multiple_thresholds"
    elif reasons & _THRESHOLD_AMBIGUOUS:
        blocker = "threshold_ambiguous"
    elif unparsed:
        blocker = "unread_text"
    elif kinds:
        blocker = "unsupported_conditions"
    elif binding:
        blocker = "binding_incomplete"
    else:
        blocker = "none"

    described.update(
        form=form,
        blocker=blocker,
        reasons=sorted(reasons),
        thresholds=thresholds,
        absence=absence,
        conditions=sorted(
            conditions.values(), key=lambda item: (item["kind"], item.get("text", ""))
        ),
        guidance={name: values for name, values in guidance.items() if values},
        named_for=named_for,
        other_criterion_comparisons=foreign,
        unparsed=unparsed,
        unread_comparisons=sorted(set(unread)),
        text_fully_read=not unparsed,
        binding_complete=bool(thresholds) and not binding,
    )
    return described
