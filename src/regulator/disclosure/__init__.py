"""Server-owned projection session. No client-selected level or storage path."""

import json
import secrets
from dataclasses import asdict, replace
from uuid import UUID, uuid4, uuid5

from ..contracts import DagNode, Evidence, Feedback, Watermark
from ..errors import Refusal
from ..folding import Branch, compare_conditions, digest
from ..library import ArchivedEvidence
from ..regulation.memory import Memory
from ..regulation.policy import BUDGET, Controller
from .constraints import advisory, compare_branches, qualify, read_pyramid, same_decision

PAGE_LIMIT = 16384


def _dump(obj):
    return obj.model_dump(mode="json")


def _remember(mapping, k, v, limit=64):
    if len(mapping) >= limit:
        del mapping[next(iter(mapping))]
    mapping[k] = v


def _summary(p):
    return str(uuid5(p.artifact_id, "summary"))


def _choices(p):
    result = {"1": _summary(p)}
    for layer, ptr in [(2, p.lod2), (3, p.lod3), (4, p.lod4)]:
        if ptr:
            result[str(layer)] = str(ptr.node_id)
    return result


def _bounded(page):
    if len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()) > PAGE_LIMIT:
        raise Refusal("page_limit", 413)
    return page


class Reader:
    """Single local user/session. Session state and bearer capabilities never go into SQLite."""

    def __init__(self, library, profile):
        self.lib = library
        self.db = library.db
        self.clock = library.clock
        self.profile = UUID(str(profile))
        self.memory = Memory(self.db, self.clock)
        self.control = Controller(self.clock)
        self.exposures = {}
        self.cursors = {}
        self.grants = {}
        self.branch = None
        self.version = None
        self.delta = None
        self.hold = None
        self.comparison = None
        self.closed = False
        self.assist = None

    def binding(self, p):
        return self.branch.scope, self.version, p.artifact_id, self.control.generation

    def matches(self, binding):
        with self.db.lock:
            if self.closed or not self.branch or self.control.current.locked:
                return False
            if (
                self.branch.scope,
                self.lib.fold.diff(self.branch).revision,
                self.control.generation,
            ) != (binding[0], binding[1], binding[3]):
                return False
            try:
                row = self.lib.row(self.branch.scope, binding[2])
                return bool(row["visible_hash"] and row["raw_hash"])
            except Refusal:
                return False

    def close(self):
        with self.db.lock:
            self.closed = True
            self.assist = None
            self.grants.clear()
            self.cursors.clear()
            self.exposures.clear()

    def select(self, domain, topic):
        with self.db.lock:
            self._open()
            new = Branch(self.profile, domain, topic, "reader", "default")
            if self.branch != new:
                self.assist = None
                self.grants.clear()
                self.cursors.clear()
                self.exposures.clear()
                self.branch = new
                self.hold = None
                self.version = None
            return self.view()

    def _open(self):
        if self.closed:
            raise Refusal("session_closed", 403)

    def _refresh(self):
        self._open()
        b = self.branch
        if not b:
            raise Refusal("no_selection", 409)
        delta = self.lib.fold.diff(b)
        self.delta = delta
        if self.version != delta.revision:
            self.assist = None
            self.grants.clear()
            self.cursors.clear()
            self.exposures.clear()
            self.version = delta.revision
            self.hold = None
        card = self.memory.state(self.profile, b.domain)
        try:
            self.comparison = None
            rows = self.lib.heads(b)
            if not rows:
                self.control.configure(b.domain, card.baseline_level, 0.0, status="withdrawn")
                return [], None, card, delta
            report = self.lib.report(b)
        except Refusal:
            self.control.configure(b.domain, card.baseline_level, 1.0, status="corrupt")
            raise
        pyramids = [read_pyramid(r["pyramid"]) for _, r, _ in rows]
        active = [p for p in pyramids if p.mark.status != "draft"]
        self.comparison = compare_branches(active)
        overlay = self.assist
        if overlay:
            if self.matches(overlay.binding):
                report = overlay.merge(report)
            else:
                self.assist = None
        status = (
            "draft"
            if not active
            else "disputed"
            if "conflict" in report.flags
            else "withdrawn"
            if any(p.mark.status == "withdrawn" for p in active)
            else (
                "provisional"
                if self.comparison or any(p.mark.status == "provisional" for p in active)
                else "converged"
            )
        )
        base = card.baseline_level
        if self.hold is not None:
            base = min(base, self.hold)
        self.control.configure(
            b.domain,
            base,
            report.score,
            status=status,
            partial=report.coverage < 1,
            red=any(p.mark.risk == "red" for p in pyramids),
        )
        return active or pyramids, report, card, delta

    def _validate_decision(self, decision):
        current = self.control.tick()
        if current.level < decision.level or current.locked and not decision.locked:
            raise Refusal("policy_changed", 409)
        return current

    def _nodes(self, p, layer, offset, limit):
        result = []
        rows = self.db.conn.execute(
            """SELECT data FROM nodes WHERE artifact=? AND layer=?
            AND pos>=? ORDER BY pos LIMIT ?""",
            (str(p.artifact_id), layer, offset, limit),
        ).fetchall()
        for row in rows:
            if layer == 2:
                node = DagNode.model_validate_json(row[0])
                result.append(
                    {
                        **_dump(node.claim),
                        "depends_on": [str(v) for v in node.depends_on],
                        "evidence_ids": [str(v) for v in node.evidence_ids],
                    }
                )
            else:
                r = self.lib.row(self.branch.scope, p.artifact_id, p.revision)
                if r["visible_hash"]:
                    evidence = Evidence.model_validate_json(row[0])
                    text = self.lib.visible_range(r, evidence.span)
                else:
                    cached = ArchivedEvidence.model_validate_json(row[0])
                    text = cached.verified()
                    evidence = Evidence.model_validate(
                        cached.model_dump(exclude={"excerpt", "checksum"})
                    )
                result.append({**_dump(evidence), "text": text, "role": "evidence"})
        return result

    def _evidence(self, p, offset, limit):
        """Rank verified IDs only. Direct lookups always use the stored ordinal."""
        overlay = self.assist
        if not overlay or not overlay.evidence or overlay.binding != self.binding(p):
            return self._nodes(p, 3, offset, limit)
        positions = {
            r["id"]: r["pos"]
            for r in self.db.conn.execute(
                "SELECT pos,id FROM nodes WHERE artifact=? AND layer=3 ORDER BY pos LIMIT 64",
                (str(p.artifact_id),),
            )
        }
        ordered = list(dict.fromkeys((*overlay.evidence, *positions)))
        return [
            node
            for key in ordered[offset : offset + limit]
            for node in self._nodes(p, 3, positions[key], 1)
        ]

    def _expose(self, p, card):
        if p.mark.status != "converged" or self.control.status != "converged":
            return None
        eid = uuid4()
        fingerprint = digest(" ".join(p.lod1[0].text.casefold().split()))
        _remember(
            self.exposures,
            eid,
            (p.artifact_id, p.revision, self.version, card.state_version, fingerprint),
        )
        return str(eid)

    def maintain(self):
        """Recompute time-window features and recall away from the sample path."""
        with self.db.lock:
            self.lib.sweep()
            if self.branch and not self.closed:
                self._refresh()

    def view(self, *, branch_offset=0, preview_level=None):
        with self.db.lock:
            preview = preview_level is not None
            if preview:
                self._open()
                if not self.branch or type(preview_level) is not int or preview_level not in BUDGET:
                    raise Refusal("invalid_preview")
                delta = self.lib.fold.diff(self.branch)
                if self.version != delta.revision:
                    raise Refusal("wrong_version", 409)
                card = self.memory.state(self.profile, self.branch.domain)
                all_p = [read_pyramid(r["pyramid"]) for _, r, _ in self.lib.heads(self.branch)]
                entries = [p for p in all_p if p.mark.status != "draft"] or all_p
                report = self.lib.report(self.branch) if entries else None
                if self.assist and report and self.matches(self.assist.binding):
                    report = self.assist.merge(report)
                actual = self.control.current
                level = min(preview_level, actual.ceiling)
                if report and report.score >= 0.8:
                    level = min(level, 2)
                lod, cap, branches = BUDGET[level]
                d = replace(actual, level=level, lod=lod, chunk_cap=cap, branch_cap=branches)
            else:
                entries, report, card, delta = self._refresh()
                d = self.control.tick()
            items = []
            links = []
            comparison = self.comparison
            disputed = self.control.status == "disputed"
            selected = []
            if branch_offset and (d.locked or not 0 <= branch_offset < len(entries)):
                raise Refusal("invalid_branch", 409)
            entries = entries[branch_offset:] + entries[:branch_offset]
            if not entries:
                ids = [
                    row[0].split("/")[0]
                    for row in self.db.conn.execute(
                        "SELECT name FROM branches WHERE scope=? ORDER BY name",
                        (self.branch.scope,),
                    )
                ]
                mark = Watermark(
                    source_ids=sorted(set(ids)),
                    confidence=None,
                    confidence_kind="unknown",
                    risk="red",
                    status="withdrawn",
                )
                items.append(
                    {"text": "暂无可用结论或内容已撤回", "role": "status", "mark": _dump(mark)}
                )
            for p in entries:
                lead = p.lod0 if d.lod == 0 else p.lod1[0]
                previous = next(
                    (
                        items[i]
                        for i, other in enumerate(selected)
                        if same_decision(p, other)
                        and compare_conditions(p.conditions, other.conditions) == "same"
                    ),
                    None,
                )
                if previous is not None:
                    mark = previous["mark"]
                    mark["source_ids"] = sorted(set(mark["source_ids"] + p.mark.source_ids))
                    if mark["confidence"] is None or p.mark.confidence is None:
                        mark.update(confidence=None, confidence_kind="unknown")
                    else:
                        mark["confidence"] = min(mark["confidence"], p.mark.confidence)
                    mark["risk"] = max(
                        (mark["risk"], p.mark.risk), key=["green", "amber", "red"].index
                    )
                    continue
                if len(links) >= d.branch_cap:
                    continue
                selected.append(p)
                items.append(_dump(lead))
                links.append(
                    {
                        "artifact_id": str(p.artifact_id),
                        "revision": p.revision,
                        "nodes": {} if preview else _choices(p),
                        "exposure_id": self._expose(p, card)
                        if not preview and lead.role != "status"
                        else None,
                    }
                )
            if disputed or comparison:
                ids = sorted({src for p in entries for src in p.mark.source_ids})
                risk = Watermark(
                    source_ids=ids,
                    confidence=None,
                    confidence_kind="unknown",
                    risk="red" if disputed else "amber",
                    status="disputed" if disputed else "provisional",
                )
                title = "存在分歧，需核对各方依据"
                if comparison and (not disputed or comparison.relation == "conflict"):
                    title = comparison.warning
                items = [{"text": title, "role": "status", "mark": _dump(risk)}]
                detail = (
                    comparison.detail() if comparison else {"text": "涉及来源 " + " / ".join(ids)}
                )
                if d.level > 1:
                    items.append({**detail, "role": "uncertainty", "mark": _dump(risk)})
                elif comparison and detail["spans"]:
                    # Keep a one-unit landing, including both sides when they fit.
                    summary = (
                        ("互斥" if comparison.relation == "conflict" else "条件不同")
                        + " · "
                        + detail["text"]
                    )
                    if len(summary.encode()) <= 96:
                        items[0].update(text=summary, spans=detail["spans"])
            elif entries and d.lod:
                p = entries[0]
                extras = sorted(
                    p.lod1[1:], key=lambda x: (x.text not in p.conditions, x.role != "uncertainty")
                )
                items.extend(_dump(x) for x in extras[: d.chunk_cap - len(items)])
                if d.lod >= 2 and p.lod2 and len(items) < d.chunk_cap:
                    for node in self._nodes(p, 2, 0, d.chunk_cap):
                        if node["depends_on"]:
                            for i, item in enumerate(items):
                                if item.get("node_id") == node["node_id"]:
                                    items[i] = {**node, "mark": item["mark"]}
                if d.lod >= 3 and p.lod3 and len(items) < d.chunk_cap:
                    remaining = d.chunk_cap - len(items)
                    items.extend(self._evidence(p, 0, remaining))
                for candidate, item, link in zip(selected, items, links, strict=False):
                    qualify(items, candidate)
                    if item["role"] == "status":
                        link["exposure_id"] = None
            if preview:
                current = self.control.current
                if current.ceiling < d.level or current.locked and not d.locked:
                    raise Refusal("policy_changed", 409)
            else:
                self._validate_decision(d)
            return _bounded(
                {
                    "advisory": advisory(entries, comparison, disputed),
                    "revision": self.version,
                    "policy": asdict(d),
                    "items": items,
                    "sources": links,
                    "branch_count": len(entries),
                    "branch_offset": branch_offset,
                    "preview": preview,
                    "state_version": card.state_version,
                    "warnings": delta.warnings,
                    "entropy": _dump(report) if report else None,
                }
            )

    def _resolve(self, aid, revision, node):
        entries, _, _, _ = self._refresh()
        self.lib.row(self.branch.scope, aid, revision)
        p = next((p for p in entries if p.artifact_id == aid), None)
        if p is None:
            raise Refusal("unreachable", 403)
        layer = next((int(k) for k, v in _choices(p).items() if v == str(node)), None)
        position = None
        if not layer:
            match = self.db.conn.execute(
                "SELECT layer,pos FROM nodes WHERE artifact=? AND id=?", (str(aid), str(node))
            ).fetchone()
            if not match or match["layer"] not in (2, 3) or str(match["layer"]) not in _choices(p):
                raise Refusal("unreachable", 403)
            layer, position = match
        if self.control.current.locked:
            raise Refusal("collapsed", 403)
        return p, layer, position

    def expand(self, artifact_id: UUID, node_id: UUID, *, expected_revision: int, cursor=None):
        with self.db.lock:
            p, layer, position = self._resolve(artifact_id, expected_revision, node_id)
            d = self.control.current
            identity = (
                artifact_id,
                p.revision,
                str(node_id),
                self.version,
                self.control.generation,
                self.assist.evidence if self.assist and layer == 3 else (),
            )
            offset = 0
            if cursor is not None:
                slot = self.cursors.pop(cursor, None)
                if not slot or slot[0] != identity or self.clock.mono() >= slot[2]:
                    raise Refusal("invalid_cursor", 409)
                offset = slot[1]
            response = {
                "artifact_id": str(artifact_id),
                "revision": p.revision,
                "advisory": advisory([p], self.comparison, self.control.status == "disputed"),
                "layer": layer,
                "mark": _dump(p.mark),
                "policy_seq": d.policy_seq,
                "nodes": _choices(p),
                "items": [],
                "cursor": None,
            }
            if layer == 4:
                ref = p.lod4.ref
                response.update(
                    size_bytes=ref.size_bytes,
                    mime_type=ref.mime_type,
                    warning="原始材料，可能含未收敛草稿",
                    requires_grant=True,
                )
            else:
                if position is not None:
                    data = self._nodes(p, layer, position, 1)
                    total = 1
                elif layer == 1:
                    data = [_dump(x) for x in p.lod1[offset : offset + d.chunk_cap]]
                    total = len(p.lod1)
                else:
                    data = (
                        self._evidence(p, offset, d.chunk_cap)
                        if layer == 3
                        else self._nodes(p, layer, offset, d.chunk_cap)
                    )
                    total = (p.lod2 if layer == 2 else p.lod3).count
                for item in data:
                    response["items"].append(item)
                    if len(json.dumps(response, ensure_ascii=False).encode()) > PAGE_LIMIT - 256:
                        response["items"].pop()
                        break
                if not response["items"] and offset < total:
                    raise Refusal("page_limit", 413)
                offset += len(response["items"])
                if offset < total:
                    token = secrets.token_urlsafe(24)
                    _remember(self.cursors, token, (identity, offset, self.clock.mono() + 60))
                    response["cursor"] = token
            qualify(response["items"], p)
            if self.control.status == "disputed" or self.comparison:
                # A single source must not lose the cross-source warning on drill-down.
                disputed = self.control.status == "disputed"
                label = dict(
                    risk="red" if disputed else "amber",
                    status="disputed" if disputed else "provisional",
                )
                response["mark"].update(label)
                for item in response["items"]:
                    item["mark"].update(label)
            if layer in (1, 2) and any(
                item.get("role") == "conclusion" for item in response["items"]
            ):
                state = self.memory.state(self.profile, self.branch.domain)
                response.update(
                    exposure_id=self._expose(p, state), state_version=state.state_version
                )
            self._validate_decision(d)
            return _bounded(response)

    def grant(self, aid, node, revision, start, end, *, confirmed=False):
        if confirmed is not True:
            raise Refusal("consent_required", 403)
        with self.db.lock:
            p, layer, _ = self._resolve(aid, revision, node)
            if layer != 4:
                raise Refusal("not_original", 403)
            if (
                type(start) is not int
                or type(end) is not int
                or not 0 <= start < end <= p.lod4.ref.size_bytes
                or end - start > 65536
            ):
                raise Refusal("invalid_range", 416)
            token = secrets.token_urlsafe(32)
            _remember(
                self.grants,
                token,
                (
                    aid,
                    node,
                    revision,
                    start,
                    end,
                    self.version,
                    self.control.generation,
                    self.clock.mono() + 30,
                ),
            )
            return token

    def slice(self, token, aid, node, revision, start, end):
        with self.db.lock:
            self._open()
            grant = self.grants.pop(token, None)
            if (
                not grant
                or grant[:5] != (aid, node, revision, start, end)
                or self.clock.mono() >= grant[-1]
            ):
                raise Refusal("invalid_grant", 403)
            p, layer, _ = self._resolve(aid, revision, node)
            generation = self.control.generation
            if layer != 4 or grant[5:7] != (self.version, generation):
                raise Refusal("invalid_grant", 403)
            content = self.lib.blobs.read("vault", p.lod4.ref, start, end)
            if (
                self.control.tick().locked
                or generation != self.control.generation
                or self.clock.mono() >= grant[-1]
            ):
                raise Refusal("invalid_grant", 403)
            mark = Watermark(
                source_ids=p.mark.source_ids,
                confidence=None,
                confidence_kind="unknown",
                risk="red",
                status="draft",
            )
            return content, mark

    def feedback(self, request: Feedback):
        self._open()
        if request.rating == "OVERLOADED":
            self.control.collapse()
        with self.db.lock:
            old = self.memory.prior(self.profile, request)
            if old:
                return old
            self._refresh()
            record = self.exposures.get(request.exposure_id)
            if not record or record[2] != self.version or record[3] != request.state_version:
                raise Refusal("invalid_exposure", 409)
            row = self.lib.row(self.branch.scope, record[0], record[1])
            p = read_pyramid(row["pyramid"])
            if p.mark.status != "converged" or self.control.status != "converged":
                raise Refusal("not_reviewable", 409)
            state, fresh = self.memory.review(self.profile, self.branch.domain, record[4], request)
            if fresh:
                self.exposures.pop(request.exposure_id, None)
                self.hold = self.control.base if request.rating == "COMFORTABLE" else None
                self.control.reviewed(request.rating, state.baseline_level, record[4])
            return state
