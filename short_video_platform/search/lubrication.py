"""Ground lubrication instructions in an operation on the requested part."""

import re
import unicodedata

from .price import _clauses


_ASK = r"(?:怎么|怎样|如何|用什么方法)"
_OIL = r"(?:润滑[油剂]|链条油|机油|润滑脂|油脂|油)"
_APPLY = r"(?:滴(?:加|涂|入)?|点(?:涂|滴)?|涂(?:抹|布)?|喷(?:上|涂)?|抹|上|加|补(?:充)?|添)"
_DIRECT = r"(?:上油|补油|注油|润滑(?![油剂脂瓶]))"
_OPERATION = rf"(?:{_DIRECT}|{_APPLY}(?:上|入|一点|少量|一些|点|些)?\s*{_OIL})"
_REQUEST = re.compile(_OPERATION)
_GUIDE = re.compile(_ASK + r"|步骤|方法|的做法|教程")
_OTHER_ACTION = re.compile(_ASK + r"(?:才能|把|用[^，。]{1,12})?(?:擦|刷|清洗|清理|去掉|除去)")
_PRIOR_APPLICATION = re.compile(rf"{_OPERATION}(?:完|了)?(?:之|以)?后\s*(?={_OTHER_ACTION.pattern})")
_TARGET_PREFIX = re.compile(r"^(?:请问|我想知道|我想|想|要|该|应该|能|正确|给|为|向|往|把|将|在|对着)\s*")
_TARGET_SUFFIX = re.compile(r"(?:上面|表面|上|处|该|应该|要|的)?\s*$")
_TARGET = re.compile(r"[\u3400-\u9fffa-zA-Z0-9_-]{2,24}")
_UNSUPPORTED = re.compile(r"是否|能否|能不能|要不要|需要吗|何时|多久|用哪|用什么油|为什么|不用|不要|不能|不必|别")
_UNASSERTED = re.compile(
    r"没[有给为]|未|并非|不是|不应|不用|不必|不要|无需|不能|别|展示|介绍|讲解|提到|"
    r"准备|打算|计划|用于|用来|如果|假如|是否|可能|如何|怎样|怎么"
)
_CONDITIONAL = re.compile(r"^(?:如果|假如|假设|若|除非)")
_ALIASES = {"车链": "链条", "传动链": "链条", "自行车链条": "链条", "单车链条": "链条", "自行车链": "链条"}


def foreground_action(query):
    """Keep the object and requested cleanup, dropping a completed oiling step."""
    return _PRIOR_APPLICATION.sub(" ", query)


def requested_part(query):
    """Return the named part in a how-to request about applying lubricant."""
    for clause in reversed(tuple(_clauses(query))):
        text = clause.raw.strip()
        if not _GUIDE.search(text) or _UNSUPPORTED.search(text) or _OTHER_ACTION.search(text):
            continue
        operation = _REQUEST.search(text)
        if not operation:
            continue
        prefix = _GUIDE.sub("", text[:operation.start()]).strip()
        suffix = _GUIDE.sub("", text[operation.end():]).strip()
        part = prefix or suffix
        while marker := _TARGET_PREFIX.match(part):
            part = part[marker.end():]
        part = _TARGET_SUFFIX.sub("", part).rsplit("的", 1)[-1].strip()
        if _TARGET.fullmatch(part):
            return _ALIASES.get(part, part)
    return None


def documented_application(part, sources):
    aliases = (part, *(alias for alias, canonical in _ALIASES.items() if canonical == part))
    target = "(?:" + "|".join(map(re.escape, sorted(aliases, key=len, reverse=True))) + ")"
    surface = rf"{target}(?:的(?:表面|滚子|滚轮|接缝)|表面|上面|上|处)?"
    phrase_end = r"(?=$|\s|之后|以后|然后|再|并|使|让|后(?:$|再|并|使|让))"
    # Bind the part to the operation inside one source clause. Words about
    # lubricant and the part in separate actions do not form an instruction.
    application = re.compile(
        rf"(?:给|为|向|往|在|对着)\s*{surface}\s*(?:均匀|逐个|分别|再|轻轻)?\s*{_OPERATION}{phrase_end}"
        rf"|(?:^|[\s:：]){surface}\s*{_OPERATION}{phrase_end}"
        rf"|润滑\s*{surface}{phrase_end}"
        rf"|{_APPLY}\s*{_OIL}\s*(?:到|至|在|于|沿(?:着)?)\s*{surface}{phrase_end}"
        rf"|(?:把|将)\s*{_OIL}\s*{_APPLY}\s*(?:到|至|在|于|沿(?:着)?)\s*{surface}{phrase_end}"
        rf"|{_OIL}\s*(?:沿(?:着)?|顺着|滴到)\s*{surface}(?:分布|流(?:动|入|到|淌)|渗入|渗进|铺开)"
    )
    for field, source in sources.items():
        hypothetical = False
        for clause in _clauses(source):
            text = unicodedata.normalize("NFKC", clause.raw).strip()
            hypothetical = hypothetical or bool(_CONDITIONAL.match(text))
            separator = unicodedata.normalize("NFKC", clause.separator)
            if not hypothetical and "?" not in separator and not _UNASSERTED.search(text) and application.search(text):
                return {"method": "lubricant_application", "subject": part,
                        "field": field, "text": clause.raw.strip()}
            if separator not in {",", "、"}:
                hypothetical = False
    return None
