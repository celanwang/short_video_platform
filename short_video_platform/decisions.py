"""Placement identity shared by search, recommendations, and advertising."""

from dataclasses import dataclass

from .identity import sign


@dataclass(frozen=True)
class Candidate:
    video_id: str
    start_ms: int = 0
    search_evidence: dict | None = None
    campaign: dict | None = None


def ad_token(session, entry_id, video_id, creative_id, campaign_id=None):
    parts = (session, entry_id, video_id, creative_id)
    return sign("ad", *parts, campaign_id) if campaign_id else sign("ad", *parts)


def advertisement(session, entry_id, candidate):
    campaign = candidate.campaign
    creative_id, campaign_id = campaign["creative_id"], campaign["campaign_id"]
    return {
        "creative_id": creative_id, "campaign_id": campaign_id,
        "label": "广告", "landing_url": campaign["landing_url"],
        "token": ad_token(session, entry_id, candidate.video_id, creative_id, campaign_id),
    }
