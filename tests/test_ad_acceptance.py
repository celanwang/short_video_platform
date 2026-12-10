from collections import Counter
import json
from math import ceil
from time import perf_counter
from uuid import uuid4

from psycopg.types.json import Jsonb

from short_video_platform.ad_ledger import release_due
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_ad_ledger import balances, click, make_due
from test_events import event, send
from test_lists import post_list
from test_replay import database_now


QUERY_PRICE = "这套装备包多少钱"


def summarize(samples):
    def ratio(count, total):
        return round(count / total, 4) if total else None

    natural_present = 0
    first_answer_preserved = 0
    ad_positions = Counter()
    reserved = exposed = released = settled = 0
    latency = []
    for sample in samples:
        trace, elapsed = sample
        latency.append(elapsed)
        natural = trace["decision"]["mixing"]["natural"]["items"]
        actual = trace["decision"]["mixing"]["selected"]
        if natural:
            natural_present += 1
            first = actual["items"][0]
            first_answer_preserved += all(first[key] == natural[0][key] for key in ("video_id", "start_ms"))
        if actual["position"] is not None:
            ad_positions[str(actual["position"])] += 1
        for entry in trace["ledger"]:
            reserved += 1
            exposed += entry["exposure_event_id"] is not None
            released += entry["state"] == "released"
            settled += entry["state"] == "settled"

    zero_ads = len(samples) - sum(ad_positions.values())
    return {
        "samples": len(samples), "natural_first_samples": natural_present,
        "first_answer_preserved": first_answer_preserved,
        "first_answer_preserved_rate": ratio(first_answer_preserved, natural_present),
        "ad_positions": dict(ad_positions), "zero_ads": zero_ads, "zero_ad_rate": ratio(zero_ads, len(samples)),
        "reservations": reserved, "exposed": exposed, "released": released, "settled": settled,
        "exposure_after_reservation_rate": ratio(exposed, reserved),
        "expired_release_rate": ratio(released, reserved),
        "p95_ms": round(sorted(latency)[ceil(len(latency) * .95) - 1], 2),
    }


def test_real_http_acceptance_report(client, monkeypatch):
    name = "ads-acceptance-" + uuid4().hex
    monkeypatch.setenv("SEARCH_NAMESPACE", name)
    monkeypatch.setenv("SEARCH_CONTEXT", "source")
    price_comparison = f"compare-{uuid4().hex[:8]}"
    evidence = "山径营地装备包价格对比。原套装售价 199 元，带备用地钉的组合 219 元。"
    with connect() as conn:
        conn.execute("""
            INSERT INTO videos (id, title, media_key, duration_ms, description, segments)
            VALUES (%s, %s, 'C.mp4', 22000, %s, %s)
            """, (price_comparison, "山径营地装备包同款比价", evidence, Jsonb([
                {"id": "price-compare", "start_ms": 6000, "end_ms": 15000, "text": evidence},
            ])))
    try:
        with connect() as conn:
            index_catalog(conn)
        run_sessions(client, price_comparison)
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = %s", (price_comparison,))
            conn.execute("DELETE FROM search_indexes WHERE namespace = %s", (name,))
        with Vespa(timeout=10) as vespa:
            vespa.remove_inactive(name, None)


def run_sessions(client, price_comparison):
    cases = [
        ("tutorial", "雨天怎么搭外帐", None),
        ("refused", QUERY_PRICE + "，不要带货", None),
        ("search_settled", QUERY_PRICE, "search"),
        ("feed_settled", QUERY_PRICE, "feed"),
        ("abandoned", QUERY_PRICE, None),
        ("unverified_product", "海风装备包多少钱", None),
    ]
    samples = {"search": [], "feed": []}
    journey = None
    for label, query, opens_ad in cases:
        client.cookies.clear()
        initial = post_list(client, "feed", "initial", {}).raise_for_status().json()
        origin = initial["items"][0]
        assert origin["video_id"] == "A"
        watched = event(origin, "watch", from_ms=35000, to_ms=48000, occurred_at=database_now())
        assert send(client, watched).status_code == 204
        replies = {}
        latency = {}
        for scene in ("search", "feed"):
            body = ({"query": query, "source_entry_id": origin["entry_id"]} if scene == "search"
                    else {"source_request_id": replies["search"]["request_id"]})
            start = perf_counter()
            reply = post_list(client, scene, label, body).raise_for_status().json()
            latency[scene] = (perf_counter() - start) * 1000
            replies[scene] = reply
            paid = [item for item in reply["items"] if item.get("ad")]
            expected_paid = label in {"search_settled", "feed_settled", "abandoned"} and not (
                scene == "feed" and label == "search_settled"
            )
            assert len(paid) == int(expected_paid), (label, scene, reply)
            assert post_list(client, scene, label, body).json() == reply
            if scene == opens_ad:
                [item] = paid
                impression = event(item, "impression", occurred_at=database_now())
                payment = click(item, occurred_at=database_now())
                assert send(client, impression, payment).status_code == 204
            elif label == "abandoned" and scene == "search":
                make_due(reply["request_id"])
                release_due()

        for scene, response in replies.items():
            request_id = response["request_id"]
            trace = replay(request_id, compare=True)
            terminal = [row["state"] for row in trace["ledger"]]
            if terminal == ["reserved"]:
                make_due(request_id)
                release_due()
                trace = replay(request_id, compare=True)
                terminal = [row["state"] for row in trace["ledger"]]
                assert terminal == ["released"]
            if opens_ad == scene:
                assert terminal == ["settled"]
            samples[scene].append((trace, latency[scene]))
            if label == "feed_settled" and scene == "feed":
                compare = trace["decision"]["mixing"]
                assert compare["natural"]["items"][0]["video_id"] == price_comparison
                assert compare["selected"]["position"] == 1
                assert compare["selected"]["shifted"][0] == {
                    "video_id": price_comparison, "from": 1, "to": 2,
                }
                assert compare["reservation"]["amount_cents"] == 100
                assert trace["ledger"][0]["amount_cents"] == 100
                assert watched["event_id"] in trace["decision"]["feedback"]["visible_watch_event_ids"]
                journey = trace

    assert balances() == (100, 0, 200)
    stats = {scene: summarize(rows) for scene, rows in samples.items()}
    assert stats["search"]["reservations"] == 3 and stats["feed"]["reservations"] == 2
    assert stats["search"]["released"] == 2 and stats["feed"]["released"] == 1
    assert stats["search"]["exposed"] == stats["feed"]["exposed"] == 1
    assert journey is not None
    print("AD_ACCEPTANCE " + json.dumps({"metrics": stats, "journey": journey},
                                       ensure_ascii=False, default=lambda value: value.isoformat()))
