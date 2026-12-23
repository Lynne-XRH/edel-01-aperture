import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from regulator.contracts import ArtifactRef, CognitiveEnvelope, Inline, Watermark
from regulator.contracts.wire import bounded, decode, encode
from regulator.errors import Refusal


def load(lab, seq, data):
    aid = lab.lib.import_stream(lab.b, lab.epoch, seq, [data], confirmed=True)
    return aid, lab.lib.row(lab.b.scope, aid)["envelope"].encode()


@pytest.mark.parametrize(
    "body,inline",
    [
        ("文" * 341, True),
        ("文" * 342, False),
        ("🌳" * 256, True),
        ("🌳" * 257, False),
        ("\x01" * 1024, False),
        ("short", True),
    ],
)
def test_wire(lab, body, inline):
    aid, wire = load(lab, 1, body.encode())
    assert len(wire) <= 4096

    def resolve(submitted, ref):
        return lab.lib.reference_allowed(lab.b.scope, submitted, ref)

    obj = decode(CognitiveEnvelope, wire, resolve=resolve)
    assert obj.artifact_id == aid and encode(obj) == wire
    assert isinstance(obj.payload, Inline) == inline
    if not inline:
        assert isinstance(obj.payload, ArtifactRef)
        with pytest.raises(Refusal, match="unknown_reference"):
            decode(CognitiveEnvelope, wire)
        for attr, val in [
            ("mime_type", "image/png"),
            ("sha256", "0" * 64),
            ("merkle_root", "0" * 64),
            ("size_bytes", 2),
        ]:
            bad = json.loads(wire)
            bad["payload"][attr] = val
            with pytest.raises(Refusal):
                decode(CognitiveEnvelope, json.dumps(bad).encode(), resolve=resolve)


def test_invalid_fields(lab):
    _, wire = load(lab, 1, b"test")
    for change in [
        {"domain_id": "a" * 65},
        {"domain_id": "..//x"},
        {"seq": "10"},
        {"artifact_id": "bad"},
        {"revision": 2**53},
        {"unknown": "SENTINEL"},
        {"committed_at": "2026-01-01T00:00:00+01:00"},
        {"payload": {"kind": "inline", "text": "SENTINEL", "sha256": "1" * 64}},
        {"payload": {"kind": "unrecognized", "text": "SENTINEL"}},
    ]:
        value = json.loads(wire)
        value.update(change)
        with pytest.raises(Refusal, match="invalid_contract") as ex:
            decode(CognitiveEnvelope, json.dumps(value).encode())
        assert "SENTINEL" not in str(ex.value)
    with pytest.raises(ValidationError):
        Inline(kind="inline", text="☁" * 342)
    with pytest.raises(ValidationError):
        Watermark(
            source_ids=["a"],
            confidence=None,
            confidence_kind="unknown",
            risk="green",
            status="draft",
        )
    invalid = json.loads(wire)
    invalid["mark"]["status"] = "draft"
    with pytest.raises(Refusal):
        decode(CognitiveEnvelope, json.dumps(invalid).encode())
    for raw in [
        b'{"v":1,"v":2}',
        b'{"v":{"k":2,"k":3}}',
        b'{"v":NaN}',
        b'{"v":1e999}',
        b'{"v":"\xff"}',
        rb'{"v":"\ud800"}',
        b"[" * 1450 + b"]" * 1450,
    ]:
        with pytest.raises(Refusal):
            decode(CognitiveEnvelope, raw)
    with pytest.raises(Refusal) as ex:
        bounded([b" " * 4000, b" " * 97])
    assert ex.value.status == 413
    assert bounded([b"0"] * 4096) == b"0" * 4096
    with pytest.raises(Refusal):
        decode(CognitiveEnvelope, b" " * 4097)


def test_no_lookup_by_hash_alone(lab):
    _, wire = load(lab, 1, b"x" * 2222)
    forged = json.loads(wire)
    forged["artifact_id"] = str(uuid4())
    with pytest.raises(Refusal):
        decode(
            CognitiveEnvelope,
            json.dumps(forged).encode(),
            resolve=lambda aid, r: lab.lib.reference_allowed(lab.b.scope, aid, r),
        )
