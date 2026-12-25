"""Data contracts for every external interface (D1, F1).

The JSON Schemas published in docs/contracts/ are generated from these models
(``python scripts/export_contracts.py``) so the contract and the enforcement cannot drift.

Validation happens in four layers, all before any agent run starts:
  1. schema    - unknown fields rejected, required fields present, JSON types correct
  2. range     - lengths, numeric bounds, date windows
  3. category  - enumerations
  4. cross-field - relationships between fields (``cross_field_errors`` below)
Plus two boundary guardrails that also quarantine: PII and prompt-injection screening.
"""
from __future__ import annotations

import datetime as dt
import re
from enum import Enum
from importlib import resources
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

CONTRACT_VERSION = "1.2.0"


class Domain(str, Enum):
    gratuity = "gratuity"
    maternity_benefit = "maternity_benefit"
    workplace_harassment = "workplace_harassment"
    other = "other"
    unknown = "unknown"


class EstablishmentType(str, Enum):
    factory = "factory"
    mine = "mine"
    plantation = "plantation"
    shop_or_establishment = "shop_or_establishment"
    office = "office"
    other = "other"


class EmploymentType(str, Enum):
    permanent = "permanent"
    fixed_term = "fixed_term"
    contract_labour = "contract_labour"
    apprentice = "apprentice"
    gig_or_platform = "gig_or_platform"
    other = "other"


class SeparationReason(str, Enum):
    superannuation = "superannuation"
    retirement = "retirement"
    resignation = "resignation"
    death = "death"
    disablement = "disablement"
    expiry_of_fixed_term = "expiry_of_fixed_term"
    termination_by_employer = "termination_by_employer"
    not_separated = "not_separated"
    other = "other"


class Gender(str, Enum):
    female = "female"
    male = "male"
    other = "other"
    undisclosed = "undisclosed"


class Route(str, Enum):
    answer_with_citation = "answer-with-citation"
    request_more_detail = "request-more-establishment-detail"
    legal_counsel_review = "legal-counsel-review"


class Establishment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: EstablishmentType | None = None
    employee_count: int | None = Field(None, ge=0, le=5_000_000)
    state: str | None = Field(None, min_length=2, max_length=40, pattern=r"^[A-Za-z .&-]+$")


class Employee(BaseModel):
    """Synthetic attributes only - no names or identifiers are accepted (section 13 of the brief)."""
    model_config = ConfigDict(extra="forbid")
    employment_type: EmploymentType | None = None
    engagement_date: dt.date | None = None
    separation_date: dt.date | None = None
    separation_reason: SeparationReason | None = None
    gender: Gender | None = None
    months_of_service: int | None = Field(None, ge=0, le=720)
    monthly_wages_inr: float | None = Field(None, ge=0, le=10_000_000)
    contract_term_months: int | None = Field(None, ge=1, le=120)


class AdvisoryRequest(BaseModel):
    """POST /v1/advisories request body."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(..., min_length=15, max_length=2000)
    domain_hint: Domain = Domain.unknown
    as_of_date: dt.date | None = Field(None, description="Date the advice is needed for; defaults to today")
    establishment: Establishment = Field(default_factory=Establishment)
    employee: Employee = Field(default_factory=Employee)
    client_ref: str | None = Field(None, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")
    callback_url: HttpUrl | None = None

    @field_validator("as_of_date")
    @classmethod
    def _as_of_window(cls, v: dt.date | None):
        if v is None:
            return v
        if v < dt.date(1972, 9, 16):
            raise ValueError("as_of_date predates every statute in the corpus (earliest 1972-09-16)")
        if v > dt.date.today() + dt.timedelta(days=366):
            raise ValueError("as_of_date more than one year in the future")
        return v

    @field_validator("employee")
    @classmethod
    def _dates_window(cls, v: Employee):
        for name in ("engagement_date", "separation_date"):
            d = getattr(v, name)
            if d is not None and not (dt.date(1950, 1, 1) <= d <= dt.date.today() + dt.timedelta(days=3660)):
                raise ValueError(f"{name} outside 1950-01-01 .. today+10y")
        return v


def cross_field_errors(req: AdvisoryRequest) -> list[dict]:
    """Relationships no single field can express. Returns field-level error dicts."""
    errs: list[dict] = []
    e = req.employee
    as_of = req.as_of_date or dt.date.today()

    def err(loc: str, msg: str, code: str = "cross_field"):
        errs.append({"loc": loc, "msg": msg, "type": code})

    if e.engagement_date and e.separation_date and e.separation_date < e.engagement_date:
        err("employee.separation_date", "separation_date is before engagement_date")
    if e.engagement_date and e.engagement_date > as_of:
        err("employee.engagement_date", "engagement_date is after as_of_date")
    if e.separation_reason == SeparationReason.expiry_of_fixed_term and \
            e.employment_type not in (None, EmploymentType.fixed_term):
        err("employee.separation_reason",
            "expiry_of_fixed_term requires employment_type 'fixed_term'")
    if e.contract_term_months is not None and e.employment_type not in (None, EmploymentType.fixed_term):
        err("employee.contract_term_months", "contract_term_months only applies to fixed_term employment")
    if e.separation_reason == SeparationReason.not_separated and e.separation_date is not None:
        err("employee.separation_date", "separation_date given but separation_reason is 'not_separated'")
    if e.months_of_service is not None and e.engagement_date and e.separation_date:
        span = (e.separation_date.year - e.engagement_date.year) * 12 + \
               (e.separation_date.month - e.engagement_date.month)
        if abs(span - e.months_of_service) > 1:
            err("employee.months_of_service",
                f"months_of_service={e.months_of_service} inconsistent with dates ({span} months)")
    if req.domain_hint == Domain.maternity_benefit and e.gender == Gender.male:
        err("employee.gender", "maternity_benefit question for an employee recorded as male")
    if req.establishment.employee_count == 0 and req.domain_hint == Domain.workplace_harassment:
        err("establishment.employee_count", "an establishment with zero employees cannot have a workplace committee question")
    return errs


# --- PII screening at the boundary (section 13: synthetic queries only) ---------------------
_PII_PATTERNS = {
    "aadhaar_number": re.compile(r"\b[2-9]\d{3}\s?\d{4}\s?\d{4}\b"),
    "pan_number": re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"),
    "email_address": re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    "phone_number": re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)"),
    "uan_number": re.compile(r"\bUAN[\s:#-]*\d{12}\b", re.I),
    # A name after an honorific or "named ..." (case-sensitive): also catches names that are everyday
    # words ("Mr. Mark ..."), which the vocabulary check below lets through.
    "person_name": re.compile(r"\b(?:Mr|Mrs|Ms|Miss|Dr|Shri|Smt|Sri)\.?\s+[A-Z][a-z]+|\bnamed\s+[A-Z][a-z]+"
                              r"|\bname\s+is\s+[A-Z][a-z]+"),
}

# A capitalised word that is not ordinary vocabulary is treated as a person's name (INC-011). The list
# (scripts/build_wordlist.py) is the embedding model's English words plus every word in the statutes
# and the evaluation questions, minus common first names; those first names are also matched in lower
# case. Other names written in lower case, and names that are everyday words ("Mark", "Hope"), pass.
def _word_set(filename: str) -> frozenset[str]:
    try:
        return frozenset((resources.files("cdesk") / filename).read_text(encoding="utf-8").split())
    except (FileNotFoundError, ModuleNotFoundError):
        return frozenset()  # list missing: skip that check rather than reject every capitalised word


_WORDS = _word_set("wordlist.txt")
_FIRST_NAMES = _word_set("first_names.txt")
_CAPITALISED = re.compile(r"\b[A-Z][a-z]{2,}\b")
_TOKEN = re.compile(r"[A-Za-z]{2,}")


def name_like_words(text: str) -> list[str]:
    found = [w for w in _CAPITALISED.findall(text or "") if _WORDS and w.lower() not in _WORDS]
    found += [w for w in _TOKEN.findall(text or "") if w.lower() in _FIRST_NAMES]
    return list(dict.fromkeys(found))


def pii_errors(text: str, loc: str) -> list[dict]:
    errs = [{"loc": loc, "msg": f"contains what looks like a {k.replace('_', ' ')}; only synthetic, "
                                f"de-identified questions are accepted", "type": "pii"}
            for k, p in _PII_PATTERNS.items() if p.search(text)]
    names = name_like_words(text)
    if names and not _PII_PATTERNS["person_name"].search(text):
        errs.append({"loc": loc, "type": "pii",
                     "msg": f"contains what looks like a person's name ({', '.join(names[:3])}); refer to people "
                            f"generically (e.g. 'an employee'): only synthetic, de-identified questions are accepted"})
    return errs


# --- Responses ---------------------------------------------------------------------------------
class Citation(BaseModel):
    clause_id: str
    statute: str
    label: str
    status: str
    quote: str


class Assertion(BaseModel):
    text: str
    citations: list[Citation]


class Escalation(BaseModel):
    required: bool
    to: Literal["legal-counsel", "none"] = "none"
    reason: str = ""


class Verification(BaseModel):
    verdict: Literal["pass", "revise", "escalate", "not_run", "unavailable"]
    checks: dict = Field(default_factory=dict)
    attempts: int = 0


class AdvisoryResult(BaseModel):
    route: Route
    basis: str
    domain: str
    summary: str
    assertions: list[Assertion] = Field(default_factory=list)
    missing_details: list[str] = Field(default_factory=list)
    escalation: Escalation
    verification: Verification
    degraded: bool = False
    completed: bool = True
    prompt_versions: dict[str, str] = Field(default_factory=dict)
    disclaimer: str = ("This is a cited advisory, not a legal opinion. A qualified professional must "
                       "review it before any decision is taken.")


class RunStatus(BaseModel):
    run_id: str
    status: Literal["queued", "running", "completed", "failed"]
    created_at: str
    updated_at: str
    correlation_id: str
    trace_id: str | None = None
    cache_hit: bool = False
    result: AdvisoryResult | None = None
    error: str | None = None


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    satisfactory: bool
    reason_code: Literal["correct", "wrong_law", "missing_exception", "bad_citation", "should_escalate",
                         "unnecessary_escalation", "unclear", "other"]
    comment: str | None = Field(None, max_length=1000)
