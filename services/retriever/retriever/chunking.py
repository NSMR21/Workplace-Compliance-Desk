"""Structure-aware statutory chunker.

Why not fixed-size chunks: in a statute the exception is stated *separately* from the rule it
qualifies (provisos, Explanations). A 500-token window either glues an unrelated proviso onto a
rule or splits a proviso away from the rule it modifies, and a dense retriever then ranks the
proviso far below the main clause. Here every legal unit becomes its own chunk:

    section -> sub-section -> proviso / Explanation

Each chunk carries:
  * a stable, citable ``clause_id`` such as ``CSS2020:s53(1):proviso2``;
  * its parent (``parent_id``) so the agent can walk from a rule to every unit that modifies it;
  * a context header (statute, status, chapter, section, ordinal, and for provisos the opening
    words of the rule they qualify) that is embedded together with the body, so a question about
    the *rule* can still surface the *proviso*;
  * the legal status of the statute (in_force / repealed) as filterable metadata.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field, asdict

MAX_UNIT_CHARS = 1600          # longer units are split on clause boundaries (a), (b) ...
QUALIFIES_PREVIEW_CHARS = 220  # how much of the qualified rule a proviso header repeats

ORDINALS = ["first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth",
            "ninth", "tenth", "eleventh", "twelfth"]

_RUNNING_HEADS = [
    re.compile(r"THE GAZETTE OF INDIA EXTRAORDINARY"),
    re.compile(r"^\s*SEC\.\s*\d+\]\s*$"),
    re.compile(r"^\s*\[?\s*P\s?ART II"),
    re.compile(r"^\s*\d{1,3}\s*$"),  # bare page numbers
]
_YEAR_REF = re.compile(r"^\s*\d+\s+of\s+\d{4}\.?\s*$")  # gazette margin: "36 of 1963."

SECTION_RE = re.compile(r"^\s*(?:\d{0,2}\s?\[)?(\d{1,3})([A-Z]{0,2})\.\s*(.*)$")
SUBSECTION_RE = re.compile(r"^\s*(?:\d{0,2}\[)?\((\d{1,3}[A-Z]?)\)\s*(.*)$")
PROVISO_RE = re.compile(r"^\s*(?:\d{0,2}\[)?Provided\b")
EXPLANATION_RE = re.compile(r"^\s*(?:\d{0,2}\[)?Explanation\b")
CHAPTER_RE = re.compile(r"^\s*CHAPTER\s+([IVXLC]+[A-Z]?)\s*$")
CLAUSE_RE = re.compile(r"^\s*\(([a-z]{1,4})\)\s")
XREF_RE = re.compile(r"(?<!sub-)\bsections?\s+(\d{1,3}[A-Z]{0,2})\b", re.I)
# A line that ends like this is mid-sentence: a following "(2)" is a reference, not a new unit.
_DANGLING = re.compile(r"(sub-section|section|clause|sub-clause|item|rule|of|and|or|under|in)\s*$", re.I)


@dataclass
class Unit:
    clause_id: str
    doc_id: str
    section: str
    subsection: str | None
    unit_type: str          # section | subsection | proviso | explanation
    ordinal: int            # 1-based within its parent for provisos/explanations
    label: str              # human-readable: "Section 53(1), second proviso"
    parent_id: str | None
    chapter: str | None
    chapter_title: str | None
    section_title: str | None
    body: str
    cross_refs: list[str] = field(default_factory=list)
    part: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


def clean_text(raw: str) -> str:
    text = unicodedata.normalize("NFKC", raw)
    text = text.replace(" ", " ").replace("‐", "-").replace("‑", "-")
    text = text.replace("–", "—").replace("�", "—")
    return text


def _page_lines(page_text: str, layout: str, drop_patterns: list[re.Pattern]) -> list[str]:
    lines = [ln.rstrip() for ln in page_text.splitlines()]
    out: list[str] = []
    for ln in lines:
        if not ln.strip():
            continue
        if any(p.search(ln) for p in _RUNNING_HEADS) or any(p.search(ln) for p in drop_patterns):
            continue
        if layout == "gazette_margin" and _YEAR_REF.match(ln):
            continue
        out.append(ln)
    if layout == "gazette_margin":
        # Marginal notes (section headings, citations) are emitted at the end of each page as a
        # run of short lines with no closing punctuation. Body lines run ~80 chars.
        while out and len(out[-1].strip()) < 40 and not re.search(r"[;:,—]\s*$", out[-1]) \
                and not out[-1].lstrip().startswith(("(", "Provided", "Explanation")):
            out.pop()
    return out


def extract_lines(pages: list[str], layout: str, drop_patterns: list[str] | None = None) -> list[str]:
    pats = [re.compile(p) for p in (drop_patterns or [])]
    lines: list[str] = []
    for p in pages:
        lines.extend(_page_lines(clean_text(p), layout, pats))
    return lines


def _join(lines: list[str]) -> str:
    """Re-flow wrapped lines; repair end-of-line hyphenation ("sub-\nsection")."""
    text = ""
    for ln in lines:
        ln = ln.strip()
        if not text:
            text = ln
        elif text.endswith("-") and not text.endswith(" -"):
            text = text + ln
        else:
            text = text + " " + ln
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _sec_key(num: str, suffix: str) -> tuple[int, str]:
    return int(num), suffix


def split_sections(lines: list[str], body_start: str | None, occurrence: int = 1,
                   body_end: str | None = None):
    """Yield (section_no, chapter, chapter_title, section_lines).

    Section starts are accepted only in ascending order, which rejects list items such as the
    "1. The Employee's Compensation Act, 1923;" schedule inside s.164.
    """
    start = 0
    if body_start:
        pat = re.compile(body_start)
        hits = [i for i, ln in enumerate(lines) if pat.search(ln)]
        if len(hits) >= occurrence:
            start = hits[occurrence - 1]
    lines = lines[start:]
    if body_end:
        end_pat = re.compile(body_end)
        for i, ln in enumerate(lines):
            if end_pat.search(ln):
                lines = lines[:i]
                break

    sections: list[tuple[str, str | None, str | None, list[str]]] = []
    chapter = chapter_title = None
    pending_chapter_title = False
    last: tuple[int, str] = (0, "")
    cur_no = None
    cur_lines: list[str] = []
    cur_chapter = cur_chapter_title = None

    for ln in lines:
        m_ch = CHAPTER_RE.match(ln)
        if m_ch:
            chapter, chapter_title, pending_chapter_title = m_ch.group(1), None, True
            continue
        if pending_chapter_title:
            if ln.strip().isupper() and len(ln.strip()) < 90:
                chapter_title = (chapter_title + " " if chapter_title else "") + ln.strip()
                continue
            pending_chapter_title = False

        m = SECTION_RE.match(ln)
        if m:
            key = _sec_key(m.group(1), m.group(2))
            rest = m.group(3)
            looks_like_heading = bool(
                rest.startswith(("(1)", "—", "(")) or "—" in rest[:140]
                or (rest[:1].isupper() and len(rest) > 3)
            )
            in_order = (key[0] == last[0] and key[1] > last[1]) or (key[0] == last[0] + 1) or \
                       (last[0] < key[0] <= last[0] + 3 and ("—" in rest[:140] or rest.startswith("(1)")))
            if looks_like_heading and in_order:
                if cur_no is not None:
                    sections.append((cur_no, cur_chapter, cur_chapter_title, cur_lines))
                cur_no = f"{key[0]}{key[1]}"
                cur_lines = [ln]
                cur_chapter, cur_chapter_title = chapter, chapter_title
                last = key
                continue
        if cur_no is not None:
            cur_lines.append(ln)
    if cur_no is not None:
        sections.append((cur_no, cur_chapter, cur_chapter_title, cur_lines))
    return sections


def _section_title(first_line: str) -> tuple[str | None, str]:
    """For inline-heading layouts: '4. Payment of gratuity.—(1) ...' -> ('Payment of gratuity', rest)."""
    m = SECTION_RE.match(first_line)
    rest = m.group(3) if m else first_line
    t = re.match(r"^([A-Z][^—]{2,140}?)\.?\s*—\s*(.*)$", rest)
    if t and not t.group(1).startswith("("):
        return t.group(1).strip().rstrip("."), t.group(2)
    return None, rest


def split_units(doc_id: str, sec_no: str, chapter, chapter_title, sec_lines: list[str]) -> list[Unit]:
    title, first_rest = _section_title(sec_lines[0])
    body_lines = [first_rest] + sec_lines[1:]

    # Partition lines into raw units.
    raw: list[tuple[str, str | None, list[str]]] = []  # (type, subsection, lines)
    cur_type, cur_sub, cur = "section", None, []
    expected_sub = 1
    prev_line = ""
    for ln in body_lines:
        dangling = bool(_DANGLING.search(prev_line))
        m_sub = SUBSECTION_RE.match(ln)
        if m_sub and not dangling and re.match(r"^\d+", m_sub.group(1)) \
                and int(re.match(r"^\d+", m_sub.group(1)).group()) in (expected_sub, expected_sub - 1 + 1):
            if cur:
                raw.append((cur_type, cur_sub, cur))
            cur_type, cur_sub, cur = "subsection", m_sub.group(1), [ln]
            expected_sub = int(re.match(r"^\d+", m_sub.group(1)).group()) + 1
        elif PROVISO_RE.match(ln) and not dangling:
            if cur:
                raw.append((cur_type, cur_sub, cur))
            cur_type, cur = "proviso", [ln]
        elif EXPLANATION_RE.match(ln) and not dangling:
            if cur:
                raw.append((cur_type, cur_sub, cur))
            cur_type, cur = "explanation", [ln]
        else:
            cur.append(ln)
        prev_line = ln
    if cur:
        raw.append((cur_type, cur_sub, cur))

    units: list[Unit] = []
    sec_id = f"{doc_id}:s{sec_no}"
    counters: dict[tuple[str | None, str], int] = {}
    rule_text: dict[str | None, str] = {}
    for utype, sub, lines in raw:
        body = _join(lines)
        if not body:
            continue
        rule_key = sub
        if utype in ("section", "subsection"):
            cid = sec_id if utype == "section" else f"{sec_id}({sub})"
            label = f"Section {sec_no}" + (f"({sub})" if sub else "")
            parent = None if utype == "section" else sec_id
            ordinal = 0
            rule_text[rule_key] = body
        else:
            k = (sub, utype)
            counters[k] = counters.get(k, 0) + 1
            ordinal = counters[k]
            base = f"{sec_id}({sub})" if sub else sec_id
            short = "proviso" if utype == "proviso" else "expl"
            cid = f"{base}:{short}{ordinal}"
            parent = base
            ordword = ORDINALS[ordinal - 1] if ordinal <= len(ORDINALS) else f"#{ordinal}"
            label = f"Section {sec_no}" + (f"({sub})" if sub else "") + f", {ordword} {utype}"
        xrefs = sorted({r.upper() for r in XREF_RE.findall(body) if r.upper() != sec_no})
        units.append(Unit(cid, doc_id, sec_no, sub, utype, ordinal, label, parent, chapter,
                          chapter_title, title, body, xrefs))

    # Split very long units (e.g. long definition lists) on clause boundaries.
    final: list[Unit] = []
    for u in units:
        if len(u.body) <= MAX_UNIT_CHARS:
            final.append(u)
            continue
        parts = re.split(r"(?=\s\([a-z]{1,4}\)\s)", u.body)
        lead = parts[0]
        buf, j = lead, 0
        for p in parts[1:]:
            if len(buf) + len(p) > MAX_UNIT_CHARS and buf != lead:
                j += 1
                final.append(_part(u, buf, j))
                buf = lead[:300] + " …" + p
            else:
                buf += p
        j += 1
        final.append(_part(u, buf, j))
    # Hard fallback: a unit with no clause boundaries is cut on sentence/semicolon boundaries.
    capped: list[Unit] = []
    for u in final:
        if len(u.body) <= MAX_UNIT_CHARS * 1.5:
            capped.append(u)
            continue
        pieces = re.split(r"(?<=[;:.])\s+", u.body)
        buf, j = "", 0
        for pc in pieces:
            if buf and len(buf) + len(pc) > MAX_UNIT_CHARS:
                j += 1
                capped.append(_part(u, buf, j))
                buf = pc
            else:
                buf = (buf + " " + pc).strip()
        if buf:
            capped.append(_part(u, buf, j + 1))
    final = capped
    # Remember what each proviso/explanation qualifies (used in its embedding header).
    for u in final:
        u._qualifies = rule_text.get(u.subsection) if u.unit_type in ("proviso", "explanation") else None  # type: ignore[attr-defined]
    return final


def _part(u: Unit, body: str, j: int) -> Unit:
    return Unit(f"{u.clause_id}:part{j}", u.doc_id, u.section, u.subsection, u.unit_type, u.ordinal,
                f"{u.label} (part {j})", u.clause_id if u.unit_type != "section" else u.parent_id,
                u.chapter, u.chapter_title, u.section_title, body.strip(), u.cross_refs, j)


def chunk_header(u: Unit, doc: dict) -> str:
    if doc["status"] == "in_force":
        status = f"IN FORCE from {doc.get('in_force_from')}"
    else:
        status = f"REPEALED on {doc.get('repealed_on')} by {doc.get('repealed_by')}"
    parts = [f"{doc['short']} [{status}]"]
    if u.chapter:
        parts.append(f"Chapter {u.chapter}" + (f" ({u.chapter_title.title()})" if u.chapter_title else ""))
    if u.section_title:
        parts.append(f"Section {u.section}: {u.section_title}")
    parts.append(u.label)
    header = " | ".join(parts)
    q = getattr(u, "_qualifies", None)
    if q:
        header += f" | qualifies the rule: \"{q[:QUALIFIES_PREVIEW_CHARS]}...\""
    return header


def build_chunks(doc: dict, pages: list[str]) -> list[dict]:
    lines = extract_lines(pages, doc.get("layout", "inline_heading"), doc.get("drop_lines"))
    sections = split_sections(lines, doc.get("body_start"), doc.get("body_start_occurrence", 1),
                              doc.get("body_end"))
    chunks: list[dict] = []
    seen: set[str] = set()
    for sec_no, ch, ch_title, sec_lines in sections:
        for u in split_units(doc["doc_id"], sec_no, ch, ch_title, sec_lines):
            cid = u.clause_id
            n = 2
            while cid in seen:  # defensive: duplicate numbering after an amendment insert
                cid = f"{u.clause_id}#{n}"
                n += 1
            seen.add(cid)
            header = chunk_header(u, doc)
            content = f"{header}\n{u.body}"
            meta = {
                "clause_id": cid,
                "doc_id": doc["doc_id"],
                "statute": doc["short"],
                "status": doc["status"],
                "in_force_from": doc.get("in_force_from") or "",
                "repealed_on": doc.get("repealed_on") or "",
                "section": u.section,
                "subsection": u.subsection or "",
                "unit_type": u.unit_type,
                "ordinal": u.ordinal,
                "label": u.label,
                "parent_id": u.parent_id or "",
                "chapter": u.chapter or "",
                "chapter_title": u.chapter_title or "",
                "section_title": u.section_title or "",
                "cross_refs": ",".join(u.cross_refs),
                "body": u.body,
                "content_hash": hashlib.sha256(content.encode()).hexdigest()[:16],
            }
            chunks.append({"id": cid, "content": content, "metadata": meta})
    return chunks
