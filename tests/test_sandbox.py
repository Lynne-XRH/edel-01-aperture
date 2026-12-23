import json

import pytest

from regulator.contracts import LodPyramid
from regulator.errors import Refusal
from regulator.ingest import Decoder, Sandbox

SECRET = "SENTINEL_46f79A秘密"


def test_every_byte_and_nested():
    body = f"🌍可见< ThinK  >{SECRET}<think>💧</think>{SECRET}</ think >结论。".encode()
    for n in range(1, len(body) + 1):
        result = bytearray()
        box = Sandbox(result.extend)
        for i in range(0, len(body), n):
            box.feed(body[i : i + n])
        box.feed(b"", final=True)
        assert result.decode() == "🌍可见\n结论。"


@pytest.mark.parametrize(
    "bad",
    [
        "text</think>",
        f"early<think>{SECRET}",
        f"```xml\n<think>{SECRET}</think>\n```",
        "a<thin",
        "</thin",
        "<think/>",
        "<think role='a'>secret</think>",
        "<think>" * 17 + "</think>" * 17,
        "&lt;think&gt;hidden",
        "reasoning_trace: hidden",
        "`<think>literal</think>`",
        "结论：可以上线。更\u200b正：暂缓上线。",
        "结论：可以导出。仅\u200c限管理员。",
        "结论：可以上线。\u202e禁止上线。",
        "结论：可以上线。更\u200d正：暂缓。",
        "结论：可以上线。\ufeff仅限工作日。",
        b"\xff",
        b"\xf0\x9f",
    ],
)
def test_ambiguous_never_published(lab, bad):
    with pytest.raises(Refusal) as ex:
        lab.lib.import_stream(
            lab.b, lab.epoch, 1, [bad if isinstance(bad, bytes) else bad.encode()]
        )
    assert SECRET not in str(ex.value)
    assert not lab.lib.heads(lab.b)
    assert not list((lab.db.root / "stage").iterdir())
    assert lab.db.conn.execute("SELECT COUNT(*) FROM blobs").fetchone()[0] == 0


def test_json_fields_and_private_planes(lab, caplog):
    raw = json.dumps(
        {
            "agents": [{"draft": SECRET}],
            "draft": SECRET,
            "reasoning_trace": f"</think>{SECRET}",
            "extra": SECRET,
            "final": "结论：保留计划。前提：先通过验收。证据：测试记录。",
        },
        ensure_ascii=False,
    ).encode()
    aid = lab.lib.import_stream(lab.b, lab.epoch, 1, [raw], mime="application/json", confirmed=True)
    row = lab.lib.row(lab.b.scope, aid)
    view = lab.reader.select(lab.b.domain, lab.b.topic)
    assert SECRET not in str(view)
    for layer, node in view["sources"][0]["nodes"].items():
        out = lab.reader.expand(aid, node, expected_revision=1)
        assert SECRET not in str(out)
        if layer == "4":
            assert out["requires_grant"] and not out["items"]
    assert SECRET not in caplog.text
    assert SECRET not in str(dict(row))
    assert SECRET not in str([tuple(x) for x in lab.db.conn.execute("SELECT * FROM nodes")])
    for folder in ["visible", "stage"]:
        for f in (lab.db.root / folder).iterdir():
            assert SECRET.encode() not in f.read_bytes()
    for p in lab.db.root.glob("core.sqlite*"):
        assert SECRET.encode() not in p.read_bytes()
    for p in (lab.db.root / "vault").glob("*.idx"):
        assert SECRET.encode() not in p.read_bytes()


def test_only_hidden_no_conclusion_or_replacement(lab):
    aid = lab.lib.import_stream(lab.b, lab.epoch, 1, [f"<think>{SECRET}</think>".encode()])
    p = LodPyramid.model_validate_json(lab.lib.row(lab.b.scope, aid)["pyramid"])
    assert p.mark.status == "draft" and p.lod0.text == "暂无可发布结论"
    assert p.lod2 is None and p.lod3 is None
    good = lab.lib.import_stream(lab.b, lab.epoch, 2, [b"Final: stable."], confirmed=True)
    for i in range(20):
        assert (
            lab.lib.import_stream(
                lab.b,
                lab.epoch,
                3 + i,
                [b'{"draft":"no","final":"not yet","complete":false}'],
                mime="application/json",
            )
            == good
        )
    assert lab.lib.report(lab.b).score >= 0.8
    lab.clock.advance(11)
    assert lab.lib.report(lab.b).score < 0.8


def frame(seq, field, text, end=False):
    return (
        json.dumps(dict(branch="primary", seq=seq, field=field, text=text, end=end)).encode()
        + b"\n"
    )


def test_frames(lab):
    raw = (
        frame(0, "draft", "</think>" + SECRET)
        + frame(1, "reasoning_trace", SECRET)
        + frame(2, "final", "<th")
        + frame(3, "final", "ink>" + SECRET + "</think>结论：同意。", True)
    )
    buf = bytearray()
    dec = Decoder("application/x-ndjson", "primary", buf.extend)
    for byte in raw:
        dec.feed(bytes([byte]))
    dec.finish()
    assert buf.decode().strip() == "结论：同意。"
    for data in [
        frame(0, "final", SECRET),
        frame(2, "final", "late", True),
        frame(0, "draft", "d", True) + frame(1, "final", SECRET, True),
        b"a" * 65537,
        frame(0, "bad", "d", True),
    ]:
        with pytest.raises(Refusal):
            lab.lib.import_stream(lab.b, lab.epoch, 1, [data], mime="application/x-ndjson")
    with pytest.raises(Refusal, match="body_too_large"):
        lab.lib.import_stream(lab.b, lab.epoch, 1, [b" " * 262145], mime="application/json")
