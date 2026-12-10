"""Match a stated goal to an effect explicitly described in a segment annotation."""

import re
import unicodedata


_GOAL = re.compile(
    r"(?:(?:怎样|如何|怎么|可以|才能|能够)(?:做)?(?:让|使|保护)|避免|防止|以免|以防)"
    r"([^，。；！？,.!?;]+)"
)
_ACTION_OUTCOME = re.compile(r"(?:以免|以防|避免|防止|从而|以便)([^，。；！？,.!?;]+)")
_HAN = re.compile(r"[\u3400-\u9fff]")
_FUNCTION_CHARACTERS = set("的了和在而于用把被不要能让可以从为去将就及也")


def requested_outcome(query):
    match = _GOAL.search(unicodedata.normalize("NFKC", query))
    return match[1] if match else ""


def content_characters(text):
    return "".join(char for char in _HAN.findall(text) if char not in _FUNCTION_CHARACTERS)


def documented_outcome(goal, action):
    requested = content_characters(goal)
    for marker in _ACTION_OUTCOME.finditer(action):
        stated = content_characters(marker[1])
        anchors = set(requested) & set(stated)
        if len(anchors) < 2:
            continue
        # A single shared phrase can name the object without matching the effect.
        # Require separated matching spans in both the goal and the annotation.
        spans = re.compile(f"[{''.join(sorted(anchors))}]+")
        if len(spans.findall(requested)) >= 2 and len(spans.findall(stated)) >= 2:
            return {"method": "action_outcome", "outcome": marker[1], "anchors": sorted(anchors)}
    return None
