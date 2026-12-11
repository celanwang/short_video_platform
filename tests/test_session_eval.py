"""Development replay of two non-camping domains through the frozen HTTP decision path."""

import json
import os
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from uuid import uuid4

from imageio_ffmpeg import get_ffmpeg_exe
from PIL import Image, ImageDraw
from psycopg.types.json import Jsonb
import pytest

from conftest import database_schema
from scripts.session_eval import DOMAINS
from short_video_platform.__main__ import initialize
from short_video_platform.ad_catalog import landing_path, LANDING_PRICE_FRAGMENT
from short_video_platform.catalog import media_dir
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import documents, index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_advertising_pages import account_for
from test_events import event, send
from test_lists import post_list
from test_replay import database_now

TOPICS = json.loads(DOMAINS.read_text())


def segment(name, start, end, text, action=""):
    return {"id": name, "start_ms": start, "end_ms": end, "text": text, "action": action}


def materials(topic):
    product, other = topic["product"], topic["other_product"]
    task, follow, change = topic["procedure"], topic["next_action"], topic["switch_action"]
    quote = f"{product}售价{topic['price_yuan']}元。"
    return {
        "00-source": (
            topic["source_title"],
            [
                segment("procedure", 1000, 6000, task, task),
                segment("product", 6000, 11000, f"商品：{product}"),
                segment("two", 11000, 18000, f"左边是{product}，右边是{other}。", "比较两件商品"),
            ],
        ),
        "guide": (topic["question"], [segment("action", 3000, 11000, task, task)]),
        "follow": (follow, [segment("next", 2000, 14000, task + "，" + follow, follow)]),
        "quote": (product + "报价", [segment("price", 4000, 16500, quote)]),
        "creative": (product + "陈列", [segment("product", 1000, 14000, f"商品：{product}")]),
        "alternate": (other + "外观", [segment("product", 1000, 10000, f"商品：{other}")]),
        "different": (change, [segment("change", 1000, 16000, change, change)]),
        "question": (product + "能买吗", [segment("uncertain", 1000, 12000, "还没有确认价格。")]),
    }


def create_card(path, label, seconds=18):
    # Playback exercises the real range endpoint; these cards do not constitute visual ground truth.
    png = path.with_suffix(".png")
    image = Image.new("RGB", (224, 144), "#243849")
    draw = ImageDraw.Draw(image)
    draw.text((12, 42), "SYNTHETIC TEST CLIP", fill="white")
    draw.text((12, 72), label, fill="white")
    image.save(png)
    run(
        [
            get_ffmpeg_exe(),
            "-loglevel",
            "error",
            "-loop",
            "1",
            "-framerate",
            "2",
            "-i",
            str(png),
            "-t",
            str(seconds),
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(path),
        ],
        check=True,
    )
    png.unlink()


def seed_topic(conn, domain, topic, directory):
    conn.execute("UPDATE videos SET is_visible = false")
    conn.execute("UPDATE ad_campaigns SET enabled = false")
    rows = materials(topic)
    for suffix, (title, segments) in rows.items():
        video_id = f"{domain}-{suffix}"
        path = directory / f"{video_id}.mp4"
        create_card(path, video_id)
        conn.execute(
            """
            INSERT INTO videos(id,title,media_key,duration_ms,segments)
            VALUES (%s,%s,%s,18000,%s)
        """,
            (video_id, title, str(path.relative_to(media_dir())), Jsonb(segments)),
        )
    name, quote = topic["product"], f"{topic['product']}售价{topic['price_yuan']}元。"
    route = landing_path(domain)
    conn.execute(
        """
        INSERT INTO ad_products(product_id,name,aliases,landing_copy,landing_quote)
        VALUES (%s,%s,ARRAY[]::text[],%s,%s)
    """,
        (domain, name, name, quote),
    )
    conn.execute("INSERT INTO ad_product_media VALUES (%s,%s)", (domain, f"{domain}-creative"))
    conn.execute(
        """
        INSERT INTO ad_campaigns(campaign_id,creative_id,video_id,product_name,creative_text,product_aliases,
            keywords,landing_url,price_cents,price_source,scenes,bid_cents,budget_cents,frequency_cap,
            frequency_window_seconds,product_id,advertiser_id)
        VALUES (%s,%s,%s,%s,%s,ARRAY[]::text[],ARRAY[%s],%s,%s,%s,ARRAY['feed'],100,300,2,1800,%s,%s)
    """,
        (
            domain,
            domain,
            f"{domain}-creative",
            name,
            name,
            name,
            route,
            topic["price_yuan"] * 100,
            route + LANDING_PRICE_FRAGMENT,
            domain,
            domain,
        ),
    )


def set_sequence_catalog(conn, domain, topic, directory):
    # Each two-chapter card has the same watch duration under either intervention.
    for index in range(20):
        video_id = f"{domain}-practice-{index:02d}"
        path = directory / f"{video_id}.mp4"
        create_card(path, video_id, seconds=26)
        parts = [
            segment("same-product", 1000, 12000, f"商品：{topic['product']}"),
            segment("different-task", 13000, 24000, topic["switch_action"], topic["switch_action"]),
        ]
        conn.execute(
            """
            INSERT INTO videos(id,title,media_key,duration_ms,segments)
            VALUES (%s,%s,%s,26000,%s)
        """,
            (
                video_id,
                f"{topic['switch_action']}练习 {index + 1}",
                str(path.relative_to(media_dir())),
                Jsonb(parts),
            ),
        )


def show_creative(domain, visible):
    with connect() as conn:
        conn.execute("UPDATE videos SET is_visible=%s WHERE id=%s", (visible, f"{domain}-creative"))
        index_catalog(conn)


def submit(client, scene, key, **body):
    return post_list(client, scene, key, body).raise_for_status().json()


def record(client, item, kind, **values):
    data = event(item, kind, occurred_at=database_now(), **values)
    send(client, data).raise_for_status()
    return data["event_id"]


def get_origin(client, domain, topic):
    first = submit(client, "feed", "initial")
    video_id = f"{domain}-00-source"
    for item in first["items"]:
        if item["video_id"] == video_id:
            return item
    capture = submit(
        client,
        "search",
        "select-source",
        query=topic["source_title"],
        source_entry_id=first["items"][0]["entry_id"],
    )
    return next(x for x in capture["items"] if x["video_id"] == video_id)


def answer(video_id, left, right):
    return {
        "video_id": video_id,
        "answer_ms": [left, right],
        "start_ms": [max(0, left - 500), left + 500],
    }


def lookup_intervals(decision):
    # These are the isolated fixture's immutable media/segment boundaries.
    with connect() as conn:
        videos = conn.execute("SELECT * FROM videos ORDER BY id").fetchall()
    indexed = {
        hit["search_id"]: {
            "video_id": hit["video_id"],
            "segment_ms": [hit.get("start_ms", 0), hit.get("end_ms", hit["duration_ms"])],
        }
        for _, hit in documents(videos, "action")
    }
    return [indexed[k] for k in decision["candidate_ids"]]


def search_observations(search, answers):
    decision = search["decision"]
    hits = lookup_intervals(decision)
    items = [
        {
            "video_id": row["video_id"],
            "start_ms": row["start_ms"],
            "segment_ms": [row["evidence"]["start_ms"], row["evidence"]["end_ms"]],
        }
        for row in decision["mixing"]["natural_snapshot"]
    ]
    return {
        "request_id": search["request_id"],
        "query": search["query"],
        "answers": answers,
        "price_subject": decision["query_plan"].get("price_subject"),
        "candidate_video_ids": sorted({hit["video_id"] for hit in hits}),
        "candidate_segments": hits,
        "verified_video_ids": decision["natural_order"],
        "verified_segments": items if len(decision["natural_order"]) == len(items) else None,
        "items": items,
    }


def observed_case(domain, pair, arm, search, feed, answers, accepted, allowed, history):
    s, f = replay(search["request_id"]), replay(feed["request_id"])
    fd = f["decision"]
    natural = fd["mixing"]["natural_snapshot"]
    ads = [x for x in fd["advertising"]["candidates"] if x["campaign"]["campaign_id"] == domain]
    scores = [
        {
            "video_id": vid,
            "original": row["scores"]["original"],
            "watch": row["scores"]["watch"],
            "total": row["total"],
        }
        for vid, row in fd["candidates"].items()
        if "scores" in row
    ]
    return {
        "id": f"{domain}/{pair}/{arm}",
        "domain": domain,
        "source_kind": "synthetic",
        "split": "development",
        "pair_id": f"{domain}/{pair}",
        "branch": arm,
        "session_evidence": history,
        "ad_budget_cents": 300,
        "annotations": "scripted_development",
        "served_feedback": {
            "source_request_id": f["source_request_id"],
            "visible_watch_event_ids": fd["feedback"]["visible_watch_event_ids"],
            "actions": [
                {key: x[key] for key in ("video_id", "segment_id", "covered_ms", "rewatch_ms")}
                for x in fd["feedback"]["actions"]
            ],
        },
        "search": search_observations(s, answers),
        "recommendation": {
            "request_id": f["request_id"],
            "acceptable_video_ids": accepted,
            "natural_order": fd["natural_order"],
            "candidates": scores,
        },
        "ads": {
            "natural_first": {k: natural[0][k] for k in ("video_id", "start_ms")} if natural else None,
            "items": [
                {
                    "video_id": x["video_id"],
                    "start_ms": x["start_ms"],
                    "campaign_id": x.get("ad", {}).get("campaign_id"),
                }
                for x in f["items"]
            ],
            "eligible_campaign_ids": [x["campaign"]["campaign_id"] for x in ads if x["filter"] is None],
            "recalled_campaign_ids": [
                x["campaign"]["campaign_id"] for x in ads if any(x["channels"].values())
            ],
            "reserved_campaign_ids": [r["campaign_id"] for r in f["ledger"]],
            "allowed_campaign_ids": allowed,
            "expected_eligible_campaign_ids": allowed,
            "filter_reasons": {x["campaign"]["campaign_id"]: x["filter"] for x in ads},
            "ledger": [
                {k: r[k] for k in ("campaign_id", "state", "amount_cents")} for r in f["ledger"]
            ],
        },
    }


def run_arm(client, domain, topic, pair, treatment):
    arm = "treatment" if treatment else "control"
    client.cookies.clear()
    with connect() as conn:
        conn.execute("DELETE FROM ad_ledger WHERE campaign_id=%s", (domain,))
    origin = get_origin(client, domain, topic)
    base = f"{domain}-"
    history = [record(client, origin, "impression")]
    query = topic["question"]
    allowed = []
    answers = [
        answer(base + "00-source", 1000, 6000),
        answer(base + "guide", 3000, 11000),
        answer(base + "follow", 2000, 14000),
    ]
    accepted = [base + "guide", base + "follow"]
    if pair == "rewatch":
        history.append(record(client, origin, "watch", from_ms=1000, to_ms=6000))
        history.append(record(client, origin, "seek", from_ms=6000, to_ms=1000))
        if treatment:
            history.append(record(client, origin, "watch", from_ms=1000, to_ms=5500))
    elif pair == "reference":
        start, end = (11500, 17000) if treatment else (6500, 10500)
        history.append(record(client, origin, "watch", from_ms=start, to_ms=end))
        query = "刚才那个多少钱"
        answers = [] if treatment else [answer(base + "quote", 4000, 16500)]
        accepted = None if treatment else [base + "quote"]
        allowed = [] if treatment else [domain]
    elif pair == "refusal" or (pair == "explicit_price" and treatment):
        query = topic["product"] + "多少钱"
        answers = [answer(base + "quote", 4000, 16500)]
        accepted = [base + "quote"]
        if pair == "refusal" and treatment:
            query += "，不要带货"
        else:
            allowed = [domain]
    searched = submit(client, "search", "question", query=query, source_entry_id=origin["entry_id"])
    feed = submit(client, "feed", "returned", source_request_id=searched["request_id"])
    return observed_case(domain, pair, arm, searched, feed, answers, accepted, allowed, history)


def run_sequence(client, domain, topic, pair, treatment):
    """Show the same new offer after a product lookup and three real feed pages."""
    arm = "treatment" if treatment else "control"
    base = f"{domain}-"
    client.cookies.clear()
    with connect() as conn:
        conn.execute("DELETE FROM ad_ledger WHERE campaign_id=%s", (domain,))
    show_creative(domain, False)
    origin = get_origin(client, domain, topic)
    history = [record(client, origin, "impression")]
    price_query = topic["product"] + "多少钱"
    searched = submit(client, "search", "price", query=price_query, source_entry_id=origin["entry_id"])
    page = submit(client, "feed", "price-return", source_request_id=searched["request_id"])
    prior_pages = []
    view_different = pair == "ask_again" or treatment
    watched = []
    last = None
    for n in range(6):
        prior_pages.append([item["video_id"] for item in page["items"]])
        for item in page["items"]:
            history.append(record(client, item, "impression"))
            if item["video_id"].startswith(base + "practice-") and len(watched) < 10:
                start = 13000 if view_different else 1000
                history.append(record(client, item, "watch", from_ms=start, to_ms=start + 11000))
                watched.append(item["video_id"])
                last = item
        if len(watched) == 10:
            break
        assert page["items"], "development catalog exhausted before ten distinct watches"
        page = submit(client, "feed", f"scroll-{n}", previous_feed_request_id=page["request_id"])
    assert len(set(watched)) == 10
    if pair == "ask_again":
        if treatment:
            searched = submit(
                client, "search", "reaffirm", query=price_query, source_entry_id=last["entry_id"]
            )
        # Both arms return and request one more continuation, with the same campaign-release schedule.
        page = submit(client, "feed", "matched-return", source_request_id=searched["request_id"])
        prior_pages.append([x["video_id"] for x in page["items"]])
    opening = account_for(client, domain)
    assert (opening["available"], opening["held"], opening["settled"]) == (300, 0, 0)
    show_creative(domain, True)
    feed = submit(client, "feed", "offer-page", previous_feed_request_id=page["request_id"])
    trace = replay(feed["request_id"])
    accepted = (
        [base + "different", *[base + f"practice-{idx:02d}" for idx in range(20)]]
        if view_different
        else None
    )
    if pair == "ask_again" and treatment:
        accepted = [base + "quote", base + "creative"]
    case = observed_case(
        domain,
        pair,
        arm,
        searched,
        feed,
        [answer(base + "quote", 4000, 16500)],
        accepted,
        [domain],
        history,
    )
    case["sequence"] = {
        "pages_before_offer": prior_pages,
        "watched_video_ids": watched,
        "watch_segment": "different-task" if view_different else "same-product",
        "budget_before_offer": opening,
        "budget_after_offer": account_for(client, domain),
        "previous_feed_request_id": trace["previous_feed_request_id"],
        "offer_schedule": "creative becomes visible before final continuation in both arms",
    }
    return case


def add_fixed_orders(pair):
    common = set.intersection(
        *[{x["video_id"] for x in case["recommendation"]["candidates"]} for case in pair]
    )
    for case in pair:
        rec = case["recommendation"]
        scores = [x for x in rec["candidates"] if x["video_id"] in common]
        rec["fixed_candidate_ids"] = sorted(common)
        rec["orders"] = {
            mode: [x["video_id"] for x in sorted(scores, key=lambda x: (-x[score], x["video_id"]))]
            for mode, score in (("original", "original"), ("watch", "watch"), ("combined", "total"))
        }


@pytest.mark.parametrize("domain", list(TOPICS))
def test_paired_sessions(domain, client, monkeypatch):
    topic = TOPICS[domain]
    name = "sessions-" + uuid4().hex
    with database_schema(), TemporaryDirectory(dir=media_dir()) as directory:
        monkeypatch.setenv("SEARCH_NAMESPACE", name)
        monkeypatch.setenv("SEARCH_CONTEXT", "source")
        monkeypatch.setenv("SEARCH_RECALL", "lexical")
        monkeypatch.setenv("SEARCH_RERANK", "0")
        initialize()
        try:
            with connect() as conn:
                seed_topic(conn, domain, topic, Path(directory))
                index_catalog(conn)
            cases = []
            for pair in ("rewatch", "reference", "explicit_price", "refusal"):
                rows = [run_arm(client, domain, topic, pair, t) for t in (False, True)]
                add_fixed_orders(rows)
                cases.extend(rows)
                assert rows[0]["recommendation"]["orders"]["combined"]
            with connect() as conn:
                set_sequence_catalog(conn, domain, topic, Path(directory))
            for pair in ("switch", "ask_again"):
                rows = [run_sequence(client, domain, topic, pair, t) for t in (False, True)]
                add_fixed_orders(rows)
                cases.extend(rows)
            assert len(cases) == 12
            assert len({c["id"] for c in cases}) == len(cases)
            for case in cases:
                assert set(case["served_feedback"]["visible_watch_event_ids"]) <= set(
                    case["session_evidence"]
                )
                holds = case["ads"]["ledger"]
                assert len(holds) <= 1
                assert all(r["state"] == "reserved" and r["amount_cents"] == 100 for r in holds)
                assert case["ads"]["reserved_campaign_ids"] == [
                    x["campaign_id"] for x in case["ads"]["items"] if x["campaign_id"] is not None
                ]
            assert any(c["ads"]["reserved_campaign_ids"] == [domain] for c in cases)
            if destination := os.environ.get("SESSION_EVAL_EXPORT_DIR"):
                (Path(destination) / f"{domain}.json").write_text(json.dumps(cases, ensure_ascii=False))
        finally:
            with Vespa(timeout=30) as vespa:
                vespa.remove_inactive(name, None)
