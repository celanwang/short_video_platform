"""Compare full slates using scores on a common scale."""

from decimal import Decimal


VERSION = "page-value-v3"
SCORE_MODEL = "local-evidence-v1"
POSITIONS = {"search": (1, 2), "feed": (1, 2)}
DISCOUNT = {"search": 0.85, "feed": 0.60}
PAGE_SIZE = {"search": 12, "feed": 4}
CLICK_VALUE_PER_CENT = 0.20
# An extra tile consumes screen space or a swipe. Charge only when the page grows.
EXTRA_SLOT_COST = 0.50
AD_PROBABILITIES = {
    "product_price": (0.75, 0.11),
    "product_title": (0.62, 0.05),
    "documented_action": (0.55, 0.06),
}


def placement_value(video_id, start_ms, watch_probability, *, campaign_id=None,
                    bid_cents=0, click_probability=0, click_value_per_cent=CLICK_VALUE_PER_CENT):
    content_value = 10 * Decimal(str(watch_probability))
    click_value = bid_cents * Decimal(str(click_value_per_cent)) * Decimal(str(click_probability))
    return {
        "video_id": video_id, "start_ms": start_ms, "campaign_id": campaign_id,
        "effective_watch_probability": watch_probability, "content_value": float(content_value),
        "click_probability": click_probability, "click_probability_is_position_adjusted": False,
        "bid_cents": bid_cents, "click_value_per_cent": click_value_per_cent,
        "click_value": float(click_value),
    }


def natural_watch_probability(scene, candidate, decision):
    if scene == "feed":
        score = decision["candidates"][candidate.video_id]["total"]
        return round(0.45 + 0.5 * score, 6)
    evidence = candidate.search_evidence or {}
    base = 0.8 if evidence.get("segment_id") or decision["query_plan"]["facts"] else 0.68
    return round(base + 0.01 * min(5, len(evidence.get("term_overlap", []))), 6)


def mixing_inputs(scene, natural, paid, decision):
    scored_natural = [
        placement_value(choice.video_id, choice.start_ms, natural_watch_probability(scene, choice, decision))
        for choice in natural
    ]
    # The paired comparison supports applying freshness on full continuation slates.
    freshness = {}
    if (scene == "feed" and len(scored_natural) >= PAGE_SIZE[scene]
            and decision.get("pagination", {}).get("previous_feed_request_id")):
        freshness = {candidate["campaign"]["campaign_id"]: candidate["price_freshness"]
                     for candidate in decision["advertising"]["candidates"] if "price_freshness" in candidate}
    scored_ads = []
    for choice in paid:
        watch, click = AD_PROBABILITIES[choice.search_evidence["method"]]
        campaign_id = choice.campaign["campaign_id"]
        placement = placement_value(
            choice.video_id, choice.start_ms, watch,
            campaign_id=campaign_id, bid_cents=choice.campaign["bid_cents"],
            click_probability=click,
        )
        if campaign_id in freshness:
            placement["price_intent_weight"] = freshness[campaign_id]["weight"]
        scored_ads.append(placement)
    return {
        "version": VERSION, "score_model": SCORE_MODEL, "page_size": PAGE_SIZE[scene],
        "paid_positions": list(POSITIONS[scene]),
        "position_weights": [round(DISCOUNT[scene] ** i, 8) for i in range(PAGE_SIZE[scene])],
        "extra_slot_cost": EXTRA_SLOT_COST,
        "natural": scored_natural, "paid": scored_ads,
    }


def page_score(choices, weights):
    score = Decimal(0)
    for choice, weight in zip(choices, weights):
        discount = Decimal(str(weight))
        intent_weight = Decimal(str(choice.get("price_intent_weight", 1)))
        click_discount = 1 if choice["click_probability_is_position_adjusted"] else discount
        score += intent_weight * (Decimal(str(choice["content_value"])) * discount
                                  + Decimal(str(choice["click_value"])) * click_discount)
    return score


def identity(choice):
    return {key: choice[key] for key in ("video_id", "start_ms", "campaign_id")}


def compare_pages(inputs, blocked=None):
    """Recalculate from frozen inputs without accessing a campaign or ledger."""
    blocked = blocked or {}
    size = inputs["page_size"]
    weights = inputs["position_weights"]
    natural = inputs["natural"][:size]
    natural_score = page_score(natural, weights)
    cost_per_slot = Decimal(str(inputs.get("extra_slot_cost", 0)))
    baseline = {"items": [identity(choice) for choice in natural], "score": float(natural_score),
                "position": None, "campaign_id": None, "gain": 0.0}
    best, best_score = baseline, natural_score
    options = []
    old_positions = {choice["video_id"]: i for i, choice in enumerate(natural, 1)}

    for ad in inputs["paid"]:
        campaign_id = ad["campaign_id"]
        remainder = [choice for choice in inputs["natural"] if choice["video_id"] != ad["video_id"]]
        for position in inputs["paid_positions"]:
            if position > size or position > len(remainder) + 1:
                options.append({"campaign_id": campaign_id, "position": position, "filter": "position_unavailable"})
                continue
            ordered = [*remainder[:position - 1], ad, *remainder[position - 1:]][:size]
            raw_score = page_score(ordered, weights)
            added_slots = max(0, len(ordered) - len(natural))
            display_cost = cost_per_slot * added_slots
            score = raw_score - display_cost
            new_positions = {choice["video_id"]: i for i, choice in enumerate(ordered, 1)
                             if choice["campaign_id"] is None}
            option = {
                "items": [identity(choice) for choice in ordered],
                "position": position, "campaign_id": campaign_id,
                "score": float(score), "gain": float(score - natural_score),
                "shifted": [{"video_id": vid, "from": previous, "to": new_positions[vid]}
                            for vid, previous in old_positions.items()
                            if vid in new_positions and previous != new_positions[vid]],
                "removed_natural": [vid for vid in old_positions if vid not in new_positions],
                "filter": blocked.get(campaign_id) or (
                    "tied_natural" if score == natural_score else
                    "below_append_cost" if score < natural_score < raw_score else
                    "below_natural" if score < natural_score else None
                ),
            }
            if "extra_slot_cost" in inputs:
                option.update(added_slots=added_slots, extra_slot_cost=float(display_cost),
                              raw_score=float(raw_score), raw_gain=float(raw_score - natural_score))
            options.append(option)
            if option["filter"] is None and score > best_score:
                best, best_score = option, score

    for option in options:
        if option is not best and option["filter"] is None:
            option["filter"] = "better_page"
    return {"inputs": inputs, "natural": baseline, "options": options, "selected": best}


def selected_candidates(selection, natural, paid):
    by_id = {(item.video_id, None): item for item in natural}
    by_id.update({(item.video_id, item.campaign["campaign_id"]): item for item in paid})
    return [by_id[item["video_id"], item["campaign_id"]] for item in selection["items"]]
