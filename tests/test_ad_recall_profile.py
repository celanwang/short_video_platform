import json
from math import ceil
from statistics import median
from time import perf_counter

from short_video_platform.advertising import recall_campaigns
from short_video_platform.db import connect
from short_video_platform.search.query import prepare


class CountQueries:
    def __init__(self, connection):
        self.connection = connection
        self.statements = 0

    def execute(self, *args, **kwargs):
        self.statements += 1
        return self.connection.execute(*args, **kwargs)

    def transaction(self):
        return self.connection.transaction()


def test_campaign_recall_profile(client):
    results = []
    plan = prepare("山径营地装备包多少钱").snapshot()
    repeats = 25
    try:
        for campaigns in (1, 10, 100):
            with connect() as conn:
                conn.execute("DELETE FROM ad_campaigns WHERE campaign_id LIKE 'profile-%'")
                conn.execute("""
                    INSERT INTO ad_campaigns (
                        campaign_id, creative_id, video_id, product_name, creative_text, product_aliases,
                        keywords, landing_url, price_cents, price_source, scenes, bid_cents, budget_cents,
                        frequency_cap, frequency_window_seconds, product_id, advertiser_id
                    )
                    SELECT 'profile-' || i, 'profile-creative-' || i, c.video_id, c.product_name,
                           c.creative_text, c.product_aliases, c.keywords, c.landing_url, c.price_cents,
                           c.price_source, c.scenes, c.bid_cents, c.budget_cents,
                           c.frequency_cap, c.frequency_window_seconds, c.product_id, c.advertiser_id
                    FROM ad_campaigns c CROSS JOIN generate_series(1, %s) i
                    WHERE c.campaign_id = 'camp-kit-cpc'
                    """, (campaigns - 1,))
            with connect() as conn:
                probe = CountQueries(conn)
                for _ in range(3):
                    recall_campaigns(probe, "profile", "search", None, plan, None)
                latencies = []
                counts = []
                for _ in range(repeats):
                    probe.statements = 0
                    started = perf_counter()
                    _, paid, snapshot = recall_campaigns(probe, "profile", "search", None, plan, None)
                    latencies.append((perf_counter() - started) * 1000)
                    counts.append(probe.statements)
                    assert len(snapshot["candidates"]) == len(paid) == campaigns
            assert set(counts) == {6}
            results.append({
                "campaigns": campaigns, "samples": repeats, "sql_execute_calls": sorted(set(counts)),
                "p50_ms": round(median(latencies), 2),
                "p95_ms": round(sorted(latencies)[ceil(.95 * repeats) - 1], 2),
            })
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM ad_campaigns WHERE campaign_id LIKE 'profile-%'")
    print("AD_RECALL_PROFILE " + json.dumps(results))
