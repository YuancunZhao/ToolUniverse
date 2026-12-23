"""Notation to search form, for ACMG_search_variant_literature.

Pure: nothing here touches the network or the file system, so every rule about
how an HGVS notation becomes Europe PMC queries is tested offline.

Measured against Europe PMC's search API on 2026-12-22:

    Q197*           376 hits   unquoted, the star is a prefix wildcard
    "Q197*"         146 hits   quoted, something narrower than that
    "p.Gln197*"     HTTP 503 once, then 200 with 7 hits
    "c.589C>T"      108 hits   a quoted phrase keeps ``.`` and ``>`` intact

so an exact form is sent as a quoted phrase, a star form is sent unquoted, and
no star is ever put inside quotes. The same probes showed why nothing is
searched without the gene: bare ``"Q197X"`` has 11 hits and none is about XIAP,
while ``Q197* AND XIAP`` has 6 and ``(XIAP OR BIRC4) AND "c.589C>T"`` has 5.
"""

import re

AA3_TO_AA1 = {
    "Ala": "A",
    "Arg": "R",
    "Asn": "N",
    "Asp": "D",
    "Cys": "C",
    "Gln": "Q",
    "Glu": "E",
    "Gly": "G",
    "His": "H",
    "Ile": "I",
    "Leu": "L",
    "Lys": "K",
    "Met": "M",
    "Phe": "F",
    "Pro": "P",
    "Ser": "S",
    "Thr": "T",
    "Trp": "W",
    "Tyr": "Y",
    "Val": "V",
    "Sec": "U",
    "Pyl": "O",
}
AA1_TO_AA3 = {one: three for three, one in AA3_TO_AA1.items()}
# The words that can follow a position in a protein description. Longest first,
# so "delins" is read before "del".
_TOKENS = sorted(
    [
        *AA3_TO_AA1,
        "Ter",
        "Stop",
        "delins",
        "del",
        "dup",
        "ins",
        "inv",
        "fs",
        "ext",
        "con",
    ],
    key=len,
    reverse=True,
)
_TOKEN = re.compile("|".join(_TOKENS) + r"|\d+|.")
_RESIDUE = r"(?:[A-Z][a-z]{2}|[A-Z])"
# p.Gln197Ter, Q197X, (P.Gln197Ter), p.Arg1733Terfs*17, p.Gly12_Gly13delinsAla
_PROTEIN = re.compile(
    rf"^\s*[( ]*(?:[pP]\.?[( ]*)?({_RESIDUE})(\d+)"
    rf"((?:_{_RESIDUE}\d+)?[A-Za-z0-9*=]*)[) ]*$"
)
# NM_001167.5:c.589C>T, c.589C>T, NC_000023.11:g.123254098C>T
_TRANSCRIPT = re.compile(
    r"^\s*\(?(?:[A-Za-z]{2}_?\d+(?:\.\d+)?t?\d*\s*[:：]?\s*)?([cgmnr])\.\s*(\S+?)\s*\)?\s*$"
)
_SNV = re.compile(r"(\d+)([ACGT])>([ACGT])")

FORMS_PER_CLASS = 12
NOTATIONS_PER_CLASS = 5
MAX_ALIASES = 10

# XIAP was BIRC4 (baculoviral IAP repeat-containing protein 4) until HGNC
# renamed the symbol; the literature and the databases use both.
CURATED_ALIASES = {"XIAP": ("BIRC4",), "BIRC4": ("XIAP",)}

# What turns a gene search into "candidates about variants in this gene". It is
# deliberately general; the specific queries above are what match a variant.
BROADER_TERMS = (
    '(mutation OR variant OR pathogenic OR "case report" OR nonsense '
    'OR frameshift OR missense OR "loss of function")'
)

_GENE_CHARS = re.compile(r"[^A-Za-z0-9 -]")
# No star or question mark: both are Europe PMC wildcards and neither is safe
# inside the quotes a raw phrase is sent in.
_PHRASE_CHARS = re.compile(r"[^A-Za-z0-9._>\- ]")
_BARE_SYMBOL = re.compile(r"^[A-Za-z0-9]+$")


def _translate(remainder, one):
    """The text after the position, rewritten in one- or three-letter style.

    ``Ter``, ``Stop`` and a lone ``*`` are the same stop in either style. A
    later ``*`` (``fs*17``) counts residues and is kept.
    """
    out, pos = [], 0
    while pos < len(remainder):
        token = _TOKEN.match(remainder, pos).group(0)
        pos += len(token)
        if token in ("Ter", "Stop", "X") or (token == "*" and remainder == "*"):
            out.append("X" if one else "Ter")
        elif token in AA3_TO_AA1:
            out.append(AA3_TO_AA1[token] if one else token)
        elif token in AA1_TO_AA3:
            out.append(token if one else AA1_TO_AA3[token])
        else:
            out.append(token)
    return "".join(out)


def protein_forms(notation):
    """``[(form, is_wildcard, star_alternatives)]`` for one protein notation,
    or None when the text is not a protein description."""
    match = _PROTEIN.match(str(notation)) if notation is not None else None
    if match is None:
        return None
    residue, position, remainder = match.groups()
    aa3, aa1 = _translate(residue, one=False), _translate(residue, one=True)
    three = aa3 + position + _translate(remainder, one=False)
    one = aa1 + position + _translate(remainder, one=True)
    stop = remainder in ("Ter", "*", "X", "Stop")
    alt = (
        r"\*|Stop"
        if stop
        else r"\*|fs"
        if remainder.startswith(("Ter", "X"))
        else r"\*"
    )
    forms = [(three, False, None), (f"p.{three}", False, None)]
    forms += [(one, False, None), (f"p.{one}", False, None)]
    if stop:
        one_ter = one[:-1] + "Ter"
        forms += [(one_ter, False, None), (f"p.{one_ter}", False, None)]
    forms += [(f"{aa1}{position}*", True, alt), (f"{aa3}{position}*", True, alt)]
    return forms


def coding_forms(notation):
    """``[(form, is_wildcard, None)]`` for one coding (or genomic) notation,
    or None when the text is not one."""
    match = _TRANSCRIPT.match(str(notation)) if notation is not None else None
    if match is None:
        return None
    letter, change = match.groups()
    forms = [(f"{letter}.{change}", False, None), (change, False, None)]
    snv = _SNV.fullmatch(change)
    if snv:
        forms.append((f"{snv.group(2)}{snv.group(1)}{snv.group(3)}", False, None))
    return forms


def _pattern(form, wildcard, alt):
    body = re.escape(form[:-1] if wildcard else form)
    if wildcard:
        body += f"(?:{alt})"
    return rf"(?<![A-Za-z0-9]){body}(?![A-Za-z0-9])"


def _phrase(text):
    return " ".join(_PHRASE_CHARS.sub("", text).split())


def derive_variant_forms(notations, *, cap=FORMS_PER_CLASS):
    """Search forms for ``{"protein": [...], "coding": [...]}`` notations.

    Returns ``{"protein": [form, ...], "coding": [form, ...], "notes": [...],
    "specs": [...]}``. A spec is ``{"form", "notation", "wildcard", "query",
    "pattern"}``: ``query`` is the clause sent to Europe PMC and ``pattern``
    the regex that finds the same form in a full text. A notation that is not
    HGVS is still searched, as its own quoted phrase, and named in ``notes``.
    At most ``cap`` forms are kept per notation class; the rest are named.
    """
    specs, notes = [], []
    for kind, parse in (("protein", protein_forms), ("coding", coding_forms)):
        kept = 0
        for raw in notations.get(kind) or []:
            parsed = parse(raw)
            if parsed is None:
                text = str(raw).strip()
                phrase = _phrase(text)
                if not phrase:
                    notes.append(
                        f"`{kind}_hgvs` {text!r} has no letters or digits and was not searched."
                    )
                    continue
                notes.append(
                    f"`{kind}_hgvs` {text!r} is not HGVS notation; it was searched only "
                    f'as the quoted phrase "{phrase}".'
                )
                parsed = [(phrase, False, None)]
            for form, wildcard, alt in parsed:
                if kept >= cap:
                    break
                if any(spec["form"] == form for spec in specs):
                    continue
                specs.append(
                    {
                        "form": form,
                        "notation": kind,
                        "wildcard": wildcard,
                        "query": form if wildcard else f'"{form}"',
                        "pattern": _pattern(form, wildcard, alt),
                    }
                )
                kept += 1
        wanted = sum(len(parse(raw) or []) for raw in notations.get(kind) or [])
        if wanted and kept >= cap and wanted > kept:
            notes.append(
                f"`{kind}_hgvs` would give {wanted} search forms; the first {cap} "
                "were kept and the rest were not searched."
            )
    return {
        "protein": [s["form"] for s in specs if s["notation"] == "protein"],
        "coding": [s["form"] for s in specs if s["notation"] == "coding"],
        "notes": notes,
        "specs": specs,
    }


def ordered_specs(specs):
    """Exact forms first, wildcard forms last; protein before coding.

    A wildcard is a prefix match (``Q197*`` also finds Q197del), so an article
    found by an exact form is the stronger candidate and ranks first.
    """
    return sorted(specs, key=lambda s: (s["wildcard"], s["notation"] != "protein"))


def gene_terms(gene, aliases):
    """``(terms, alias_note, notes)``: the gene and its aliases as searched.

    Duplicates (compared without case) are dropped. A symbol keeps letters,
    digits, spaces and hyphens; anything else is removed and the change named.
    """
    notes = []
    clean_gene = " ".join(_GENE_CHARS.sub("", str(gene or "")).split())
    if clean_gene and clean_gene != str(gene).strip():
        notes.append(f"`gene` {str(gene).strip()!r} was searched as {clean_gene!r}.")
    terms = [clean_gene] if clean_gene else []
    seen = {term.casefold() for term in terms}
    for index, raw in enumerate(aliases or []):
        if not isinstance(raw, str):
            notes.append(
                f"`gene_aliases[{index}]` {raw!r} is not text and was not used."
            )
            continue
        text = raw.strip()
        clean = " ".join(_GENE_CHARS.sub("", text).split())
        if not clean:
            notes.append(f"`gene_aliases[{index}]` is empty and was not used.")
            continue
        if clean != text:
            notes.append(f"`gene_aliases[{index}]` {text!r} was searched as {clean!r}.")
        if clean.casefold() in seen:
            continue
        terms.append(clean)
        seen.add(clean.casefold())
    alias_note = None
    for known, partners in CURATED_ALIASES.items():
        if clean_gene.casefold() != known.casefold():
            continue
        for partner in partners:
            if partner.casefold() not in seen:
                terms.append(partner)
                seen.add(partner.casefold())
                alias_note = f"{partner} added automatically (curated {known} alias)."
    return terms, alias_note, notes


def gene_clause(terms):
    """``(XIAP OR BIRC4)``; a symbol with more than letters and digits is quoted."""
    parts = [term if _BARE_SYMBOL.match(term) else f'"{term}"' for term in terms]
    return "(" + " OR ".join(parts) + ")"


def normalize_pmids(values):
    """``(ids, error)``; an id is ``{"id", "kind"}`` with kind ``pmid`` or ``pmcid``.

    A malformed entry is an error rather than something to skip: a dropped PMID
    would read as a PMID that found nothing.
    """
    if values is None:
        return [], None
    if isinstance(values, (str, int)) and not isinstance(values, bool):
        values = [values]
    if not isinstance(values, list):
        return [], "`candidate_pmids` must be a list of PMIDs."
    ids, seen = [], set()
    for index, raw in enumerate(values):
        if isinstance(raw, bool):
            text = repr(raw)
        elif isinstance(raw, int):
            text = str(raw)
        elif isinstance(raw, str):
            text = raw.strip()
        else:
            text = repr(raw)
        pmid = re.fullmatch(r"(?i)(?:PMID\s*[:：]?\s*)?(\d+)", text)
        pmcid = re.fullmatch(r"(?i)(PMC\d+)", text)
        if pmid:
            entry = {"id": pmid.group(1), "kind": "pmid"}
        elif pmcid:
            entry = {"id": pmcid.group(1).upper(), "kind": "pmcid"}
        else:
            return [], (
                f"`candidate_pmids[{index}]` {text!r} is not a PMID (digits, optionally "
                "after 'PMID:') or a PMC id (PMC followed by digits)."
            )
        if entry["id"] in seen:
            continue
        seen.add(entry["id"])
        ids.append(entry)
    return ids, None


def build_query_plan(terms, specs, pmids, *, specific_page_size, broader_page_size):
    """Every query the tool will send, in the order results are ranked.

    Each entry carries ``query_id``, ``tier``, ``form``, ``wildcard``,
    ``query`` and ``page_size``.
    """
    gene = gene_clause(terms)
    plan = []
    for number, entry in enumerate(pmids, 1):
        lookup = (
            f"PMCID:{entry['id']}"
            if entry["kind"] == "pmcid"
            else f"EXT_ID:{entry['id']} AND SRC:MED"
        )
        plan.append(
            {
                "query_id": f"P{number}",
                "tier": "supplied_pmid",
                "form": None,
                "wildcard": False,
                "query": lookup,
                "page_size": 1,
            }
        )
    for number, spec in enumerate(ordered_specs(specs), 1):
        plan.append(
            {
                "query_id": f"S{number}",
                "tier": "specific",
                "form": spec["form"],
                "wildcard": spec["wildcard"],
                "query": f"{gene} AND {spec['query']}",
                "page_size": specific_page_size,
            }
        )
    if broader_page_size:
        plan.append(
            {
                "query_id": "B1",
                "tier": "broader_gene",
                "form": None,
                "wildcard": False,
                "query": f"{gene} AND {BROADER_TERMS}",
                "page_size": broader_page_size,
            }
        )
    return plan
