"""Versioned wire types. Decode untrusted inputs only through wire.decode()."""

from datetime import timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

Unit = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=0, le=9_007_199_254_740_991)]
Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Level = Literal[1, 2, 3, 4, 5]
Status = Literal["draft", "provisional", "converged", "disputed", "withdrawn"]


class Record(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, frozen=True, hide_input_in_errors=True
    )

    @field_validator("*")
    @classmethod
    def utc_only(cls, value):
        if hasattr(value, "utcoffset") and value.utcoffset() != timedelta(0):
            raise ValueError("UTC required")
        return value


class Watermark(Record):
    source_ids: Annotated[list[Key], Field(min_length=1, max_length=8)]
    confidence: Unit | None
    confidence_kind: Literal["declared", "unknown"]
    risk: Literal["green", "amber", "red"]
    status: Status

    @model_validator(mode="after")
    def consistent(self):
        if (self.confidence is None) != (self.confidence_kind == "unknown") or len(
            set(self.source_ids)
        ) != len(self.source_ids):
            raise ValueError("invalid watermark")
        if self.risk == "green" and (self.status != "converged" or (self.confidence or 0) < 0.80):
            raise ValueError("unsafe green")
        if self.status in ("disputed", "withdrawn") and self.risk != "red":
            raise ValueError("red required")
        return self


class Inline(Record):
    kind: Literal["inline"]
    text: Annotated[str, Field(min_length=1, max_length=1024)]

    @field_validator("text")
    @classmethod
    def bounded(cls, value):
        if len(value.encode()) > 1024:
            raise ValueError("inline over 1024 bytes")
        return value


class ArtifactRef(Record):
    kind: Literal["artifact_ref"]
    sha256: Digest
    merkle_root: Digest
    size_bytes: Count
    mime_type: Annotated[
        str, Field(pattern=r"^[a-z0-9][a-z0-9.+_-]*/[a-z0-9][a-z0-9.+_-]*$", max_length=96)
    ]
    chunk_bytes: Literal[1048576]
    scheme: Literal["sha256-rfc9162-v1"]


Payload = Annotated[Inline | ArtifactRef, Field(discriminator="kind")]


class CognitiveEnvelope(Record):
    version: Literal["0.1"]
    event_id: UUID
    artifact_id: UUID
    domain_id: Key
    topic_id: Key
    source_id: Key
    branch_id: Key
    epoch: UUID
    seq: Count
    revision: Count
    committed_at: AwareDatetime
    mark: Watermark
    payload: Payload

    @model_validator(mode="after")
    def safe(self):
        if self.source_id not in self.mark.source_ids:
            raise ValueError("source mismatch")
        if self.mark.status in ("draft", "withdrawn") and (
            not isinstance(self.payload, Inline)
            or self.payload.text not in ("暂无可发布结论", "已撤回", "边界不明")
        ):
            raise ValueError("draft blocked")
        if len(self.model_dump_json().encode()) > 4096:
            raise ValueError("control budget")
        return self


class Span(Record):
    view_id: UUID
    start: Count
    end: Count

    @model_validator(mode="after")
    def valid_span(self):
        if self.start >= self.end:
            raise ValueError("empty range")
        return self


class Claim(Record):
    node_id: UUID
    role: Literal["conclusion", "premise", "uncertainty", "status"]
    text: Annotated[str, Field(min_length=1, max_length=256)]
    mark: Watermark
    spans: Annotated[list[Span], Field(max_length=4)]

    @model_validator(mode="after")
    def valid_claim(self):
        if len(self.text.encode()) > 256 or (not self.spans and self.role != "status"):
            raise ValueError("invalid claim")
        if self.role != "status" and self.mark.status in ("draft", "withdrawn"):
            raise ValueError("private")
        return self


class DagNode(Record):
    claim: Claim
    depends_on: Annotated[list[UUID], Field(max_length=8)]
    evidence_ids: Annotated[list[UUID], Field(max_length=8)]


class Evidence(Record):
    node_id: UUID
    relation: Literal["supports", "limits", "counterexample"]
    span: Span
    mark: Watermark


class PageRoot(Record):
    node_id: UUID
    count: Count


class SealedOriginal(Record):
    node_id: UUID
    ref: ArtifactRef


class LodPyramid(Record):
    artifact_id: UUID
    revision: Count
    engine: Literal["offline", "remote"]
    ruleset: Key
    mark: Watermark
    lod0: Claim
    lod1: Annotated[list[Claim], Field(min_length=1, max_length=3)]
    lod2: PageRoot | None
    lod3: PageRoot | None
    lod4: SealedOriginal | None
    # Data-plane metadata. Superseded decisions are tracked by location, never re-quoted.
    stance: Literal[-1, 0, 1] = 0
    conditions: Annotated[tuple[str, ...], Field(max_length=8)] = ()
    condition_spans: Annotated[tuple[Span, ...], Field(max_length=8)] = ()
    conditions_complete: bool = False
    superseded: Annotated[tuple[Span, ...], Field(max_length=16)] = ()
    advisory: Annotated[str, Field(max_length=128)] = ""

    @model_validator(mode="after")
    def landing(self):
        if len(self.lod0.text.encode()) > 96:
            raise ValueError("landing budget")
        if len(self.conditions) != len(self.condition_spans) or any(
            not text or len(text.encode()) > 256 or len(text.encode()) != span.end - span.start
            for text, span in zip(self.conditions, self.condition_spans, strict=True)
        ):
            raise ValueError("invalid condition binding")
        if any(s.view_id != self.artifact_id for s in (*self.superseded, *self.condition_spans)):
            raise ValueError("foreign span")
        for claim in [self.lod0, *self.lod1]:
            if any(s.view_id != self.artifact_id for s in claim.spans):
                raise ValueError("foreign span")
        return self


class EntropyReport(Record):
    artifact_id: UUID
    revision: Count
    ruleset: Key
    glossary_version: Count
    engine: Literal["offline", "remote"]
    terms: Count
    unfamiliar_terms: Count
    max_depth: Count
    branches: Count
    options: Count
    claims: Count
    unresolved: Count
    flips_10s: Count
    draft_updates_10s: Count
    measured_at: AwareDatetime
    coverage: Unit
    novelty: Unit
    nesting: Unit
    parallelism: Unit
    choice_load: Unit
    uncertainty: Unit
    score: Unit
    flags: Annotated[list[Key], Field(max_length=12)]

    @model_validator(mode="after")
    def consistent(self):
        if self.unfamiliar_terms > self.terms or self.unresolved > self.claims:
            raise ValueError("bad counts")
        return self


class CardSnapshot(Record):
    card_id: Count
    state: Literal[1, 2, 3]
    step: Count | None
    difficulty: Annotated[float, Field(ge=1, le=10)] | None
    stability: Annotated[float, Field(gt=0)] | None
    due: AwareDatetime
    last_review: AwareDatetime | None


class DomainPlasticityState(Record):
    profile_id: UUID
    domain_id: Key
    state_version: Count
    scheduler_version: Key
    scheduler_config_id: Digest
    card: CardSnapshot
    reviewed_days: Count
    review_count: Count
    as_of: AwareDatetime
    retrievability: Unit | None
    mastery: Unit
    baseline_level: Level


class Feedback(Record):
    feedback_id: UUID
    exposure_id: UUID
    state_version: Count
    rating: Literal["OVERLOADED", "COMFORTABLE", "EXPANDED"]


class PhysiologicalLoadSample(Record):
    provider: Literal["synthetic", "manual", "lsl", "brainflow"]
    stream_id: Key
    epoch: UUID
    seq: Count
    clock: Literal["local_monotonic", "lsl_local", "unix"]
    source_time_s: Annotated[float, Field(ge=0)]
    received_at: AwareDatetime
    received_mono_s: Annotated[float, Field(ge=0)]
    window_end_mono_s: Annotated[float, Field(ge=0)] | None
    window_ms: Count
    load: Unit
    quality: Unit
    feature: Literal["normalized", "frontal_theta_alpha"]
    channels: Annotated[list[Key], Field(max_length=16)]
    theta_power: Annotated[float, Field(ge=0)] | None
    alpha_power: Annotated[float, Field(ge=0)] | None
    calibration_id: Key | None

    @model_validator(mode="after")
    def aligned(self):
        expected = {
            "synthetic": "local_monotonic",
            "manual": "local_monotonic",
            "lsl": "lsl_local",
            "brainflow": "unix",
        }
        if self.clock != expected[self.provider]:
            raise ValueError("clock mismatch")
        if self.feature == "frontal_theta_alpha" and (
            not self.channels
            or not self.calibration_id
            or self.theta_power is None
            or self.alpha_power is None
            or not self.window_ms
        ):
            raise ValueError("incomplete band features")
        return self
