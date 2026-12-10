from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from short_video_platform import lists
from short_video_platform.__main__ import initialize
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_ad_ledger import balances, click
from test_advertising import fetch
from test_events import event, send


NAME = "云翼天幕轻量款"
OTHER_NAME = "云翼天幕加宽款"
PRODUCT = "cloud-tarp-light"
OTHER_PRODUCT = "cloud-tarp-wide"
VIDEO = "cloud-tarp-video"
CAMPAIGN = "outdoor-tarp-cpc"
LANDING = f"/sponsor/{PRODUCT}"
LANDING_SOURCE = LANDING + "#sample-price"
MEDIA_SOURCE = f"video:{VIDEO}#segment:quote"
PRICE_QUESTION = f"{NAME}多少钱"


@pytest.fixture
def tarp_offer(client):
    with connect() as conn:
        conn.execute("""
            INSERT INTO videos (id, title, media_key, duration_ms, segments)
            VALUES (%s, %s, 'C.mp4', 22000, %s)
            """, (VIDEO, NAME, Jsonb([
                {"id": "quote", "start_ms": 6000, "end_ms": 11000,
                 "text": f"{NAME}售价 89.90 元", "action": "展开天幕"},
            ])))
        conn.execute("""
            INSERT INTO ad_products (product_id, name, aliases, landing_copy)
            VALUES (%s, %s, ARRAY['云翼天幕', '轻量天幕'], '云翼户外轻量天幕。'),
                   (%s, %s, ARRAY['云翼天幕'], '云翼户外加宽天幕。')
            """, (PRODUCT, NAME, OTHER_PRODUCT, OTHER_NAME))
        conn.execute("INSERT INTO ad_product_media VALUES (%s, %s)", (PRODUCT, VIDEO))
        conn.execute("""
            INSERT INTO ad_campaigns (
                campaign_id, creative_id, video_id, product_id, product_name, creative_text,
                product_aliases, keywords, landing_url, price_cents, price_source, scenes,
                bid_cents, budget_cents, frequency_cap, frequency_window_seconds, advertiser_id
            ) VALUES (
                %s, 'cloud-tarp-light-creative', %s, %s, %s, '云翼户外自报 89.90 元',
                ARRAY['云翼天幕', '轻量天幕', '云翼天幕加宽款'], ARRAY[]::text[], %s, 8990, %s,
                ARRAY['search', 'feed'], 150, 450, 4, 1800, 'cloud-outdoor'
            )
            """, (CAMPAIGN, VIDEO, PRODUCT, NAME, LANDING, MEDIA_SOURCE))
    try:
        yield
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM ad_ledger WHERE campaign_id = %s", (CAMPAIGN,))
            conn.execute("DELETE FROM ad_campaigns WHERE campaign_id = %s", (CAMPAIGN,))
            conn.execute("DELETE FROM ad_product_media WHERE product_id = %s", (PRODUCT,))
            conn.execute("DELETE FROM ad_products WHERE product_id = ANY(%s)", ([PRODUCT, OTHER_PRODUCT],))
            conn.execute("DELETE FROM videos WHERE id = %s", (VIDEO,))


def candidate_for(reply, campaign_id=CAMPAIGN):
    snapshot = replay(reply["request_id"])["decision"]["advertising"]
    return next(record for record in snapshot["candidates"] if record["campaign"]["campaign_id"] == campaign_id)


def point_to_landing(conn, text):
    conn.execute("UPDATE ad_products SET landing_quote = %s WHERE product_id = %s", (text, PRODUCT))
    conn.execute("UPDATE ad_campaigns SET price_source = %s WHERE campaign_id = %s",
                 (LANDING_SOURCE, CAMPAIGN))


def test_two_advertisers_verify_material_and_dedupe_organically_indexed_video(tarp_offer, client, monkeypatch):
    namespace = "tarp-ads-" + uuid4().hex
    monkeypatch.setenv("SEARCH_NAMESPACE", namespace)
    try:
        with connect() as conn:
            index_catalog(conn)
        default = fetch(client, "default", "山径营地装备包多少钱")
        assert default["items"][0]["ad"]["campaign_id"] == "camp-kit-cpc"
        assert candidate_for(default, "camp-kit-cpc")["campaign"]["advertiser_id"] == "mountain-trail"
        assert balances() == (200, 100, 0)

        mixed = fetch(client, "mixed", PRICE_QUESTION)
        [item] = [item for item in mixed["items"] if item["video_id"] == VIDEO]
        assert item["ad"]["campaign_id"] == CAMPAIGN
        assert item["ad"]["landing_url"] == LANDING
        assert item["play_url"] == "/media/C.mp4" and item["start_ms"] == 6000
        trace = replay(mixed["request_id"])
        assert VIDEO in trace["decision"]["natural_order"]
        selected = trace["decision"]["mixing"]["selected"]
        assert selected["removed_natural"] == [VIDEO]
        offer = candidate_for(mixed)
        assert offer["campaign"]["advertiser_id"] == "cloud-outdoor"
        proof = offer["evidence"]["verified_offer"]
        assert proof["source"] == MEDIA_SOURCE and proof["source_kind"] == "video_segment"
        assert proof["amount_cents"] == 8990 and proof["match"]["text"] == f"{NAME}售价 89.90 元"
        assert f"<h1>{NAME}</h1>" in client.get(item["ad"]["landing_url"]).raise_for_status().text

        payment = click(item)
        impression = event(item, "impression")
        assert send(client, payment, impression, payment).status_code == 204
        charge = replay(mixed["request_id"])["ledger"][0]
        assert (charge["campaign_id"], charge["amount_cents"], charge["state"]) == (CAMPAIGN, 150, "settled")
        assert balances() == (200, 100, 0)

        with connect() as conn:
            conn.execute("UPDATE ad_campaigns SET enabled = false WHERE campaign_id = %s", (CAMPAIGN,))
        pure = fetch(client, "pure", PRICE_QUESTION)
        [result] = [entry for entry in pure["items"] if entry["video_id"] == VIDEO]
        assert "ad" not in result
        assert fetch(client, "mixed", PRICE_QUESTION) == mixed
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM search_indexes WHERE namespace = %s", (namespace,))
        with Vespa(timeout=10) as vespa:
            vespa.remove_inactive(namespace, None)


@pytest.mark.parametrize("query", ["云翼天幕多少钱", f"{OTHER_NAME}多少钱"])
def test_ambiguous_alias_and_another_variant_cannot_target_the_light_model(tarp_offer, client, query):
    reply = fetch(client, "wrong-model", query)
    assert candidate_for(reply)["filter"] == "unverified_product"
    assert not any(item.get("ad", {}).get("campaign_id") == CAMPAIGN for item in reply["items"])
    verified = fetch(client, "unique-product-alias", "轻量天幕多少钱")
    assert candidate_for(verified)["evidence"]["verified_offer"]["product_id"] == PRODUCT


@pytest.mark.parametrize("kind,expected", [
    ("spoofed_page", "unverified_price"),
    ("missing_segment", "unverified_price"),
    ("different_variant_quote", "unverified_price"),
    ("different_video", "unverified_product"),
])
def test_untrusted_sources_cannot_supply_the_amount(tarp_offer, client, kind, expected):
    with connect() as conn:
        if kind == "spoofed_page":
            conn.execute("UPDATE ad_products SET landing_quote = %s WHERE product_id = %s",
                         (f"{OTHER_NAME}售价89.90元", OTHER_PRODUCT))
            conn.execute("UPDATE ad_campaigns SET price_source = %s WHERE campaign_id = %s",
                         (f"/sponsor/{OTHER_PRODUCT}#sample-price", CAMPAIGN))
        elif kind == "missing_segment":
            conn.execute("UPDATE ad_campaigns SET price_source = %s WHERE campaign_id = %s",
                         (f"video:{VIDEO}#segment:ad-copy", CAMPAIGN))
        elif kind == "different_variant_quote":
            point_to_landing(conn, f"{OTHER_NAME}售价89.90元")
        else:
            conn.execute("UPDATE ad_campaigns SET video_id = 'B' WHERE campaign_id = %s", (CAMPAIGN,))
    reply = fetch(client, "untrusted", PRICE_QUESTION)
    assert candidate_for(reply)["filter"] == expected
    assert replay(reply["request_id"])["ledger"] == []


def test_local_quote_changes_future_eligibility_and_keeps_snapshots(tarp_offer, client):
    with connect() as conn:
        point_to_landing(conn, f"{NAME}售价 89.90 元")
    baseline = fetch(client, "original-quote", PRICE_QUESTION)
    original = candidate_for(baseline)["evidence"]["verified_offer"]
    assert original["source_kind"] == "landing" and original["amount_cents"] == 8990
    assert 'id="sample-price"' in client.get(LANDING).raise_for_status().text
    assert "89.90" in client.get(LANDING).text

    with connect() as conn:
        conn.execute("UPDATE ad_products SET landing_quote = %s WHERE product_id = %s",
                     (f"{NAME}售价 99.90 元", PRODUCT))
    assert "99.90" in client.get(LANDING).raise_for_status().text
    denied = fetch(client, "after-page-change", PRICE_QUESTION)
    assert candidate_for(denied)["filter"] == "unverified_price"
    assert replay(denied["request_id"])["ledger"] == []

    with connect() as conn:
        conn.execute("UPDATE ad_campaigns SET price_cents = 9990 WHERE campaign_id = %s", (CAMPAIGN,))
    approved = fetch(client, "after-offer-change", PRICE_QUESTION)
    assert candidate_for(approved)["evidence"]["verified_offer"]["amount_cents"] == 9990
    assert fetch(client, "original-quote", PRICE_QUESTION) == baseline
    assert candidate_for(baseline)["evidence"]["verified_offer"] == original


def test_price_changed_between_recall_and_reservation_cannot_be_delivered(tarp_offer, client, monkeypatch):
    with connect() as conn:
        point_to_landing(conn, f"{NAME}售价 89.90 元")
    recall = lists.recall_campaigns

    def change_price_after_recall(*args):
        result = recall(*args)
        assert result[1][0].campaign["campaign_id"] == CAMPAIGN
        with connect() as conn:
            conn.execute("UPDATE ad_products SET landing_quote = %s WHERE product_id = %s",
                         (f"{NAME}售价 99.90 元", PRODUCT))
        return result

    monkeypatch.setattr(lists, "recall_campaigns", change_price_after_recall)
    response = fetch(client, "reprice-during-selection", PRICE_QUESTION)
    snapshot = replay(response["request_id"])
    assert snapshot["ledger"] == []
    assert snapshot["decision"]["mixing"]["reservation_failures"] == {CAMPAIGN: "offer_changed"}
    assert response["items"] == []


def test_existing_campaign_gains_trusted_link_without_resetting_bid_or_page(client):
    with connect() as conn:
        conn.execute("""
            UPDATE ad_campaigns SET product_id = NULL, advertiser_id = NULL, bid_cents = 137
            WHERE campaign_id = 'camp-kit-cpc'
            """)
        conn.execute("""
            UPDATE ad_products SET landing_quote = '山径营地装备包售价 199.50 元'
            WHERE product_id = 'camp-kit'
            """)
    try:
        initialize()
        initialize()
        with connect() as conn:
            migrated = conn.execute("""
                SELECT product_id, advertiser_id, bid_cents, price_cents
                FROM ad_campaigns WHERE campaign_id = 'camp-kit-cpc'
                """).fetchone()
        assert migrated == {"product_id": "camp-kit", "advertiser_id": "mountain-trail",
                            "bid_cents": 137, "price_cents": 19900}
        assert "199.50" in client.get("/sponsor").raise_for_status().text
        reply = fetch(client, "migrated-stale-price", "山径营地装备包多少钱")
        assert candidate_for(reply, "camp-kit-cpc")["filter"] == "unverified_price"
        assert replay(reply["request_id"])["ledger"] == []
    finally:
        with connect() as conn:
            conn.execute("UPDATE ad_campaigns SET bid_cents = 100 WHERE campaign_id = 'camp-kit-cpc'")
            conn.execute("""
                UPDATE ad_products SET landing_quote = '山径营地装备包售价 199.00 元'
                WHERE product_id = 'camp-kit'
                """)
