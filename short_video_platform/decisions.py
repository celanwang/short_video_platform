"""Shared placements and the local advertising adapter."""

from dataclasses import dataclass

from .identity import sign


@dataclass(frozen=True)
class Candidate:
    video_id: str
    start_ms: int = 0
    creative_id: str | None = None
    search_evidence: dict | None = None


CAMP_KIT_AD = Candidate("B", creative_id="camp-kit")
CREATIVES = {"camp-kit": {"label": "广告", "landing_url": "/sponsor"}}


def search_sponsor(query, choices):
    if "装备包" in query and any(item.video_id == CAMP_KIT_AD.video_id for item in choices):
        return [CAMP_KIT_AD, *choices]
    return choices


def feed_sponsor(choices, eligible):
    if not eligible:
        return choices
    natural = [choice for choice in choices if choice.video_id != CAMP_KIT_AD.video_id]
    return [*natural[:2], CAMP_KIT_AD, *natural[2:]]


def ad_token(session, entry_id, video_id, creative_id):
    return sign("ad", session, entry_id, video_id, creative_id)


def advertisement(session, entry_id, video_id, creative_id):
    return {
        "creative_id": creative_id,
        **CREATIVES[creative_id],
        "token": ad_token(session, entry_id, video_id, creative_id),
    }
