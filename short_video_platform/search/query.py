from dataclasses import asdict, dataclass
from fractions import Fraction
from math import ceil, floor
import re
import unicodedata

from .documented_facts import FACTS as DOCUMENTED_FACTS
from .documented_facts import FactRequest, TRANSACTION_PRICE, match_documented_facts, requested_facts
from .lubrication import foreground_action, requested_part
from .price import PRICE_QUESTION, _name_key, match_price, price_subject_from_query
from .specifications import (
    SPECIFICATION_QUESTIONS, match_specifications, specification_subject_from_evidence,
    specification_subject_from_query,
)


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
    "wind_rating": SPECIFICATION_QUESTIONS["wind_rating"],
    "price": PRICE_QUESTION,
    "capacity": SPECIFICATION_QUESTIONS["capacity"],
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
    specification_subject: str | None = None
    specification_reference: bool = False
    lubrication_subject: str | None = None
    documented_facts: tuple[FactRequest, ...] = ()

    @classmethod
    def from_snapshot(cls, saved):
        return cls(
            original=saved["original"], retrieval=saved["retrieval"], facts=tuple(saved["facts"]),
            max_duration_ms=saved["max_duration_ms"], scope=saved["scope"],
            content_type=saved["content_type"], verification=saved["verification"],
            context=saved["context"], rewrite=saved["rewrite"],
            price_subject=saved.get("price_subject"), price_subject_source=saved.get("price_subject_source"),
            # The snapshot already contains the resolved specification subject.
            specification_subject=saved.get("specification_subject"),
            lubrication_subject=saved.get("lubrication_subject"),
            documented_facts=tuple(FactRequest(**request) for request in saved.get("documented_facts", ())),
        )

    def snapshot(self):
        return {
            "original": self.original, "retrieval": self.retrieval,
            "max_duration_ms": self.max_duration_ms, "facts": self.facts,
            "scope": self.scope, "content_type": self.content_type,
            "verification": self.verification or self.retrieval,
            "context": self.context, "rewrite": self.rewrite,
            **({"lubrication_subject": self.lubrication_subject} if self.lubrication_subject else {}),
            **({"documented_facts": [asdict(request) for request in self.documented_facts]}
               if self.documented_facts else {}),
            **({"price_subject": self.price_subject, "price_subject_source": self.price_subject_source}
               if "price" in self.facts else {}),
            **({"specification_subject": resolved_specification_subject(self)}
               if any(fact in SPECIFICATION_QUESTIONS for fact in self.facts) else {}),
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
    fact_query = retrieval.removeprefix("的") if maxima else retrieval
    documented_facts = requested_facts(fact_query)
    generic_fact_text = TRANSACTION_PRICE.sub(" ", normalized)
    facts = tuple(key for key, trigger in _FACTS.items() if trigger.search(generic_fact_text))
    facts += tuple(request.attribute for request in documented_facts)
    has_specs = any(fact in SPECIFICATION_QUESTIONS for fact in facts)
    spec_subject, spec_reference = specification_subject_from_query(fact_query) if has_specs else (None, False)
    price_subject = None
    if "price" in facts:
        price_subject = spec_subject if has_specs else price_subject_from_query(fact_query)
    lubrication_subject = None
    if not facts and scope != "whole":
        retrieval = foreground_action(retrieval)
        lubrication_subject = requested_part(retrieval)
        if lubrication_subject and lubrication_subject not in retrieval:
            retrieval = f"{retrieval} {lubrication_subject}"
    return QueryPlan(
        query, retrieval, min(maxima, default=None), facts, scope, content_type,
        price_subject=price_subject, price_subject_source="query" if price_subject else None,
        specification_subject=spec_subject, specification_reference=spec_reference,
        lubrication_subject=lubrication_subject, documented_facts=documented_facts,
    )


def resolved_specification_subject(plan):
    if plan.specification_subject or not plan.specification_reference:
        return plan.specification_subject
    context = plan.context or {}
    if context.get("status") != "used" or not context.get("watch"):
        return None
    if "product_reference" in context:
        return context["product_reference"]["subject"]
    evidence = context["evidence"]
    return specification_subject_from_evidence(evidence["transcript"], evidence["action"])


def supports_facts(plan, evidence, *, price_evidence=None, specifications=None, documented_evidence=None):
    """Verify every requested fact against the caller's evidence source."""
    documented = DOCUMENTED_FACTS.intersection(plan.facts)
    if documented:
        if documented_evidence is None:
            documented_evidence = match_documented_facts(plan.documented_facts, {"text": evidence})
        if not documented.issubset(documented_evidence):
            return False
    required = tuple(fact for fact in plan.facts if fact in SPECIFICATION_QUESTIONS)
    subject = resolved_specification_subject(plan) if required else None
    if required:
        if not subject:
            return False
        if specifications is None:
            specifications = match_specifications(subject, evidence, facts=required)
        if any(fact not in specifications for fact in required):
            return False
    if "price" in plan.facts:
        price_subject = plan.price_subject or subject
        if not price_subject or (subject and _name_key(price_subject) != _name_key(subject)):
            return False
        return bool(price_evidence or match_price(price_subject, evidence))
    return True
