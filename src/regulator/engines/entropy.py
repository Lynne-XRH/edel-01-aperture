"""Bounded, reproducible structural measures, computed before display filtering."""

import re
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from ..contracts import EntropyReport

RULES = "offline.1"
TERM = re.compile(
    r"(?<![A-Za-z])(?:[A-Z][A-Z0-9_-]{1,31}|[a-zA-Z][a-zA-Z0-9]*[_-][a-zA-Z0-9_-]{1,30})\b|[《「【`]([^》」】`\n]{1,32})[》」】`]|([\u4e00-\u9fff]{2,12})(?=是指|定义为|指的是)"
)
OPTION = re.compile(
    r"^(?:选项|方案|路径|option|alternative|choice)\s*[A-Z0-9一二三四五六七八九]+[、).：:\s]", re.I
)
BRANCH = re.compile(r"^(?:分支|路线|branch|agent)\s*([a-z0-9一二三四五六七八九]+)", re.I)
CONDITION = re.compile(r"(?:如果|若|前提是|除非|\bif\b|\bunless\b)", re.I)


@dataclass
class Features:
    terms: list[str] = field(default_factory=list)
    max_depth: int = 0
    branches: int = 1
    options: int = 0
    claims: int = 0
    unresolved: int = 0
    confidence: float | None = None
    coverage: float = 1
    flags: list[str] = field(default_factory=list)


def extract(windows, coverage, confidence):
    terms = set()
    branches = set()
    depth = 0
    options = current = 0
    flags = []
    for _, text in windows:
        for match in TERM.finditer(text):
            term = (match[1] or match[2] or match[0]).casefold()
            if len(terms) >= 512 and term not in terms:
                flags.append("term_cap")
                break
            terms.add(term)
        for line in text.splitlines():
            content = line.lstrip()
            if not content:
                continue
            header = re.match("^#{1,6} ", content)
            indent = (len(line) - len(content)) // 2
            depth = max(
                depth, indent, len(CONDITION.findall(content)), header.end() - 2 if header else 0
            )
            if match := BRANCH.match(content):
                branches.add(match[1].casefold())
            if OPTION.match(content):
                current += 1
                options = max(options, current)
            elif not indent:
                current = 0
    if coverage < 1:
        flags.append("partial")
    return Features(
        sorted(terms)[:512],
        depth,
        max(1, len(branches)),
        options,
        confidence=confidence,
        coverage=coverage,
        flags=sorted(set(flags)),
    )


def meter(
    items: list[Features],
    artifact: UUID,
    revision: int,
    at: datetime,
    *,
    known=(),
    version=0,
    flips=0,
    drafts=0,
    conflict=False,
):
    if not items:
        items = [Features(coverage=0, flags=["missing"])]
    terms = set().union(*(item.terms for item in items))
    new = len(terms - {w.casefold() for w in known})
    depth = max(f.max_depth for f in items)
    branches = sum(f.branches for f in items)
    options = max(f.options for f in items)
    claims = sum(f.claims for f in items)
    unresolved = sum(f.unresolved for f in items)
    coverage = min(f.coverage for f in items)
    flags = set().union(*(f.flags for f in items))
    if conflict:
        flags.add("conflict")
    if flips >= 4 or drafts >= 20:
        flags.add("oscillation")
    gap = max(0.5 if f.confidence is None else 1 - f.confidence for f in items)
    n = new / max(1, len(terms))
    d = min(1, depth / 4)
    b = min(1, max(0, branches - 1) / 4)
    o = min(1, max(0, options - 1) / 4)
    u = max(unresolved / max(1, claims), gap, min(1, flips / 4), int("conflict" in flags))
    floor = (
        0.8
        if "oscillation" in flags
        else 0.6
        if coverage < 1 or flags.intersection({"opaque", "term_cap", "partial"})
        else 0
    )
    return EntropyReport(
        artifact_id=artifact,
        revision=revision,
        ruleset=RULES,
        glossary_version=version,
        engine="offline",
        terms=len(terms),
        unfamiliar_terms=new,
        max_depth=depth,
        branches=branches,
        options=options,
        claims=claims,
        unresolved=unresolved,
        flips_10s=flips,
        draft_updates_10s=drafts,
        measured_at=at,
        coverage=coverage,
        novelty=n,
        nesting=d,
        parallelism=b,
        choice_load=o,
        uncertainty=u,
        score=max(floor, round(0.3 * n + 0.15 * d + 0.2 * b + 0.15 * o + 0.2 * u, 12)),
        flags=sorted(flags),
    )
