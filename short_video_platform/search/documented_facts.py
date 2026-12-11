"""Resolve claims that need a specific product, attribute, and measurement condition."""

from dataclasses import dataclass
from decimal import Decimal
import re

from .price import (
    _ARABIC, _HAN_NUMBER, _REFERENCE, _WRAPPER, _cents, _clauses, _clean_name, _name_key,
    _normalize, _plain_name, price_subject_from_evidence,
)


TRANSACTION_PRICE = re.compile(
    r"(?:(?:实际\s*)?成交(?:价(?:格)?|金额|了?(?=多少))|实付(?:金额|价(?:格)?)?|"
    r"实际(?:支付|付款|付了?)(?:金额|价(?:格)?)?)(?:(?:为|是)\s*)?(?:多少(?:钱)?)?"
)
_SERIAL = re.compile(r"(?:(?:出厂|原厂|生产)\s*)?序列号|S/N|serial number", re.I)
_VISCOSITY = re.compile(r"运动[黏粘]度|kinematic viscosity", re.I)
_QUESTIONS = {"transaction_price": TRANSACTION_PRICE, "serial_number": _SERIAL, "kinematic_viscosity": _VISCOSITY}
FACTS = frozenset(_QUESTIONS)
_LEAD = re.compile(
    r"^(?:片中|视频中|视频里|画面中|画面里|演示(?:中|里|所)?用的|示范(?:中|里|所)?用的|"
    r"所用的|[这那][把台部只瓶支组份批件个套款]|该[台款瓶件])\s*"
)
_LABEL_LEAD = re.compile(r"^(?:商品|产品|设备|样品)\s*[:：]\s*|^这是\s*")
_OWNER_TAIL = re.compile(r"(?:的|铭牌上(?:标注的)?|标签上(?:标注的)?|在订单上(?:显示的)?)+$")
_TEMP = re.compile(
    rf"(?:在|于)?\s*(?P<sign>零下|负|[-+])?\s*(?P<temp>[0-9]+(?:\.[0-9]{{1,2}})?|{_HAN_NUMBER})"
    r"\s*(?:摄氏度|°\s*C)(?:\s*(?:时|下|测得|条件下))?", re.I,
)
_TEMP_CLEANUP = " ()（）的"
_TEMP_CONFLICT = re.compile(r"华氏|°\s*F|开尔文|剪切速率|转速|压力|湿度|条件下", re.I)
_UNCERTAIN = re.compile(r"据说|听说|估计|可能|预计|假设|假如|如果|示例|举例|不确定|疑似|约为|大约|参考")
_DENIED_END = re.compile(
    r"^(?:仍|依然|暂时)?(?:(?:尚未|暂未|未|没有)(?:公布|披露|标注|确认)|未知|不详|不明|待定|并非|不是)"
)
_DENIED_START = re.compile(r"(?:尚未|暂未|未|没有)(?:公布|披露|标注|确认)\s*$")
_LINK = {",", "、"}
_CONDITIONAL = re.compile(r"^(?:如果|假如|假设|若|除非)")
_VALUE = {
    "transaction_price": re.compile(
        rf"(?P<currency>¥|人民币)?\s*(?P<value>{_ARABIC}|{_HAN_NUMBER})\s*(?P<unit>元|块(?:钱)?|人民币)?"
    ),
    "serial_number": re.compile(r"(?P<value>[A-Za-z0-9]{2,64}(?:[-_/][A-Za-z0-9]+)*)"),
    "kinematic_viscosity": re.compile(
        r"(?P<value>[0-9]{1,8}(?:\.[0-9]{1,6})?)\s*(?:cSt|厘斯|mm\s*(?:\^\s*)?2\s*/\s*s|平方毫米(?:每|/)秒)", re.I,
    ),
}
_VALUE_PREFIX = re.compile(r"^\s*(?:为|是|[:：])?\s*")


@dataclass(frozen=True)
class FactRequest:
    attribute: str
    subject: str | None
    temperature_c: int | float | None = None


def _subject(text):
    text = _LABEL_LEAD.sub("", text.strip())
    while lead := _LEAD.match(text):
        text = text[lead.end():]
    name = _clean_name(_OWNER_TAIL.sub("", text.strip()))
    return name if _plain_name(name) else None


def _temperature(text):
    values = set()
    for match in _TEMP.finditer(text):
        hundredths = _cents(match["temp"])
        if hundredths is not None:
            values.add(-hundredths if match["sign"] in {"零下", "负", "-"} else hundredths)
    return next(iter(values)) / 100 if len(values) == 1 else None


def requested_facts(query):
    query = _normalize(query)
    found = {}
    for clause in _clauses(query):
        text = _WRAPPER.sub("", clause.raw.strip())
        for attribute, question in _QUESTIONS.items():
            marker = question.search(text)
            if not marker:
                continue
            prefix = text[:marker.start()].strip()
            temperature = None
            if attribute == "kinematic_viscosity":
                temperature = _temperature(query)
                prefix = _TEMP.sub("", prefix).strip(_TEMP_CLEANUP)
                if _TEMP_CONFLICT.search(_TEMP.sub("", query)) or (_TEMP.search(query) and temperature is None):
                    prefix = ""
            request = FactRequest(attribute, _subject(prefix), temperature)
            if attribute in found and found[attribute] != request:
                request = FactRequest(attribute, None)
            found[attribute] = request
    return tuple(found.values())


def _claim(attribute, marker, text):
    prefix = text[:marker.start()].strip()
    rest = _VALUE_PREFIX.sub("", text[marker.end():]).strip()
    temperature = None
    if attribute == "kinematic_viscosity":
        temperature = _temperature(text)
        prefix = _TEMP.sub("", prefix).strip(_TEMP_CLEANUP)
        rest = _TEMP.sub("", rest).strip(_TEMP_CLEANUP)
        if _TEMP_CONFLICT.search(rest):
            return None
    denied = bool(_DENIED_END.match(rest) or _DENIED_START.search(prefix))
    prefix = _DENIED_START.sub("", prefix)
    subject = _subject(prefix)
    if not subject and not _REFERENCE.fullmatch(prefix):
        return None
    if denied:
        return subject, None, temperature
    match = _VALUE[attribute].fullmatch(rest)
    if not match:
        return None
    value = match["value"]
    if attribute == "transaction_price":
        if not (match["currency"] or match["unit"]) or (value := _cents(value)) is None:
            return None
    elif attribute == "serial_number":
        if len(value) > 64 or not any(character.isdigit() for character in value):
            return None
    else:
        if temperature is None or Decimal(value) <= 0:
            return None
        value = float(value)
    return subject, value, temperature


def _verified(request, sources):
    if not request.subject:
        return None
    key = _name_key(request.subject)
    claims = []
    for field, source in sources.items():
        owner, owner_start, hypothetical = "", 0, False
        for clause in _clauses(source):
            text = _normalize(clause.raw)
            separator = _normalize(clause.separator)
            hypothetical = hypothetical or bool(_CONDITIONAL.match(text))
            claim = None
            marker = _QUESTIONS[request.attribute].search(text)
            if marker and not hypothetical and "?" not in separator and not _UNCERTAIN.search(text):
                claim = _claim(request.attribute, marker, text)
            if claim:
                subject, value, temperature = claim
                start = clause.start if subject else owner_start
                subject = subject or owner
                conditions_match = request.temperature_c in (None, temperature) or (value is None and temperature is None)
                if subject and _name_key(subject) == key and conditions_match:
                    claims.append((value, temperature, subject, field, source[start:clause.end].strip()))
                owner, owner_start = subject, start
            else:
                owner = price_subject_from_evidence(text) or ""
                if not owner and _name_key(_subject(text) or "") == key:
                    owner = request.subject
                owner_start = clause.start
            if separator not in _LINK:
                owner, hypothetical = "", False

    values = {(value, temperature) for value, temperature, *_ in claims}
    if len(values) != 1 or any(value is None for value, _ in values):
        return None
    value, temperature, matched, field, text = claims[0]
    payload = {"transaction_price": "amount_cents", "serial_number": "value", "kinematic_viscosity": "value"}
    result = {"subject": request.subject, "matched_subject": matched, "field": field,
              "text": text, payload[request.attribute]: value}
    if request.attribute == "kinematic_viscosity":
        result.update(temperature_c=temperature, unit="mm²/s")
    return result


def match_documented_facts(requests, sources):
    return {request.attribute: evidence for request in requests if (evidence := _verified(request, sources))}
