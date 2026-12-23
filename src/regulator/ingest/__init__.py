"""Fail-closed UTF-8 sandbox. Output goes to an unpublished staging writer."""

import codecs
import re
from collections.abc import Callable, Iterable

from ..contracts.wire import strict_json
from ..errors import Refusal

JSON_LIMIT = 256 * 1024
FRAME_LIMIT = 64 * 1024
TAG = re.compile(r"<\s*(/?)\s*think\s*>", re.IGNORECASE)
AMBIGUOUS = re.compile(
    r"""(?:&lt;|&#0*60;|＜)\s*/?\s*think|["']?reasoning_trace["']?\s*[:=]""", re.I
)
INVISIBLE = re.compile(
    r"[\u00ad\u034f\u061c\u200b\u200c\u200e\u200f\u202a-\u202e\u2060-\u2069\ufeff]"
    r"|(?<=[\w\u4e00-\u9fff])\u200d|\u200d(?=[\w\u4e00-\u9fff])"
)


def chunks(parts: Iterable[bytes], limit=65536):
    """Coalesce tiny input while keeping a bound even for an oversized upstream chunk."""
    buf = bytearray()
    for data in parts:
        view = memoryview(data).cast("B")
        while view:
            take = min(len(view), limit - len(buf))
            buf.extend(view[:take])
            view = view[take:]
            if len(buf) == limit:
                yield bytes(buf)
                buf.clear()
    if buf:
        yield bytes(buf)


class Sandbox:
    def __init__(self, sink: Callable[[bytes], None]):
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.sink = sink
        self.depth = 0
        self.pending = ""
        self.tail = ""
        self.code = False
        self.closed = False
        self.hidden = False

    def _visible(self, text):
        if self.depth or not text:
            return
        joined = self.tail + text
        if AMBIGUOUS.search(joined):
            raise Refusal("ambiguous_boundary")
        if INVISIBLE.search(joined):
            raise Refusal("invisible_control")
        self.tail = joined[-64:]
        # A tag inside code is ambiguous. A complete code sample with no tags is harmless.
        if text.count("`") % 2:
            self.code = not self.code
        self.sink(text.encode())

    def feed(self, part, *, final=False):
        if self.closed:
            raise Refusal("closed_stream")
        try:
            buf = self.pending + self.decoder.decode(part, final)
        except UnicodeError:
            raise Refusal("invalid_utf8") from None
        self.pending = ""
        pos = 0
        while pos < len(buf):
            lt = buf.find("<", pos)
            if lt < 0:
                self._visible(buf[pos:])
                break
            self._visible(buf[pos:lt])
            # Plain numeric comparisons are safe. All other unknown markup is withheld.
            if re.match(r"<\s*[0-9=]", buf[lt : lt + 128]):
                self._visible("<")
                pos = lt + 1
                continue
            gt = buf.find(">", lt + 1, lt + 129)
            if gt == -1:
                if len(buf) - lt > 128 or final:
                    raise Refusal("ambiguous_boundary")
                self.pending = buf[lt:]
                break
            tag = TAG.fullmatch(buf[lt : gt + 1])
            if not tag or self.code:
                raise Refusal("ambiguous_boundary")
            if tag.group(1):
                if not self.depth:
                    raise Refusal("ambiguous_boundary")
                self.depth -= 1
                if not self.depth:
                    self._visible("\n")
            else:
                self.hidden = True
                self.depth += 1
                if self.depth > 16:
                    raise Refusal("nesting_limit")
            pos = gt + 1
        if final:
            self.closed = True
            if self.pending or self.depth:
                raise Refusal("ambiguous_boundary")


class Decoder:
    """One registered branch per stream. No untrusted input selects a different branch."""

    def __init__(self, mime, branch, sink):
        self.mime = mime
        self.branch = branch
        self.box = Sandbox(sink)
        self.buf = bytearray()
        self.seq = 0
        self.ended = False
        self.field = None
        self.opaque = mime not in ("text/plain", "application/json", "application/x-ndjson")

    def feed(self, part):
        if self.opaque:
            return
        if self.mime == "text/plain":
            self.box.feed(part)
        elif self.mime == "application/json":
            if len(self.buf) + len(part) > JSON_LIMIT:
                raise Refusal("body_too_large", 413)
            self.buf.extend(part)
        else:
            for line in part.splitlines(keepends=True):
                if len(self.buf) + len(line) > FRAME_LIMIT:
                    raise Refusal("frame_too_large", 413)
                self.buf.extend(line)
                if line.endswith(b"\n"):
                    self._frame()

    def _frame(self):
        obj = strict_json(bytes(self.buf))
        self.buf.clear()
        if (
            not isinstance(obj, dict)
            or set(obj) != {"branch", "seq", "field", "text", "end"}
            or obj["branch"] != self.branch
            or type(obj["seq"]) is not int
            or obj["seq"] != self.seq
            or obj["field"] not in ("draft", "reasoning_trace", "final")
            or not isinstance(obj["text"], str)
            or type(obj["end"]) is not bool
            or self.ended
            or (self.field == "final" and obj["field"] != "final")
        ):
            raise Refusal("bad_frame")
        self.field = obj["field"]
        self.seq += 1
        self.ended = obj["end"]
        if self.field == "final":
            self.box.feed(obj["text"].encode())
        else:
            self.box.hidden = True

    def finish(self):
        if self.mime == "application/json":
            obj = strict_json(bytes(self.buf))
            if not isinstance(obj, dict):
                raise Refusal("invalid_structure")
            self.box.hidden = any(k in obj for k in ("reasoning_trace", "draft", "agents"))
            # Nested agent drafts / arbitrary fields are never treated as an answer.
            fields = [k for k in ("final", "answer", "content") if k in obj]
            if len(fields) > 1 or (fields and not isinstance(obj[fields[0]], str)):
                raise Refusal("ambiguous_boundary")
            if (
                fields
                and obj.get("complete", True) is True
                and obj.get("status", "final") in ("final", "converged")
            ):
                # This path is capped at 256 KiB. Check the public projection only, because
                # a producer can legitimately duplicate its trace inside a think block.
                answer = bytearray()
                inner = Sandbox(answer.extend)
                inner.feed(obj[fields[0]].encode(), final=True)
                # A known, verbatim private field echoed in a public field is still private.
                for name in ("reasoning_trace", "draft"):
                    private = obj.get(name)
                    if (
                        isinstance(private, str)
                        and private.strip()
                        and private.strip().encode() in answer
                    ):
                        raise Refusal("private_echo")
                self.box.sink(bytes(answer))
        elif self.mime == "application/x-ndjson":
            if self.buf:
                self._frame()
            if not self.ended:
                raise Refusal("truncated_stream")
        self.box.feed(b"", final=True)
