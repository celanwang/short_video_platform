"""Resolve product specifications from exact, attributable evidence."""

from dataclasses import dataclass
import re

from .price import (
    PRICE_QUESTION, _REFERENCE, _WRAPPER, _clauses, _clean_name, _name_key, _normalize,
    _plain_name, price_subject_from_evidence,
)


_WIND_QUESTION_LABEL = r"(?:抗风等级|防风等级|抗风能力)"
_WIND_LABEL = rf"(?:{_WIND_QUESTION_LABEL}|抗风)"
_WIND_ACTION = r"(?:抗|扛|耐|挡|抵御|抵抗|承受)"
_CAPACITY_QUESTION_LABEL = r"(?:额定容量|最大容量|容纳人数|额定人数|入住人数|乘坐人数|载客量)"
_CAPACITY_LABEL = rf"(?:{_CAPACITY_QUESTION_LABEL}|容量)"
_CAPACITY_ACTION = r"(?:容纳|住|睡|入住|乘坐|载客)"
_CAN = r"(?:(?:能|可以|可)\s*)?"
_LIMIT = r"(?:(?:最大|最多)\s*)?"
_TENT_COUNT = r"(?:几|多少)\s*(?:个人|人|位)"
_WIND_QUESTION = (
    rf"{_WIND_QUESTION_LABEL}|{_CAN}{_WIND_ACTION}(?:风)?\s*"
    r"(?:几\s*级(?:大?风)?|多少\s*级(?:大?风)?|多大(?:的)?风)|几级风"
)
_CAPACITY_QUESTION = (
    rf"{_CAPACITY_QUESTION_LABEL}|(?:额定\s*)?{_LIMIT}{_CAN}{_CAPACITY_ACTION}\s*{_TENT_COUNT}"
    rf"|容量(?:是|为)?\s*{_TENT_COUNT}"
)
SPECIFICATION_QUESTIONS = {
    "wind_rating": re.compile(_WIND_QUESTION),
    "capacity": re.compile(_CAPACITY_QUESTION),
}
_FACT_QUESTION = re.compile(rf"{_WIND_QUESTION}|{_CAPACITY_QUESTION}|{PRICE_QUESTION.pattern}")
_CONNECTOR = re.compile(r"^(?:并且|以及|还有|再问|并|和|及|还)\s*")
_COUNT = r"[0-9]{1,4}|[一二两三四五六七八九]?十[一二三四五六七八九]?|[零一二两三四五六七八九]"
_DIGITS = "零一二三四五六七八九"
_UNKNOWN = r"(?:尚未|暂未|还未|没有|未)(?:公布|公开|标注|说明|提供|核实|确认|确定)|不详|未知|不明|暂无|待确认|待定"
_BEFORE_UNKNOWN = r"(?:尚未|暂未|还未|没有|未)(?:公布|公开|标注|说明|提供|核实|确认)|暂无|没有|无"
_NEGATIVE = r"并不能|不能|不可以|不可|无法|不支持|不具备|未能|不是|并非|不"
_UNCERTAIN = re.compile(r"据说|听说|估计|可能|预计|大约|大概|约为|如果|假设|是否|能否|不确定|能不能")
_ADJACENT = {",", "，", "、"}


@dataclass(frozen=True)
class Specification:
    attribute: str
    name: str
    value: int | None
    text: str


def specification_subject_from_query(query):
    """Resolve one explicit product, or say whether a confirmed reference may be used."""
    names = {}
    found = False
    listed_without_fact = False
    for clause in _clauses(query):
        text = _WRAPPER.sub("", _normalize(clause.raw))
        marker = _FACT_QUESTION.search(text)
        if marker is None:
            listed_without_fact = clause.separator == "、" and _plain_name(_clean_name(text))
            continue
        if listed_without_fact:
            return None, False
        found = True
        prefix = _CONNECTOR.sub("", text[:marker.start()].strip())
        if _REFERENCE.fullmatch(prefix):
            continue
        name = _clean_name(prefix)
        if not _plain_name(name):
            return None, False
        names[_name_key(name)] = name
    if len(names) == 1:
        return next(iter(names.values())), False
    return None, found and not names


def _integer(token):
    if token.isascii():
        return int(token)
    token = token.replace("两", "二")
    tens, unit, ones = token.partition("十")
    if not unit:
        return _DIGITS.index(tens)
    return 10 * (_DIGITS.index(tens) if tens else 1) + (_DIGITS.index(ones) if ones else 0)


def _grammar(label, predicate, unit):
    intro = r"(?:(?:标称|额定|官方|目前|当前|实测)\s*)?"
    value = rf"(?P<value>{_COUNT})\s*(?P<unit>{unit})"
    positive = re.compile(
        rf"(?P<name>.*?)\s*{intro}(?P<predicate>{label}|{_LIMIT}{_CAN}{predicate})"
        rf"\s*(?:为|是|达到|达|[:：])?\s*{value}"
    )
    mentioned_value = rf"(?:{_COUNT})\s*(?:{unit})"
    negative = re.compile(
        rf"(?P<name>.*?)\s*{intro}(?:"
        rf"{label}\s*(?:(?:为|是|[:：])?\s*(?:{_UNKNOWN})|(?:{_NEGATIVE})\s*{mentioned_value}|{mentioned_value}\s*(?:{_UNKNOWN}))"
        rf"|(?:{_BEFORE_UNKNOWN})\s*(?:的\s*)?{label}"
        rf"|(?:{_NEGATIVE})\s*{_CAN}{predicate}\s*{mentioned_value})"
    )
    return positive, negative


_GRAMMAR = {
    "wind_rating": _grammar(_WIND_LABEL, _WIND_ACTION, r"级(?:大?风)?"),
    "capacity": _grammar(_CAPACITY_LABEL, _CAPACITY_ACTION, r"个人|人|位"),
}
_UNITS = {"wind_rating": "级", "capacity": "人"}


def _parse(clause):
    text = _normalize(clause.raw)
    if "?" in _normalize(clause.separator) or _UNCERTAIN.search(text):
        return None
    for attribute, (positive, negative) in _GRAMMAR.items():
        if match := negative.fullmatch(text):
            return Specification(attribute, _clean_name(match["name"]), None, clause.raw.strip())
        match = positive.fullmatch(text)
        if not match:
            continue
        if attribute == "wind_rating" and (
            not match["unit"].endswith("风") and not re.fullmatch(_WIND_LABEL, match["predicate"])
        ):
            continue
        name = "" if _REFERENCE.fullmatch(match["name"]) else _clean_name(match["name"])
        if name and not _plain_name(name):
            continue
        value = _integer(match["value"])
        if attribute == "capacity" and value == 0:
            continue
        return Specification(attribute, name, value, clause.raw.strip())
    return None


def match_specifications(subject, text, *, facts=SPECIFICATION_QUESTIONS):
    """Return requested, non-conflicting specification claims with verbatim support.

    An adjacent comma-delimited continuation can use a previously named owner.
    A new product, unbound sentence or field boundary breaks that link.
    """
    if not subject or not _plain_name(_clean_name(subject)):
        return {}
    key = _name_key(subject)
    candidates = {fact: [] for fact in facts if fact in _GRAMMAR}
    prior_owner, owner_start = "", 0
    for clause in _clauses(text):
        claim = _parse(clause)
        if claim and not claim.name and prior_owner:
            claim = Specification(claim.attribute, prior_owner, claim.value,
                                  text[owner_start:clause.end].strip())

        if claim and claim.attribute in candidates and _name_key(claim.name) == key:
            candidates[claim.attribute].append(claim)

        if clause.separator not in _ADJACENT:
            prior_owner = ""
        elif claim:
            if claim.text == clause.raw.strip():
                owner_start = clause.start
            prior_owner = claim.name if _plain_name(claim.name) else ""
        else:
            # A separate price/identity claim can name the same owner. A plain
            # label is accepted only when it matches the already requested name.
            prior_owner = price_subject_from_evidence(clause.raw) or ""
            if not prior_owner and _name_key(_clean_name(clause.raw)) == key:
                prior_owner = _clean_name(clause.raw)
            owner_start = clause.start

    verified = {}
    for attribute, claims in candidates.items():
        values = {claim.value for claim in claims}
        if len(values) == 1 and None not in values:
            claim = claims[0]
            verified[attribute] = {
                "subject": subject, "matched_subject": claim.name,
                "value": claim.value, "unit": _UNITS[attribute], "text": claim.text,
            }
    return verified


def specification_subject_from_evidence(*sources):
    """Only use a product explicitly identified in the confirmed source."""
    names = {}
    for source in sources:
        for clause in _clauses(source):
            if not clause.raw.strip():
                continue
            claim = _parse(clause)
            name = claim.name if claim else price_subject_from_evidence(clause.raw)
            if not name or not _plain_name(name):
                return None
            names[_name_key(name)] = name
    return next(iter(names.values())) if len(names) == 1 else None
