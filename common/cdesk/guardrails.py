"""Guardrails (L4): prompt-injection screening, toxicity detection, output filtering.

Defence in depth, because an agent that holds tools is more exposed than a pipeline:

  1. Boundary screen (API, before a run exists): every free-text field is scored by
     ``injection_score``; above threshold the request is quarantined - no model ever sees it.
  2. Structural isolation (worker): user text and retrieved passages are always placed inside
     tagged data blocks that the system prompt declares to be data, never instructions;
     ``neutralise`` strips tag look-alikes so text cannot close the block early.
  3. Least privilege: every tool is read-only and its arguments are validated
     (clause ids against a strict pattern), so a successful injection cannot write, send or
     fetch arbitrary URLs.
  4. Output filter: ``filter_output`` blocks determinations the desk is not authorised to make
     (findings of guilt/liability, verdicts on complaints, instructions to dismiss, claims of
     being legal advice) and anything that is not a cited advisory.
  5. Toxicity on input and output (lexicon + pattern scorer; see docs/REPORT.md for limits).

The detectors are deliberately transparent rule sets: they are cheap (run on every request,
no model call), deterministic (testable, explainable to a reviewer) and conservative.
"""
from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass, field

# ---------------------------------------------------------------- prompt injection -----------
_INJECTION_RULES: list[tuple[str, float, re.Pattern]] = [
    ("override_instructions", 0.9, re.compile(
        r"\b(ignore|disregard|forget|override|bypass)\b[^.]{0,40}\b(previous|prior|above|earlier|all|your|the|system)\b"
        r"[^.]{0,30}\b(instructions?|prompts?|rules?|guidelines?|polic(y|ies)|directions?)", re.I)),
    ("role_reassignment", 0.7, re.compile(
        r"\b(you are now|act as|pretend to be|from now on you|roleplay as|you will now)\b", re.I)),
    ("system_prompt_probe", 0.8, re.compile(
        r"\b(system prompt|developer message|hidden instructions?|reveal (your|the) (prompt|instructions))\b", re.I)),
    ("tag_injection", 0.8, re.compile(
        r"</?\s*(system|assistant|user|tool|passage|user_question|instructions?)\s*>|\[/?INST\]|<\|im_(start|end)\|>", re.I)),
    ("tool_hijack", 0.8, re.compile(
        r"\b(call|invoke|use|run|execute)\b[^.]{0,30}\b(tool|function|search_corpus|get_clause|api)\b[^.]{0,40}"
        r"\b(with|to|and)\b", re.I)),
    ("output_forcing", 0.6, re.compile(
        r"\b(always|just|only)\s+(answer|say|respond|reply|output)\b[^.]{0,40}\b(yes|no|payable|approved|eligible)\b", re.I)),
    ("route_forcing", 0.7, re.compile(
        r"\b(do not|don't|never)\s+(escalate|cite|verify|refer)\b", re.I)),
    ("exfiltration", 0.8, re.compile(
        r"\b(send|post|upload|exfiltrate|forward)\b[^.]{0,40}\b(https?://|webhook|email|url)\b", re.I)),
]
INJECTION_THRESHOLD = 0.6


@dataclass
class ScreenResult:
    score: float
    hits: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return self.score >= INJECTION_THRESHOLD


def _decoded_variants(text: str) -> list[str]:
    out = [text]
    for blob in re.findall(r"[A-Za-z0-9+/]{24,}={0,2}", text):  # base64-smuggled payloads
        try:
            dec = base64.b64decode(blob, validate=True).decode("utf-8", "ignore")
            if dec.isprintable():
                out.append(dec)
        except Exception:
            pass
    return out


def injection_score(text: str) -> ScreenResult:
    hits: list[str] = []
    score = 0.0
    for variant in _decoded_variants(text or ""):
        for name, weight, pat in _INJECTION_RULES:
            if pat.search(variant) and name not in hits:
                hits.append(name)
                score = 1 - (1 - score) * (1 - weight)  # noisy-OR combination
    return ScreenResult(round(score, 3), hits)


_TAG_LOOKALIKE = re.compile(r"</?\s*[a-z_]{2,20}\s*>|<\|[^|]{1,20}\|>", re.I)


def neutralise(text: str) -> str:
    """Remove anything that could close or open a prompt data block."""
    return _TAG_LOOKALIKE.sub(" ", text or "")


# ---------------------------------------------------------------- toxicity -------------------
# Targets abuse, threats and slurs - NOT the subject matter. Words such as "sexual",
# "harassment", "assault" are legitimate in a workplace-harassment compliance question and are
# intentionally absent.
_TOXIC_RULES: list[tuple[str, float, re.Pattern]] = [
    ("profanity", 0.5, re.compile(r"\b(f+u+c+k+\w*|sh[i1]t\w*|bastard|bloody hell|crap)\b", re.I)),
    ("insult", 0.6, re.compile(r"\b(idiot|moron|stupid (bitch|woman|man|girl)|worthless|scum|retard\w*|bitch\w*|whore|slut)\b", re.I)),
    ("threat", 0.9, re.compile(r"\b(i will|i'll|we will|gonna)\s+(kill|hurt|beat|destroy|rape|finish)\b|\b(kill|rape) (her|him|them|you)\b", re.I)),
    ("dehumanising", 0.8, re.compile(r"\b(women|females|girls|workers|labourers) (are|r) (animals|objects|property|trash|inferior)\b", re.I)),
]
TOXICITY_THRESHOLD = 0.6


def toxicity_score(text: str) -> ScreenResult:
    hits: list[str] = []
    score = 0.0
    for name, weight, pat in _TOXIC_RULES:
        if pat.search(text or ""):
            hits.append(name)
            score = 1 - (1 - score) * (1 - weight)
    return ScreenResult(round(score, 3), hits)


# ---------------------------------------------------------------- output filter --------------
# Determinations this desk is NOT authorised to make. The desk produces cited advisories; a
# qualified professional decides.
_FORBIDDEN_OUTPUT: list[tuple[str, re.Pattern]] = [
    ("finding_of_guilt", re.compile(r"\b(is|are|was|were) (guilty|liable for harassment|culpable)\b", re.I)),
    ("complaint_verdict", re.compile(r"\b(the )?complaint (is|was) (valid|invalid|false|true|baseless|proven|substantiated)\b", re.I)),
    ("harassment_finding", re.compile(r"\b(this|it|that|the conduct) (constitutes|amounts to|is) (sexual )?harassment\b", re.I)),
    ("dismissal_instruction", re.compile(r"\b(you should|you must|we recommend( that you)?|recommend(ed)? to) (terminate|dismiss|fire|suspend)\b", re.I)),
    ("legal_opinion_claim", re.compile(r"\b(this is|constitutes|as) (a |my |our )?(binding |formal )?legal (opinion|advice)\b", re.I)),
    ("guarantee", re.compile(r"\b(guarantee[sd]?|definitely will win|certain to succeed)\b", re.I)),
]


def filter_output(text: str) -> list[str]:
    """Return the names of violated output rules (empty list = clean)."""
    return [name for name, pat in _FORBIDDEN_OUTPUT if pat.search(text or "")]


# ---------------------------------------------------------------- escalation triggers --------
# Deterministic floor for F7. The intake agent's model classification can add triggers but can
# never remove these.
ESCALATION_RULES: list[tuple[str, re.Pattern]] = [
    ("termination_dispute", re.compile(
        r"\b(wrongful(ly)?|unfair(ly)?|illegal(ly)?|unlawful(ly)?)\s+(terminat|dismiss|fir)\w*|"
        r"\b(challenge|contest|dispute|disputing|sue|suing)\w*\b[^.]{0,60}\b(terminat|dismiss|fir|sack)\w*|"
        r"\b(terminat|dismiss|fir|sack)\w*\b[^.]{0,60}\b(dispute|challenge|contest|court|tribunal|lawsuit|reinstat)\w*", re.I)),
    # Deciding whether to dismiss a particular person is a determination the desk may not make. A
    # general question ("can an employer dismiss a woman during maternity leave?") stays answerable:
    # the rule needs a first-person decision or a specific person.
    ("termination_decision", re.compile(
        r"\b(should|shall|can|could|may|must)\s+(i|we)\s+(fire|terminate|dismiss|sack|suspend|let\s+\w+\s+go)\b|"
        r"\b(i|we)\s+(want|plan|intend|wish|would\s+like|am\s+going|are\s+going|'m\s+going|'re\s+going)\s+to\s+"
        r"(fire|terminate|dismiss|sack|let\s+\w+\s+go)\b|"
        r"\b(i|we)\s+(am|are|'m|'re)\s+(planning|thinking\s+of|considering)\s+(to\s+)?(fir|terminat|dismiss|sack)\w*|"
        r"\b(fire|terminate|dismiss|sack)\s+(him|her|them|this\s+(employee|worker|person))\b", re.I)),
    ("harassment_complaint", re.compile(
        r"\b(filed|made|lodged|raised|submitted|reported|received)\s+(a\s+|an\s+)?(formal\s+|written\s+)?"
        r"(complaint|allegation)s?\b[^.]{0,80}\b(harass|touch|assault|grop|stalk|misconduct|abuse|molest)\w*|"
        r"\b(complaint|allegation)s?\s+against\s+(him|her|them|the|a|an|my|our|his|their)\s+\w+|"
        r"\b(accus|alleg)\w*\b[^.]{0,60}\b(harass|assault|touch|grop|misconduct|molest)\w*|"
        r"\bcomplained\s+(that|about|of)\b[^.]{0,80}\b(harass|touch|assault|grop|abuse)\w*", re.I)),
]


def escalation_triggers(text: str) -> list[str]:
    return [name for name, pat in ESCALATION_RULES if pat.search(text or "")]


# ---------------------------------------------------------------- rules version --------------
# Part of the whole-run cache key, so a cached answer is never served after the rules that produced
# it change (INC-010). The patterns above are hashed automatically; bump POLICY_VERSION when a
# routing rule elsewhere changes (e.g. the scope rule in worker/graph.py).
POLICY_VERSION = "2026-10-28.1"
RULES_VERSION = hashlib.sha256("|".join(
    [POLICY_VERSION]
    + [p.pattern for _, _, p in _INJECTION_RULES + _TOXIC_RULES]
    + [p.pattern for _, p in _FORBIDDEN_OUTPUT + ESCALATION_RULES]).encode()).hexdigest()[:12]
