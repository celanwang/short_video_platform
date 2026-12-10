from dataclasses import dataclass
from fractions import Fraction
from math import ceil, floor
import re
import unicodedata

from .price import PRICE_QUESTION, match_price, price_subject_from_query


_DIGITS = "零一二三四五六七八九"
_COUNT = r"[0-9]+(?:\.[0-9]+)?|[零一二两三四五六七八九十百]+"
_UNIT = {"小时": 3_600_000, "分钟": 60_000, "分": 60_000, "秒": 1000}
_SECONDS = rf"(?:{_COUNT})\s*秒"
_MINUTES = rf"(?:{_COUNT})\s*分(?:钟)?(?:\s*半|\s*{_SECONDS})?"
_HOURS = rf"(?:{_COUNT})\s*小时(?:\s*半|\s*{_MINUTES}|\s*{_SECONDS})?"
_DURATION = re.compile(
    rf"(?:(?P<before>不超过|最多|少于|不到|低于)\s*)?"
    rf"(?P<value>{_HOURS}|{_MINUTES}|{_SECONDS})\s*(?P<after>之?以内|之?内|以下)?"
)
_DURATION_COMPONENT = re.compile(
    rf"(?P<count>{_COUNT})\s*(?P<unit>小时|分钟|分|秒)(?P<half>\s*半)?"
)
_FACTS = {
    "wind_rating": (r"抗风等级|防风等级|(?:扛|抗|耐|挡|抵御).{0,5}(?:级风|多大.{0,2}风)|几级风",
                    rf"(?:{_COUNT})\s*级(?:大?风)?"),
    "price": (PRICE_QUESTION, None),
    "capacity": (r"额定.{0,6}几人|能住几人|能睡几人|容纳.{0,2}(?:人数|几人)|住多少人",
                 rf"(?:额定|容纳|可住|可睡).{{0,8}}(?:{_COUNT})\s*(?:人|位)"),
}
_WHOLE = re.compile(r"完整[的地]?|从头|全程|一遍|全部流程|从零开始")
CONTENT_TYPES = {
    "comparison": re.compile(r"对比|比较|区别|差异"),
    "review": re.compile(r"测评|评测|实测"),
    "tutorial": re.compile(r"教程|教学|入门|步骤|流程"),
}
_ACTION = re.compile(r"怎么|怎样|如何|步骤|演示|先.{0,5}(?:搭|撑|装|敲|固定)|哪一层")


def _chinese_integer(text):
    value, digit = 0, 0
    for character in text.replace("两", "二"):
        if character in _DIGITS:
            digit = _DIGITS.index(character)
        else:
            value += (digit or 1) * {"十": 10, "百": 100}[character]
            digit = 0
    return value + digit


@dataclass(frozen=True)
class QueryPlan:
    original: str
    retrieval: str
    max_duration_ms: int | None
    facts: tuple[str, ...]
    scope: str
    content_type: str | None = None
    verification: str | None = None
    context: dict | None = None
    rewrite: dict | None = None
    price_subject: str | None = None
    price_subject_source: str | None = None

    def snapshot(self):
        return {
            "original": self.original, "retrieval": self.retrieval,
            "max_duration_ms": self.max_duration_ms, "facts": self.facts,
            "scope": self.scope, "content_type": self.content_type,
            "verification": self.verification or self.retrieval,
            "context": self.context, "rewrite": self.rewrite,
            **({"price_subject": self.price_subject, "price_subject_source": self.price_subject_source}
               if "price" in self.facts else {}),
        }


def prepare(query):
    normalized = unicodedata.normalize("NFKC", query).strip()
    maxima = []

    def duration(match):
        before, after = match["before"], match["after"]
        if not (before or after):
            return match[0]
        milliseconds = 0
        for component in _DURATION_COMPONENT.finditer(match["value"]):
            count = component["count"]
            number = Fraction(count) if count.isascii() else _chinese_integer(count)
            unit = _UNIT[component["unit"]]
            milliseconds += number * unit
            if component["half"]:
                milliseconds += unit // 2
        exclusive = before in {"少于", "不到", "低于"}
        cap = ceil(milliseconds) - 1 if exclusive else floor(milliseconds)
        maxima.append(min(2_147_483_647, cap))
        return " "

    retrieval = _DURATION.sub(duration, normalized).strip()
    scope = "whole" if _WHOLE.search(normalized) else (
        "action" if _ACTION.search(normalized) else "topic"
    )
    content_type = None
    if scope == "whole":
        content_type = next((kind for kind, pattern in CONTENT_TYPES.items()
                             if pattern.search(retrieval)), None)
        retrieval = _WHOLE.sub(" ", retrieval).strip()
    facts = tuple(key for key, (trigger, _) in _FACTS.items() if re.search(trigger, normalized))
    price_query = retrieval.removeprefix("的") if maxima else retrieval
    subject = price_subject_from_query(price_query) if "price" in facts else None
    return QueryPlan(query, retrieval, min(maxima, default=None), facts, scope, content_type,
                     price_subject=subject, price_subject_source="query" if subject else None)


def supports_facts(plan, evidence, *, price_evidence=None):
    for fact in plan.facts:
        if fact == "price":
            if not (price_evidence or match_price(plan.price_subject, evidence)):
                return False
        elif not re.search(_FACTS[fact][1], evidence):
            return False
    return True
