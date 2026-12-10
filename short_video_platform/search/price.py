"""Conservative RMB quotations for search, recommendation, and advertising.

Pass one trusted source to match_price. A product or a caller-supplied alias
must own the amount in that source. The returned text is a verbatim source span.
Titles, model rewrites and neighboring prices do not establish ownership.
"""

from dataclasses import dataclass
from decimal import Decimal
import re
import unicodedata


_PRICE_WORD = r"多少钱|什么价(?:钱)?|卖多少|售价|价格|价钱|标价"
PRICE_QUESTION = re.compile(_PRICE_WORD)
_REFERENCE = re.compile(r"(?:刚才|刚刚|之前|前面|上面|视频里|看到的|看的|所看的|说的|展示的|介绍的|的|\s|"
                        r"这个|那个|这套|那套|这款|那款|这一款|那一款|这件|那件|它|呢)*")
_WRAPPER = re.compile(r"^(?:(?:请问|我想知道|想知道|我想问|再问一下|帮我查一下|帮我看一下)\s*)+")
_DEICTIC = re.compile(r"^(?:(?:刚才|刚刚|前面|视频里)(?:看到的|看的|说的|展示的|介绍的|的)?|"
                      r"这款|那款|这个|那个|这套|那套|该款|这件|那件)\s*")
_LOCATOR = re.compile(r"^(?:旁边的?|边上的|另一件|另一个)\s*")
_IDENTITY = re.compile(r"^(?:(?:商品|产品|型号)\s*[:：]\s*|这是|这就是)(.+)$")
_UNSUITABLE_NAME = re.compile(
    r".(?:和|与|以及|及其|或者).|分别|一共|总共|合计|每件|给我|你说|知道"
)
_BOUNDARY = re.compile(r"[。；;、!?！？\r\n]+|(?<!\d)[,，.．]|[,，.．](?!\d)")
_ARABIC = r"(?:[0-9]{1,3}(?:,[0-9]{3}){1,5}|[0-9]{1,18})(?:\.[0-9]{1,2})?"
_HAN_DIGITS = "零一二三四五六七八九"
_HAN_NUMBER = r"[零〇一二两三四五六七八九十百千万]{1,16}(?:点[零〇一二三四五六七八九]{1,2})?"
_QUOTE = re.compile(
    rf"(?P<name>.*?)\s*(?:(?:目前|现在|当前)\s*)?(?:(?:现(?:售|价)|到手价|售价|价格|标价|报价|卖|只要)\s*(?:为|是|[:：])?|[:：])?"
    rf"\s*(?P<currency>¥|人民币)?\s*(?P<value>{_ARABIC}|{_HAN_NUMBER})\s*"
    rf"(?P<unit>元|块(?:钱)?|人民币)?\s*整?"
)
_DENIAL = re.compile(
    r"(?P<name>.*?)\s*(?:(?:目前|现在|当前)\s*)?(?:(?:价格|售价|标价|报价)\s*(?:未知|未定|未公布|未披露|暂无|待定)|"
    r"(?:尚未|暂未|还未|未|没有|还没|没|无|暂不|不)(?:标价|定价|报价|公布售价|公布价格|售卖|出售|卖)|"
    r"(?:没有|暂无)(?:售价|价格)|(?:售价|价格)?不是(?:人民币|¥)?\s*\d).*$"
)
_UNASSERTED = re.compile(r"据说|听说|估计|可能|假如|如果|疑似|预计|原价|参考价|起价|不超过|大约|大概|约为|约摸")
_PRICE_PARTICLE = re.compile(r"价格|售价|标价|报价|现价|到手价|卖$|约$|是$|不$")
_QUOTATION_MARKS = " \t\x22'“”‘’「」『』《》【】"


@dataclass(frozen=True)
class Clause:
    raw: str
    separator: str
    start: int
    end: int


@dataclass(frozen=True)
class Claim:
    name: str
    amount_cents: int | None
    text: str


def _clauses(text):
    start = 0
    for separator in _BOUNDARY.finditer(text):
        yield Clause(text[start:separator.start()], separator[0], start, separator.start())
        start = separator.end()
    yield Clause(text[start:], "", start, len(text))


def _normalize(text):
    return unicodedata.normalize("NFKC", text).strip()


def _name_key(name):
    return "".join(_normalize(name).strip(_QUOTATION_MARKS).casefold().split())


def _clean_name(name):
    name = _normalize(name).strip(_QUOTATION_MARKS)
    previous = None
    while name != previous:
        previous = name
        name = _DEICTIC.sub("", name)
        name = _LOCATOR.sub("", name)
    return name.strip(_QUOTATION_MARKS).removesuffix("的").strip()


def _plain_name(name):
    # A product label can contain a model code. Compound entities, bare
    # pronouns and price predicates do not identify one product.
    return bool(name and not _REFERENCE.fullmatch(name) and not _UNSUITABLE_NAME.search(name)
                and not _PRICE_PARTICLE.search(name)
                and re.fullmatch(r"[\u3400-\u9fffa-zA-Z0-9+_.# /()\-]+", name))


def _question_prefix(query):
    for clause in reversed(tuple(_clauses(query))):
        text = _WRAPPER.sub("", _normalize(clause.raw))
        marker = PRICE_QUESTION.search(text)
        if not marker:
            continue
        if marker.start() == 0 and not re.fullmatch(
            r"(?:多少钱|什么价(?:钱)?|卖多少|(?:售价|价格|价钱|标价)(?:是多少|多少|是啥|是什么|呢))",
            text,
        ):
            return None
        return text[:marker.start()].rstrip()
    return None


def _joint_subject(query):
    text = _normalize(query)
    if not PRICE_QUESTION.search(text):
        return None
    # Specifications shares the trusted-name and clause rules above. Import
    # its question parser here after both modules have initialized.
    from .specifications import SPECIFICATION_QUESTIONS, specification_subject_from_query

    if any(pattern.search(text) for pattern in SPECIFICATION_QUESTIONS.values()):
        return specification_subject_from_query(text)
    return None


def price_subject_from_query(query):
    """Return the explicit product, keeping color, model, size and other qualifiers."""
    joint = _joint_subject(query)
    if joint is not None:
        return joint[0]
    prefix = _question_prefix(query)
    if prefix is None or _REFERENCE.fullmatch(prefix):
        return None
    name = _clean_name(prefix)
    return name if _plain_name(name) else None


def is_price_reference(query):
    """True for a missing/pronominal subject eligible for caller-owned context."""
    joint = _joint_subject(query)
    if joint is not None:
        return joint[1]
    prefix = _question_prefix(query)
    return prefix is not None and bool(_REFERENCE.fullmatch(prefix))


def _cents(value):
    if value[0].isascii():
        return int(Decimal(value.replace(",", "")) * 100)
    value = value.replace("〇", "零").replace("两", "二")
    integer, _, fraction = value.partition("点")
    digits = {digit: number for number, digit in enumerate(_HAN_DIGITS)}
    if all(char in digits for char in integer):
        yuan = int("".join(str(digits[char]) for char in integer))
    else:
        yuan, group, digit = 0, 0, None
        magnitude = {"十": 10, "百": 100, "千": 1000}
        previous = 10_000
        for char in integer:
            if char in digits:
                if digit not in (None, 0):
                    return None
                digit = digits[char]
            elif char == "万" and yuan == 0 and (group or digit):
                yuan, group, digit, previous = (group + (digit or 0)) * 10_000, 0, None, 10_000
            elif char in magnitude and magnitude[char] < previous:
                previous = magnitude[char]
                group += (1 if digit is None else digit) * previous
                digit = None
            else:
                return None
        if digit and previous > 10 and (len(integer) < 2 or integer[-2] != "零"):
            return None
        yuan += group + (digit or 0)
    return 100 * yuan + int("".join(str(digits[char]) for char in fraction).ljust(2, "0"))


def _parse_claim(clause):
    text = _normalize(clause.raw).strip(_QUOTATION_MARKS)
    denial = _DENIAL.fullmatch(text)
    if denial:
        return Claim(_clean_name(denial["name"]), None, clause.raw.strip())
    if "?" in _normalize(clause.separator) or _UNASSERTED.search(text):
        return None
    quote = _QUOTE.fullmatch(text)
    if not quote or not (quote["currency"] or quote["unit"]):
        return None
    amount = _cents(quote["value"])
    raw_name = quote["name"]
    name = "" if _REFERENCE.fullmatch(raw_name) else _clean_name(raw_name)
    if amount is None or (name and not _plain_name(name)):
        return None
    return Claim(name, amount, clause.raw.strip())


def match_price(subject, text, *, aliases=()):
    """Return subject, matched_subject, amount_cents and verbatim text, or None."""
    if not isinstance(subject, str) or not isinstance(text, str) or not _plain_name(_clean_name(subject)):
        return None
    names = {_name_key(_clean_name(name)) for name in (subject, *aliases) if name}
    matches = []
    previous = None
    prior_name = ""
    for clause in _clauses(text):
        claim = _parse_claim(clause)
        if claim and not claim.name and previous and previous.separator in {",", "，", "、"}:
            # Only an adjacent, explicit product label licenses a bare amount.
            label = _IDENTITY.fullmatch(_normalize(previous.raw))
            direct_name = _clean_name(label[1] if label else previous.raw)
            name = prior_name if claim.amount_cents is None else direct_name
            if _name_key(name) in names:
                claim = Claim(name, claim.amount_cents, text[previous.start:clause.end].strip())
        if claim and _name_key(claim.name) in names:
            matches.append(claim)
        previous, prior_name = clause, claim.name if claim else _clean_name(clause.raw)
    amounts = {match.amount_cents for match in matches}
    if len(amounts) != 1 or None in amounts:
        return None
    quote = matches[0]
    return {"subject": subject, "matched_subject": quote.name,
            "amount_cents": quote.amount_cents, "text": quote.text}


def price_subject_from_evidence(*sources):
    """Infer a sole explicit product from confirmed, caller-validated source fields.

    This intentionally requires auditable identity or price statements. Free-form
    footage that could discuss multiple products leaves the reference unresolved.
    """
    subjects = {}
    for source in sources:
        for clause in _clauses(source):
            text = _normalize(clause.raw)
            if not text:
                continue
            claim = _parse_claim(clause)
            identity = _IDENTITY.fullmatch(text)
            name = _clean_name(identity[1]) if identity else claim.name if claim else ""
            if not _plain_name(name):
                return None
            subjects[_name_key(name)] = name
    return next(iter(subjects.values())) if len(subjects) == 1 else None
