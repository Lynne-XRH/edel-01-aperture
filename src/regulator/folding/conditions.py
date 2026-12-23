"""Conservative pairwise comparisons of explicit, already published restrictions."""

import re
import unicodedata
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

_LABEL = re.compile(
    r"^(?:必要前提|关键前提|前提|条件|适用范围|权限|范围|要求|限制|适用对象|"
    r"premise|precondition|prerequisite|condition|requirement|restriction|scope)\s*[:：]\s*",
    re.I,
)
_ALTERNATIVES = re.compile(r"(?:或|\bor\b|除非|\bunless\b|例外|\bexcept\b)")
_DENY = re.compile(
    r"不得|不许|禁止|不允许|不可|不能|不准|不准许|"
    r"\b(?:no|never|not|cannot|forbid(?:s|den)?|ban(?:ned)?|deny|disallow(?:ed)?|prohibit(?:ed)?)\b"
)
_ALLOW = re.compile(
    r"允许|准许|可(?:以)?|必须|须|"
    r"\b(?:allow(?:ed)?|may|must|can|permitted|require[ds]?)\b"
)
_DAY = re.compile(r"工作日|周一至周五|星期一至星期五|\b(?:weekdays?|workdays?|business days?)\b")
_WEEKEND = re.compile(r"周末|双休日|周六|周日|星期六|星期日|\bweekends?\b")
_ADMIN = re.compile(r"(?<!非)管理员|\b(?:admins?|administrators?)\b")
_GUEST = re.compile(r"访客|游客|\bguests?\b")
_EVERYONE = re.compile(
    r"(?:全部|全体|所有|任意)用户|所有人|全员|\b(?:everyone|everybody|all users?|any user)\b"
)
_ONLY = re.compile(
    r"仅(?:限|允许|对|可|供|向)?|只(?:限|允许|对|可|供|向|有)|"
    r"\b(?:only|exclusively|(?:limited|restricted) to)\b"
)


def _canonical(parts):
    # Preserve case, signs and units in the equality test. Matching a pattern is
    # sufficient to detect an incompatibility, never to assert full equivalence.
    return {_LABEL.sub("", " ".join(p.split())).rstrip("。.!！") for p in parts}


# A non-overlapping test window does not contradict a release window. Only use
# these anchors to reject a comparison, never to infer common meaning.
_ACTION = re.compile(
    r"发布|上线|部署|测试|备份|回滚|导出|导入|访问|查看|查阅|删除|编辑|修改|审批|验证|认证|"
    r"\b(?:deploy|release|backup|test|rollback|export|import|view|access|delete|edit|approve)\b"
)
_ALIASES = {"上线": "发布", "部署": "发布", "查阅": "查看", "修改": "编辑", "deploy": "release"}


def _permission(text):
    denied = _DENY.search(text)
    verb = denied or _ALLOW.search(text) or _ONLY.search(text)
    if not verb and not (_DAY.search(text) or _WEEKEND.search(text)):
        return None
    action = _DENY.sub(" ", text)
    action = _ALLOW.sub(" ", action)
    action = _ONLY.sub(" ", action).replace("只", " ")
    action = re.sub(r"\b(?:is|are|do|does|to|be)\b", " ", action)
    action = re.sub(r"(?<=[一-鿿])\s+(?=[一-鿿])", "", " ".join(action.split()))
    if action or _DENY.fullmatch(text) or _ALLOW.fullmatch(text):
        return action, bool(denied)
    return None


def _access(text):
    if _DENY.search(text):
        return None
    if _EVERYONE.search(text):
        return "all"
    if _ONLY.search(text):
        if re.search(r"非管理员|\bnon[- ]?admins?\b", text):
            return "nonadmin"
        if _ADMIN.search(text) and not _GUEST.search(text):
            return "admin"
        if _GUEST.search(text) and not _ADMIN.search(text):
            return "guest"
    return None


def _days(text):
    if _DENY.search(text):
        return None
    work, weekend = bool(_DAY.search(text)), bool(_WEEKEND.search(text))
    return work if work != weekend else None


_CLOCK = re.compile(
    r"(?<![\d:])([01]?\d|2[0-3])(?:[:点时](\d\d)分?|[点时])?\s*"
    r"(?:至|到|[-~–—]|to|and)\s*([01]?\d|2[0-4])(?:[:点时](\d\d)分?|[点时])(?!\d)"
)
_POINT = re.compile(r"(?<!\d)([01]?\d|2[0-3])(?:[:点时](\d\d)分?|[点时])(?!\d)")


def _window(text):
    m = _CLOCK.search(text)
    if _DENY.search(text) or re.search(r"\b(?:am|pm|utc|gmt)\b", text):
        return None
    if not m:
        point = _POINT.search(text)
        if not point or _POINT.search(text, point.end()):
            return None
        hour, minute = map(int, (point[1], point[2] or "0"))
        if minute >= 60:
            return None
        t = hour * 60 + minute
        if re.search(r"before\s*$", text[: point.start()]) or re.match(
            r"\s*[之以]?前", text[point.end() :]
        ):
            return ((0, t),)
        if re.search(r"after\s*$", text[: point.start()]) or re.match(
            r"\s*[之以]?后", text[point.end() :]
        ):
            return ((t, 1440),)
        return None
    if _CLOCK.search(text, m.end()) or ("and" in m[0] and "between" not in text[: m.start()]):
        return None
    h1, m1, h2, m2 = (int(x or 0) for x in m.groups())
    if m1 >= 60 or m2 >= 60 or (h2 == 24 and m2):
        return None
    start, end = h1 * 60 + m1, h2 * 60 + m2
    if start == end:
        return None
    # Compare half-open intervals on a 24-hour circle, including overnight windows.
    if start < end:
        return ((start, end),)
    return ((start, 1440), (0, end))


@dataclass(frozen=True)
class _Bound:
    metric: str
    unit: str
    value: Fraction
    lower: bool
    strict: bool

    def excludes(self, other):
        if (self.metric, self.unit) != (other.metric, other.unit) or self.lower == other.lower:
            return False
        low, high = (self, other) if self.lower else (other, self)
        return low.value > high.value or (low.value == high.value and (low.strict or high.strict))


_OPERATORS = {
    "<=": r"<=|≤|不得超过|不超过|不能超过|不得高于|不高于|不大于|小于等于|至多|最多|上限(?:为|是)?|at most|no more than|not exceed",
    ">=": r">=|≥|不得低于|不得少于|不低于|不小于|不少于|大于等于|至少|下限(?:为|是)?|at least|no less than",
    "<": r"<|低于|少于|小于|不足|under|below|less than",
    ">": r">|高于|大于|超过|多于|over|above|more than|greater than",
}
_NUMBER = r"([+-]?\d{1,16}(?:\.\d{1,10})?)(?![\d.:]|,\d)"
_UNIT = r"(%|[a-z]+(?:/[a-z]+)?|毫秒|秒|分钟|小时|天|人|个|次|元)?"
_THRESHOLD = re.compile(
    r"(?P<operator>" + "|".join(_OPERATORS.values()) + r")\s*" + _NUMBER + r"\s*" + _UNIT
)
_RANGE = re.compile(
    r"(?<![\d:])"
    + _NUMBER
    + r"\s*"
    + _UNIT
    + r"\s*(?:至|到|[-~–—]|to)\s*"
    + _NUMBER
    + r"\s*"
    + _UNIT
    + r"$"
)
_TIME_UNITS = {
    "毫秒": 1,
    "ms": 1,
    "milliseconds": 1,
    "millisecond": 1,
    "秒": 1000,
    "s": 1000,
    "sec": 1000,
    "seconds": 1000,
    "second": 1000,
    "分钟": 60000,
    "min": 60000,
    "minutes": 60000,
    "minute": 60000,
    "小时": 3600000,
    "h": 3600000,
    "hours": 3600000,
    "hour": 3600000,
}


def _bound(metric, unit, number, op):
    value = Fraction(number)
    if unit in _TIME_UNITS:
        value *= _TIME_UNITS[unit]
        unit = "ms"
    return _Bound(metric, unit or "", value, op[0] == ">", len(op) == 1)


def _thresholds(text):
    m = _THRESHOLD.search(text)
    if not m:
        span = _RANGE.search(text)
        if not span:
            return ()
        metric = text[: span.start()].strip().removesuffix("为").strip()
        lower, u1, upper, u2 = span.groups()
        return (_bound(metric, u1 or u2, lower, ">="), _bound(metric, u2 or u1, upper, "<="))
    if _THRESHOLD.search(text, m.end()):
        return ()
    metric = re.sub(r"^(?:仅当|只有在|只有|当|要求|若|only if |if )", "", text[: m.start()].strip())
    metric = re.sub(
        r"(?:必须|需要|需|须|应当|应|要|\bmust be|\bmust|\bis|\bshould be|\bhas to be)$", "", metric
    ).strip()
    operator, number, unit = m.groups()
    op = next(op for op, p in _OPERATORS.items() if re.fullmatch(p, operator))
    return (_bound(metric, unit, number, op),)


@dataclass(frozen=True)
class _Rule:
    workday: bool | None
    access: str | None
    permission: tuple[str, bool] | None
    window: tuple | None
    bounds: tuple[_Bound, ...]
    actions: frozenset[str]

    def conflicts(self, other):
        if self.actions and other.actions and self.actions != other.actions:
            return False
        if self.workday is not None and other.workday is not None and self.workday != other.workday:
            return True
        if self.access and other.access and self.access != other.access:
            # A guest may be a non-admin. Unequal scopes alone are insufficient.
            if {self.access, other.access} != {"guest", "nonadmin"}:
                return True
        if self.permission and other.permission:
            action, denied = self.permission
            if other.permission == (action, not denied):
                return True
        if self.window and other.window:
            return all(b <= c or d <= a for a, b in self.window for c, d in other.window)
        return any(a.excludes(b) for a in self.bounds for b in other.bounds)


def _rules(parts):
    for part in parts:
        text = unicodedata.normalize("NFKC", part).casefold()
        if not _ALTERNATIVES.search(text):
            yield _Rule(
                _days(text),
                _access(text),
                _permission(text),
                _window(text),
                _thresholds(text),
                frozenset(_ALIASES.get(op, op) for op in _ACTION.findall(text)),
            )


def compare_conditions(
    a: tuple[str, ...], b: tuple[str, ...]
) -> Literal["same", "different", "conflict"]:
    """Compare a pair of constraints for the same effective decision, symmetrically."""
    left, right = _canonical(a), _canonical(b)
    if left == right:
        return "same"
    others = tuple(_rules(right - left))
    if any(x.conflicts(y) for x in _rules(left - right) for y in others):
        return "conflict"
    return "different"
