"""Extractive reading. Only pre-sandboxed, byte-addressable visible views enter here."""

import re
from dataclasses import dataclass, field
from uuid import UUID, uuid5

from ..contracts import (
    Claim,
    DagNode,
    Evidence,
    LodPyramid,
    PageRoot,
    SealedOriginal,
    Span,
    Watermark,
)
from ..errors import Refusal
from .entropy import Features, extract

WINDOW = 65536
DECORATION = re.compile(r"^(?:[-*#•]+\s*|\d+[.)、]\s*)?(?:\*\*)?\s*")
LEAD = re.compile(
    r"^\s*(?:[-*#>]+\s*|\d+[.)、]\s*)?(?:\*\*)?"
    r"(?:最终结论|最终建议|结论|建议|决定|答案|决策|结语|final(?: answer| decision| recommendation)?|recommendation|conclusion|decision|answer|summary)\s*(?:[:：]|是)\s*(?:\*\*)?\s*",
    re.I,
)
# The entropy rules are unchanged. Pyramids have their own extraction revision.
EXTRACTION_RULES = "offline.2"
PREMISE = re.compile(
    r"^(?:必要|关键|执行|发布|生效)?(?:前提|条件|先决条件|要求|原因|因为|假设|依据|基于|权限|范围|适用范围|适用对象|限制条件|"
    r"时间窗口|发布窗口|上线时间|执行时间|发布时段|时间段|对象|阈值)|^(?:required |necessary )?(?:premise|assumption|conditions?|because|"
    r"given|rationale|prerequisite|requirements?|preconditions?|restrictions?|scope|audience|permissions?|window|threshold)\b",
    re.I,
)
# These clauses must travel with the decision, even when the normal premise slot is full.
REQUIRED = re.compile(
    r"仅限|只限|限于|仅对|仅向|只向|只对|仅管理员|仅供|仅在|仅当|仅可|仅允许|只可|只有|只允许|只能|才可|方可|须先|必须|需先|需要先|"
    r"前提是|以.{1,80}为前提|除非|不得|禁止|不允许|不适用|不超过|至少|至多|低于|高于|小于|大于|不少于|不得超过|"
    r"^(?:若|如果|需在|须在|须经|允许|面向|限[为定]|限.{1,48}使用|适用于|工作日|周末|所有用户|全部用户|"
    r"例外|限制|不应|不能|不可)|"
    r"\b(?:only|exclusively|restricted to|limited to|subject to|provided (?:that|the)|unless|requires?|"
    r"must|shall|mandatory|prerequisite|not allowed|forbidden|prohibited|at (?:least|most)|"
    r"no more than|no less than|all users|everyone|below|above|less than|greater than)\b|"
    r"^(?:if|except(?:ion)?|limitation|weekdays?|weekends?)\b|[<>≤≥]=?\s*\d|"
    r"^\d{1,2}(?::\d\d|[点时])\s*(?:到|至|[-~–—]|to)",
    re.I,
)
INCOMPLETE = re.compile(
    r"(?:条件|前提|仅限|除非|须先|必须|限于|适用范围|权限|only if|restricted to|unless|premise|condition|must|scope)"
    r"\s*[:：]?\s*(?:待定|未知|未提供|未说明|未明确|见附件|略|待补充|TBD|unknown|pending|unspecified)?[。.…!?！？\s]*$",
    re.I,
)
PROOF = re.compile(
    r"^(?:数据|测量|证据|实测|测试|依据|实验|观测|evidence|measurement|result|data|test|observation)",
    re.I,
)
LIMIT = re.compile(
    r"(?:例外|反例|限制|但|风险|分歧|疑点|争议|不确定|除非|尚未|未知|仅当|不得|禁止|不能|不应|不可|缺少|不适用|未验证|"
    r"\b(?:exceptions?|except|unless|but|however|disagree|dispute|risk|limitation|uncertainty|unknown|counterexample|not|never|only if|caveat)\b)",
    re.I,
)
COUNTER = re.compile(r"(反例|例外|counterexample|exception|except\b)", re.I)
NO_DISPUTE = re.compile(
    r"(?<!并非)(?<!不是)(?<!并不)(?:并非|并不|没有|并无|不存在|毫无|无|未发现|未见|不存)(?:任何|明显|实质性|意见|的|发生|存在|\s)*"
    r"(?:分歧|冲突|争议|意见相反)|(?:分歧|冲突|争议)(?:已消除|已经解决|已解决|不存在)|"
    r"(?<!not )\b(?:no|without|not in|absence of|free of)\s+(?:any |a |significant |remaining |real )*"
    r"(?:disagreements?|conflicts?|disputes?)\b|\b(?:do|does|did)\s+not\s+disagree\b|"
    r"\b(?:don['’]t|doesn['’]t|didn['’]t)\s+disagree\b",
    re.I,
)
DISPUTE = re.compile(
    r"争议|分歧|冲突|意见相反|\b(?:disagree\w*|conflicts?|conflicting|disputes?|disputed)\b", re.I
)
BACKGROUND = re.compile(
    r"^(?:背景|现状|上下文|我们讨论了|我们考虑了|会上讨论了|有人建议|有人认为|讨论|备选|候选|选项|历史|问题|经过|说明|会议记录|"
    r"background\b|context\b|discussion\b|options?\b|history\b|question\b|we (?:discussed|considered|debated)\b|someone suggested\b)",
    re.I,
)
FINAL_CHOICE = re.compile(
    r"(?:最终|最后|经讨论|综合考虑后|综上)[，,、\s]*(?:我们|团队|双方|大家|小组|一致|还是|决定|确定)*"
    r"(?:选了|选定|选中|选择|选用|采用|决定|敲定|定为|确定|改用|通过|批准|暂停|暂缓|方案.{1,12}胜出)|"
    r"\b(?:ultimately|finally|in the end|after (?:the )?discussion)[, ]+(?:(?:we|they|the team|everyone) )?"
    r"(?:chose|choose|selected|settled on|adopted|decided|picked|opted for|went with)\b|"
    r"\b(?:final (?:choice|selection|decision) (?:is|was)|we (?:have )?decided (?:on|to))\b",
    re.I,
)
CORRECTION = re.compile(
    r"^(?:(?:最终|现|现已|现将|决定|现决定|结论)?(?:(?:更正|修正|更新|勘误|纠正)"
    r"(?:\*\*)?(?=如下|为|决定|[:：,，\s]|$)(?:如下|为|决定)?|改为|改成|改用|更改为|调整为)"
    r"\s*[:：,，]?\s*|"
    r"(?:correction|corrected decision|revision|updated? (?:decision|recommendation)|update|"
    r"amendment|change(?:d)? to|erratum)(?:\*\*)?\s*[:：—-]\s*|instead\b(?!\s+of)[, :：-]*)"
    r"(?:\*\*)?\s*",
    re.I,
)
WITHDRAWAL = re.compile(
    r"^(?:现(?:在|已)?|正式|决定)?(?:撤回|撤销|收回|取消上述|作废)|"
    r"^(?:原|上[述一]|先前|此前|该|本次).{0,18}(?:已撤回|已撤销|作废|失效)|"
    r"^(?:retraction|withdrawal|withdrawn|retract(?:ed)?|withdraw|revoke(?:d)?)\b|"
    r"^(?:(?:we|i) (?:hereby )?(?:retract|withdraw|revoke)|(?:the )?(?:previous|prior|earlier|original)"
    r" .{0,32}(?:withdrawn|retracted|revoked|invalid|void))\b",
    re.I,
)
SENTENCES = re.compile(
    r".+?(?:[。！？!?；;]+|\.(?=\s|$)|\n|(?<=[，,])(?=\s*(?:更正|改为|修正|correction:|update:|instead\b))|$)",
    re.S | re.I,
)
# Separate trailing qualifiers so that the same decision can be compared
# across sources. Keep a leading "unless ..." together with its consequence.
PLAIN_ACTION = re.compile(
    r"^(?:可以|不可以|建议|同意|不得|允许|批准|禁止|暂缓|推迟|"
    r"(?:do not |don't )?(?:deploy|ship|publish|release|export|proceed|approve)\b)",
    re.I,
)
TRAILING = re.compile(
    r"[，,]\s*(?=(?:但)?(?:前提|条件|限制|仅限|限于|只限|仅对|仅在|仅当|只允许|仅允许|"
    r"须先|必须|需先|除非|权限|范围|restricted to|limited to|only if|unless|provided that|scope:))|"
    r"(?<!\s)\s+(?=(?:only if|restricted to|limited to|provided that)\b)",
    re.I,
)
NO = re.compile(
    r"(?:暂缓|拒绝|不予|不要|不能|不可|不应|不得|不建议|不允许|不批准|不支持|不可以|不发布|不上线|禁止|暂停|推迟|暂不|否决|反对|放弃|不通过|撤回|撤销|取消|"
    r"\b(?:do not|cannot|avoid|never|reject|defer|no|stop|delay|hold|postpone|decline|wait|withdraw|cancel|not|prohibited|forbidden|denied|rejected|postponed|cancelled|paused)\b)",
    re.I,
)
YES = re.compile(
    r"(通过|批准|建议|采用|上线|发布|升级|允许|同意|可以|\b(?:approved?|allowed|permitted|adopt|ship|proceed|launch|release|deploy|yes)\b)",
    re.I,
)


def stance(text):
    text = NO_DISPUTE.sub("", text)
    return -1 if NO.search(text) else 1 if YES.search(text) else 0


def decision_key(pyramid: LodPyramid) -> str:
    return " ".join(pyramid.lod1[0].text.casefold().split()).rstrip(".。!！")


def windows(path, size):
    """Three bounded UTF-8 windows. Discard partial edge lines, never their negations."""
    if size == 0:
        return [], 0.0
    with path.open("rb") as stream:
        if size <= 3 * WINDOW:
            return [(0, stream.read(size).decode())], 1.0
        parts = []
        for pos in (0, (size - WINDOW) // 2, size - WINDOW):
            stream.seek(pos)
            view = stream.read(WINDOW)
            lo = 0 if pos == 0 else view.find(b"\n") + 1
            hi = WINDOW if pos + WINDOW == size else view.rfind(b"\n")
            if (not lo and pos) or hi <= lo:
                continue
            parts.append((pos + lo, view[lo:hi].decode()))
    return parts, sum(len(s.encode()) for _, s in parts) / size


@dataclass(frozen=True)
class Sentence:
    start: int
    text: str
    marked: bool = False
    correction: bool = False
    withdrawn: bool = False

    def span(self, aid):
        return Span(view_id=aid, start=self.start, end=self.start + len(self.text.encode()))


def sentences(parts):
    """Track byte offsets after removing structural labels, never rewrite quoted text."""
    for offset, text in parts:
        pos = offset
        for match in SENTENCES.finditer(text):
            raw = match[0]
            stripped = raw.strip()
            start = pos + len(raw[: len(raw) - len(raw.lstrip())].encode())
            pos += len(raw.encode())
            if not stripped:
                continue
            # A list marker or bold label is formatting, not part of the quoted decision.
            indent = DECORATION.match(stripped).end()
            start += len(stripped[:indent].encode())
            stripped = stripped[indent:]
            if not stripped:
                continue
            label = LEAD.match(stripped)
            prefix = label.end() if label else 0
            rest = stripped[prefix:]
            changed = CORRECTION.match(rest)
            if changed:
                prefix += changed.end()
                label2 = LEAD.match(stripped[prefix:])
                if label2:
                    prefix += label2.end()
            body = stripped[prefix:]
            # "We ultimately chose B" should retain its subject, but not a background clause.
            final = FINAL_CHOICE.search(body)
            if final and not (label or changed):
                cut = max((body.rfind(c, 0, final.start()) for c in "，,:："), default=-1)
                if cut >= 0 and BACKGROUND.match(body):
                    # A qualifier inside the background still binds the final choice.
                    context = body[:cut]
                    if REQUIRED.search(context):
                        yield Sentence(start, context)
                    prefix += cut + 1
                    prefix += len(stripped[prefix:]) - len(stripped[prefix:].lstrip())
            subject = stripped[prefix:]
            instead = bool(re.search(r"\binstead[.。!！]?$", subject, re.I))
            marked = bool(label or final or changed or instead)
            withdrawn = bool(WITHDRAWAL.match(subject))
            offset_in_view = start + len(stripped[:prefix].encode())
            if instead and label and "," in subject:
                previous, _, replacement = subject.rpartition(",")
                if stance(previous) and stance(replacement):
                    yield Sentence(offset_in_view, previous, marked=True)
                    new_subject = replacement.lstrip()
                    offset_in_view += len(subject[: -len(new_subject)].encode())
                    subject = new_subject
            boundary = (
                TRAILING.search(subject)
                if not withdrawn and (marked or PLAIN_ACTION.match(subject))
                else None
            )
            if boundary and boundary.start() and not REQUIRED.match(subject):
                lead = subject[: boundary.start()]
                yield Sentence(offset_in_view, lead, marked, bool(changed or instead))
                shift = len(subject[: boundary.end()].encode())
                yield Sentence(offset_in_view + shift, subject[boundary.end() :])
            else:
                yield Sentence(offset_in_view, subject, marked, bool(changed or instead), withdrawn)


@dataclass
class Reading:
    pyramid: LodPyramid
    dag: list[DagNode]
    proofs: list[Evidence]
    features: Features
    stance: int

    def verify(self, visible_size: int):
        p = self.pyramid
        evidence = {item.node_id for item in self.proofs}
        if len(evidence) != len(self.proofs):
            raise Refusal("duplicate_node")
        seen = set()
        spans = [*p.superseded, *p.condition_spans, *(e.span for e in self.proofs)]
        spans.extend(s for claim in (p.lod0, *p.lod1) for s in claim.spans)
        for node in self.dag:
            if (
                node.claim.node_id in seen
                or not set(node.depends_on) <= seen
                or not set(node.evidence_ids) <= evidence
            ):
                raise Refusal("bad_dag")
            spans.extend(node.claim.spans)
            seen.add(node.claim.node_id)
        if any(s.view_id != p.artifact_id or s.end > visible_size for s in spans):
            raise Refusal("foreign_span")
        if p.mark.status in ("draft", "withdrawn") and (self.dag or self.proofs):
            raise Refusal("private_nodes")


@dataclass
class Decision:
    """A bounded set of active clauses, independent of how many drafts preceded it."""

    chosen: Sentence | None = None
    conflict: bool = False
    withdrawn: bool = False
    incomplete: bool = False
    background: bool = False
    corrected: bool = False
    conditions: list[Sentence] = field(default_factory=list)
    limits: list[Sentence] = field(default_factory=list)
    evidence: list[tuple[Sentence, str]] = field(default_factory=list)
    superseded: list[Sentence] = field(default_factory=list)
    conflicting: list[Sentence] = field(default_factory=list)

    def retire(self):
        # Never treat an old proof or counterexample as support for a new decision.
        if self.chosen and self.chosen.text:
            # Qualifiers and evidence attached to a replaced decision expire with it.
            self.superseded.extend(self.conditions)
            self.superseded.append(self.chosen)
            self.conditions.clear()
            self.incomplete = False
        del self.superseded[:-16]
        self.chosen = None
        self.conflict = False
        self.conflicting.clear()
        self.evidence.clear()
        self.limits.clear()
        self.corrected = True

    def require(self, sentence):
        if any(c.text == sentence.text for c in self.conditions):
            return
        if (
            len(sentence.text.encode()) > 256
            or len(self.conditions) >= 8
            or INCOMPLETE.search(sentence.text)
        ):
            self.incomplete = True
        else:
            self.conditions.append(sentence)

    def ingest(self, sentence, features):
        s = sentence.text
        clean = NO_DISPUTE.sub("", s)
        dispute = bool(DISPUTE.search(clean))
        features.claims += 1
        features.unresolved += int(
            dispute or bool(re.search(r"未知|不确定|unknown|uncertain", s, re.I))
        )
        if sentence.withdrawn:
            self.retire()
            self.withdrawn = True
            self.conditions.clear()
            return
        if sentence.correction:
            self.retire()
            self.withdrawn = False
            if not s:
                self.incomplete = True
                return
        if self.withdrawn:
            # A plain observation cannot republish a retracted decision.
            if not sentence.marked:
                return
            self.withdrawn = False
        self.conflict |= dispute
        if not s:
            self.incomplete = True
            return
        is_background = bool(BACKGROUND.match(s))
        proof = PROOF.match(s)
        limit = bool(LIMIT.search(clean))
        premise = bool(PREMISE.match(s))
        requirement = premise or bool(REQUIRED.search(clean))
        if sentence.marked:
            prior = self.chosen
            if prior and not prior.marked and REQUIRED.search(prior.text):
                self.require(prior)
            if prior and prior.marked and prior.text != s:
                self.conflict = True
                if not self.conflicting:
                    self.conflicting.append(prior)
                if len(self.conflicting) < 8:
                    self.conflicting.append(sentence)
            self.chosen = sentence
            if requirement and (INCOMPLETE.search(s) or len(s.encode()) > 256):
                self.incomplete = True
            # Negation within a conclusion belongs to that same decision, not a second claim.
            return
        if is_background:
            self.background = True
            if requirement:
                self.require(sentence)
            return
        if NO_DISPUTE.search(s) and re.fullmatch(r"[ 。.，,双方均各方]*", clean):
            return
        # "Tests must pass" is a precondition, whereas "Evidence: ..." is a quote.
        labelled_proof = proof and s[proof.end() :].lstrip().startswith((":", "："))
        if self.chosen is None and PLAIN_ACTION.match(s) and not self.background:
            self.chosen = sentence
            if requirement and INCOMPLETE.search(s):
                self.incomplete = True
            return
        if requirement and not labelled_proof:
            self.require(sentence)
        elif not self.chosen and not (proof or limit or self.background):
            self.chosen = sentence
        if limit:
            if len(s.encode()) > 256 or len(self.limits) >= 16:
                self.incomplete = True
            elif all(s != x.text for x in self.limits):
                self.limits.append(sentence)
        if (
            (proof or limit or requirement and not premise)
            and len(self.evidence) < 64
            and len(s.encode()) <= 1024
        ):
            self.evidence.append(
                (
                    sentence,
                    "counterexample"
                    if COUNTER.search(s)
                    else "limits"
                    if limit or requirement
                    else "supports",
                )
            )


def compact_excerpts(sentences):
    """Coalesce adjacent, verbatim clauses before applying the four-span cap."""
    groups = []
    for s in sentences:
        if groups and groups[-1].start + len(groups[-1].text.encode()) == s.start:
            previous = groups.pop()
            s = Sentence(previous.start, previous.text + s.text)
        groups.append(s)
    return groups


def distill(parts, coverage, aid: UUID, raw, source, *, confirmed, confidence=None, opaque=False):
    features = extract(parts, coverage, confidence)
    if opaque:
        features.flags.append("opaque")
    decision = Decision()
    for sentence in sentences(parts):
        decision.ingest(sentence, features)
    chosen = decision.chosen
    if decision.conflict:
        features.flags.append("conflict")
    status = "converged" if confirmed else "provisional"
    fallback = None
    advisory = "已更正，旧结论已失效" if decision.corrected else ""
    if opaque:
        fallback = f"二进制对象 · {raw.size_bytes} B"
        status = "provisional"
    elif 0 < coverage < 1 or ("partial" in features.flags and parts):
        fallback = "仅覆盖部分内容，请检查原文"
        status = "provisional"
    elif not features.claims:
        fallback = "暂无可发布结论"
        status = "draft"
    elif decision.withdrawn:
        advisory = "已撤回，旧结论已失效"
        fallback = "已撤回"
        status = "withdrawn"
    elif decision.conflict:
        fallback = "存在分歧，需核对各方依据"
        status = "disputed"
    elif decision.incomplete or not chosen or len(chosen.text.encode()) > 256:
        fallback = (
            "需查看条件，暂不下结论"
            if decision.incomplete or chosen
            else "未找到明确决定，请核对原文"
        )
        status = "provisional"
    limits = decision.limits
    conditions = decision.conditions
    if status in ("draft", "withdrawn"):
        limits = []
        conditions = []
    risk = (
        "red"
        if status in ("disputed", "withdrawn")
        else "green"
        if status == "converged" and (confidence or 0) >= 0.8 and not limits and source != "paste"
        else "amber"
    )
    mark = Watermark(
        source_ids=[source],
        confidence=confidence,
        confidence_kind="unknown" if confidence is None else "declared",
        risk=risk,
        status=status,
    )

    def claim(sent, role):
        return Claim(
            node_id=uuid5(aid, f"{sent.start}:{role}"),
            role=role,
            text=sent.text,
            mark=mark,
            spans=[sent.span(aid)],
        )

    def notice(text):
        return Claim(node_id=uuid5(aid, text), role="status", text=text, mark=mark, spans=[])

    lead = notice(fallback) if fallback else claim(chosen, "conclusion")
    relevant = sorted(
        (s for s in limits if s not in conditions),
        key=lambda s: (not bool(DISPUTE.search(s.text)), not bool(COUNTER.search(s.text)), s.start),
    )
    primary = [lead]
    if decision.conflicting:
        for item in decision.conflicting[:2]:
            if len(item.text.encode()) <= 256:
                primary.append(claim(item, "uncertainty"))
    else:
        for item in conditions[:2]:
            primary.append(claim(item, "uncertainty" if COUNTER.match(item.text) else "premise"))
        for item in relevant[: 3 - len(primary)]:
            primary.append(claim(item, "uncertainty"))
    landing = lead
    qualifiers = [*conditions, *relevant]
    if not fallback and (qualifiers or len(lead.text.encode()) > 96):
        excerpts = compact_excerpts([chosen, *qualifiers])
        joined = " ".join(s.text for s in excerpts)
        if len(excerpts) <= 4 and len(joined.encode()) <= 96:
            landing = Claim(
                node_id=uuid5(aid, "qualified"),
                role="conclusion",
                text=joined,
                spans=[s.span(aid) for s in excerpts],
                mark=mark,
            )
        else:
            landing = notice("需展开核对条件，暂不下结论")
    proofs = []
    dag = []
    if status not in ("draft", "withdrawn"):
        for sent, kind in decision.evidence:
            proofs.append(
                Evidence(
                    node_id=uuid5(aid, f"e:{sent.start}"),
                    relation=kind,
                    span=sent.span(aid),
                    mark=mark,
                )
            )
        # The DAG also holds premises beyond the two free LOD 1 slots.
        detail = [
            *primary,
            *(claim(s, "premise") for s in conditions[2:] if not decision.conflicting),
        ]
        premises = [p.node_id for p in detail if p.role == "premise"]
        for p in sorted(detail, key=lambda p: p.role == "conclusion"):
            if p.role == "status":
                continue
            links = [e.node_id for e in proofs if e.span in p.spans or p.role == "conclusion"]
            dag.append(
                DagNode(
                    claim=p,
                    depends_on=premises if p.role == "conclusion" else [],
                    evidence_ids=links[:8],
                )
            )
    features.max_depth = max(features.max_depth, int(any(n.depends_on for n in dag)))
    direction = stance(lead.text) if lead.role == "conclusion" else 0
    p = LodPyramid(
        artifact_id=aid,
        revision=0,
        engine="offline",
        ruleset=EXTRACTION_RULES,
        mark=mark,
        lod0=landing,
        lod1=primary,
        lod2=PageRoot(node_id=uuid5(aid, "dag"), count=len(dag)) if dag else None,
        lod3=PageRoot(node_id=uuid5(aid, "proofs"), count=len(proofs)) if proofs else None,
        lod4=SealedOriginal(node_id=uuid5(aid, "raw"), ref=raw),
        conditions=tuple(x.text for x in conditions),
        condition_spans=tuple(x.span(aid) for x in conditions),
        conditions_complete=not decision.incomplete and not (0 < coverage < 1),
        superseded=tuple(x.span(aid) for x in decision.superseded),
        stance=direction,
        advisory=advisory,
    )
    return Reading(p, dag, proofs, features, direction)
