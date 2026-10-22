"""Fact matching: which statutory units mention the facts of this request?

Used by the research agent's ``get_related_provisions`` tool (to rank provisos/Explanations by how
closely their conditions match the request) and by the verifier (to pick which uncited modifiers to
challenge the draft with). This is what turns "here are nine provisos" into "the second proviso
turns on *expiration of fixed term employment*, which is your fact" - the step that a single
embedding search, and a small model reading a long list, both tend to miss.
"""
from __future__ import annotations

import re

# structured request facts -> phrases a provision would use for them
FIELD_TERMS: dict[tuple[str, str], list[str]] = {
    ("employment_type", "fixed_term"): ["fixed term"],
    ("employment_type", "apprentice"): ["apprentice"],
    ("employment_type", "contract_labour"): ["contract labour", "contractor"],
    ("employment_type", "gig_or_platform"): ["gig worker", "platform worker"],
    ("separation_reason", "expiry_of_fixed_term"): ["expiration of fixed term", "fixed term"],
    ("separation_reason", "death"): ["death", "deceased", "dies"],
    ("separation_reason", "disablement"): ["disablement"],
    ("separation_reason", "resignation"): ["resignation"],
    ("separation_reason", "retirement"): ["retirement"],
    ("separation_reason", "superannuation"): ["superannuation"],
    ("separation_reason", "termination_by_employer"): ["terminated", "termination"],
}
_STOP = set("""a an the of and or to in on at for by with from is are was were be been has have had shall may
must can will would should this that these those it its his her their our your we you they he she
what which who whom whose when where how why whether if than then there here any all each every such
not no do does did employee employees employer employers establishment section act code law under
payable entitled gratuity benefit question""".split())


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower().replace("-", " ")).strip()


def request_terms(request: dict) -> list[str]:
    terms: list[str] = []
    emp = request.get("employee") or {}
    for (field, value), phrases in FIELD_TERMS.items():
        if emp.get(field) == value:
            terms += phrases
    words = [w for w in _norm(request.get("question", "")).split() if w not in _STOP and len(w) > 2]
    terms += [f"{a} {b}" for a, b in zip(words, words[1:])]  # content bigrams from the question
    return list(dict.fromkeys(terms))


def fact_matches(text: str, terms: list[str]) -> list[str]:
    t = " " + re.sub(r"\s+", " ", _norm(text)) + " "
    return [term for term in terms if f" {term} " in t]
