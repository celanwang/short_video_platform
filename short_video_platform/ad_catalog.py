"""Product data and price evidence maintained separately from advertising campaigns."""

from collections import defaultdict
import unicodedata

from .search.content import Segment


DEFAULT_PRODUCT_ID = "camp-kit"
DEFAULT_PRODUCT_NAME = "山径营地装备包"
LANDING_PRICE_FRAGMENT = "#sample-price"


def landing_path(product_id):
    if product_id == DEFAULT_PRODUCT_ID:
        return "/sponsor"
    return f"/sponsor/{product_id}"


def seed_catalog(conn):
    inserted = conn.execute("""
        INSERT INTO ad_products (product_id, name, aliases, landing_copy, landing_quote)
        VALUES (%s, %s, ARRAY['营地装备包', '装备包'], '外帐、地钉与风绳的组合收纳包。',
                '山径营地装备包售价 199.00 元')
        ON CONFLICT (product_id) DO NOTHING
        RETURNING product_id
        """, (DEFAULT_PRODUCT_ID, DEFAULT_PRODUCT_NAME)).fetchone()
    if inserted:
        conn.execute("INSERT INTO ad_product_media VALUES (%s, 'B')", (DEFAULT_PRODUCT_ID,))


def product_name_key(name):
    return "".join(unicodedata.normalize("NFKC", name).casefold().split())


def names_by_product(products):
    owners = defaultdict(set)
    for product_id, product in products.items():
        for name in (product["name"], *product["aliases"]):
            if key := product_name_key(name):
                owners[key].add(product_id)
    unique_names = defaultdict(set)
    for name, product_ids in owners.items():
        if len(product_ids) == 1:
            unique_names[next(iter(product_ids))].add(name)
    return unique_names


def quote_source(product, video, source):
    if source == landing_path(product["product_id"]) + LANDING_PRICE_FRAGMENT:
        return {"source_kind": "landing", "text": product["landing_quote"], "start_ms": 0}
    if source == f"video:{video['id']}#description":
        return {"source_kind": "video_description", "text": video["description"], "start_ms": 0}
    for segment in map(Segment.from_record, video["segments"]):
        if source == f"video:{video['id']}#segment:{segment.id}":
            text = "\n".join(filter(None, (segment.transcript, segment.action)))
            return {"source_kind": "video_segment", "text": text,
                    "segment_id": segment.id, "start_ms": segment.start_ms, "end_ms": segment.end_ms}
    return None
