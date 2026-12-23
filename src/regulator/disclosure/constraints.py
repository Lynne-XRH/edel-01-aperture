"""Shared invariants for landing pages, individual nodes and branch drill-down."""

from dataclasses import dataclass
from itertools import combinations

from ..contracts import LodPyramid
from ..engines.offline import decision_key
from ..folding import compare_conditions


def read_pyramid(raw):
    """v0.1.0 did not bind conditions. Never serve those claims as current."""
    p = LodPyramid.model_validate_json(raw)
    if p.ruleset != "offline.1" or p.mark.status in ("withdrawn", "draft"):
        return p
    mark = p.mark
    if mark.status == "converged":
        mark = mark.model_copy(update={"status": "provisional", "risk": "amber"})
    prompt = "旧版摘要缺少条件记录，请重新导入核对"
    notice = p.lod0.model_copy(update={"text": prompt, "role": "status", "mark": mark, "spans": []})
    # Keep the consent-gated original if still present. Do not rescan archived
    # material or silently rewrite a profile's feedback history during an upgrade.
    return p.model_copy(
        update={
            "mark": mark,
            "lod0": notice,
            "lod1": [notice],
            "lod2": None,
            "lod3": None,
            "conditions_complete": False,
        }
    )


def same_decision(left, right):
    return (
        left.lod1[0].role == right.lod1[0].role == "conclusion"
        and decision_key(left) == decision_key(right)
        and left.stance == right.stance
    )


@dataclass(frozen=True)
class Comparison:
    relation: str
    left: LodPyramid
    right: LodPyramid

    @property
    def warning(self):
        return (
            "条件互斥，未形成可执行共识"
            if self.relation == "conflict"
            else "执行条件不同，请逐一核对来源"
        )

    def detail(self):
        """A single attributed comparison, not two open branches. No mid-clause cuts."""
        a, b = self.left, self.right
        left = [
            (t, s)
            for t, s in zip(a.conditions, a.condition_spans, strict=True)
            if t not in b.conditions
        ]
        right = [
            (t, s)
            for t, s in zip(b.conditions, b.condition_spans, strict=True)
            if t not in a.conditions
        ]
        # Prioritize the two conflicting spans, even if they follow shared premises.
        if self.relation == "conflict":
            for x in left:
                for y in right:
                    if compare_conditions((x[0],), (y[0],)) == "conflict":
                        left, right = [x], [y]
                        break
                else:
                    continue
                break
        parts = []
        spans = []
        for p, clauses in [(a, left), (b, right)]:
            label = p.mark.source_ids[0]
            if not clauses:
                parts.append(label + " 无额外条件")
                continue
            text, span = clauses[0]
            parts.append(label + " " + text)
            spans.append(span.model_dump(mode="json"))
        summary = " / ".join(parts)
        if len(summary.encode()) > 256:
            return {"text": "条件较长，请切换来源核对完整前提", "spans": []}
        return {"text": summary, "spans": spans}


def compare_branches(entries):
    """Up to eight heads. Check all pairs before reporting an innocuous difference."""
    difference = None
    for left, right in combinations(entries, 2):
        if not same_decision(left, right):
            continue
        relation = compare_conditions(left.conditions, right.conditions)
        if relation == "conflict":
            return Comparison(relation, left, right)
        if relation == "different" and not difference:
            difference = Comparison(relation, left, right)
    return difference


def advisory(entries, comparison, disputed):
    alerts = []
    if comparison:
        alerts.append(comparison.warning)
    if disputed and (not comparison or comparison.relation != "conflict"):
        alerts.append("存在分歧，需核对各方依据")
    alerts.extend(p.advisory for p in entries if p.advisory)
    return " · ".join(dict.fromkeys(alerts))


def qualify(items, p):
    """Reattach mandatory conditions absent from this particular page.

    LOD 1/DAG pagination, a direct node lookup or a small budget can separate
    the conclusion from its premises. Only add verified, complete excerpts.
    """
    if not p.conditions:
        return
    conclusion = next((x for x in items if x.get("node_id") == str(p.lod1[0].node_id)), None)
    if not conclusion:
        return
    present = {
        s["start"]
        for item in items
        for s in item.get("spans", [])
        if s["view_id"] == str(p.artifact_id)
    }
    missing = [
        (text, span)
        for text, span in zip(p.conditions, p.condition_spans, strict=True)
        if span.start not in present
    ]
    if not missing:
        return
    joined = " ".join([conclusion["text"], *(t for t, _ in missing)])
    if len(joined.encode()) <= 256 and len(conclusion["spans"]) + len(missing) <= 4:
        conclusion["text"] = joined
        conclusion["spans"].extend(s.model_dump(mode="json") for _, s in missing)
    else:
        conclusion.update(role="status", text="必要条件未完整显示，请展开核对前提", spans=[])
