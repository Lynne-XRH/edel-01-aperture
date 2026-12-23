import json
import math
from collections.abc import Iterable

from pydantic import ValidationError

from ..errors import Refusal
from . import ArtifactRef, CognitiveEnvelope, Inline

LIMIT = 4096


def bounded(parts: Iterable[bytes], limit=LIMIT):
    buf = bytearray()
    for part in parts:
        if len(buf) + len(part) > limit:
            raise Refusal("body_too_large", 413)
        buf.extend(part)
    return bytes(buf)


def _pairs(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise Refusal("duplicate_key")
        obj[k] = v
    return obj


def _check(value):
    if isinstance(value, str):
        value.encode()
    elif isinstance(value, float) and not math.isfinite(value):
        raise Refusal("nonfinite")
    elif isinstance(value, dict):
        for key, val in value.items():
            key.encode()
            _check(val)
    elif isinstance(value, list):
        for v in value:
            _check(v)


def strict_json(raw: bytes):
    try:
        result = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
        _check(result)
        return result
    except (ValueError, UnicodeError, RecursionError):
        raise Refusal("invalid_json") from None


def decode(model, raw: bytes, *, resolve=None):
    if len(raw) > LIMIT:
        raise Refusal("body_too_large", 413)
    strict_json(raw)
    try:
        result = model.model_validate_json(raw)
    except (ValidationError, ValueError):
        raise Refusal("invalid_contract") from None
    if isinstance(result, CognitiveEnvelope) and isinstance(result.payload, ArtifactRef):
        if not resolve or not resolve(result.artifact_id, result.payload):
            raise Refusal("unknown_reference", 403)
    return result


def encode(message):
    data = message.model_dump_json().encode()
    if len(data) > LIMIT:
        raise Refusal("control_budget", 413)
    return data


def envelope(body: str, ref: ArtifactRef, **meta):
    if 0 < len(body.encode()) <= 1024:
        try:
            return CognitiveEnvelope(payload=Inline(kind="inline", text=body), **meta)
        except ValidationError:
            pass  # JSON escaping can take a valid small string over the full wire budget.
    try:
        return CognitiveEnvelope(payload=ref, **meta)
    except ValidationError:
        raise Refusal("invalid_envelope") from None
