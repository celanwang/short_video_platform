import pytest

from short_video_platform.search.price import (
    is_price_reference,
    match_price,
    price_subject_from_evidence,
    price_subject_from_query,
)


@pytest.mark.parametrize(("subject", "source", "amount_cents"), [
    ("蓝色水壶", "这款蓝色水壶售价49元。", 4900),
    ("蓝色水壶", "蓝色水壶售价49元，旁边的帐篷售价199元。", 4900),
    ("帐篷", "蓝色水壶尚未标价，旁边的帐篷售价199元", 19900),
    ("红色水壶", "蓝色水壶49元、红色水壶59元", 5900),
    ("蓝色水壶", "蓝色水壶，它到手价49.90元", 4990),
    ("蓝色水壶", "蓝色水壶，目前标价49元", 4900),
    ("帐篷", "帐篷价格为￥１，２９９．０５", 129905),
    ("帐篷", "帐篷售价一百九十九点五元", 19950),
    ("帐篷", "帐篷标价人民币199.05", 19905),
    ("帐篷", "帐篷售价0元", 0),
])
def test_exact_quote_carries_amount_and_original_evidence(subject, source, amount_cents):
    quote = match_price(subject, source)
    assert quote["amount_cents"] == amount_cents
    assert isinstance(quote["amount_cents"], int)
    assert quote["subject"] == subject
    assert quote["text"] in source


@pytest.mark.parametrize("source", [
    "蓝色水壶尚未标价，旁边的帐篷售价199元",
    "蓝色水壶旁的帐篷售价199元",
    "蓝色水壶，帐篷售价199元",
    "蓝色水壶和帐篷售价199元",
    "红色水壶售价59元",
    "深蓝色水壶售价59元",
    "蓝色水壶加大款售价59元",
    "蓝色水壶价格未公布",
    "蓝色水壶没有标价59元",
    "蓝色水壶售价59元吗？",
    "蓝色水壶不卖59元",
    "蓝色水壶售价59元起",
    "蓝色水壶售价约59元",
    "蓝色水壶原价59元",
    "蓝色水壶售价59元，蓝色水壶售价69元",
    "蓝色水壶售价59元，蓝色水壶尚未标价",
    "蓝色水壶售价59元，暂未标价",
    "蓝色水壶售价59元，蓝色水壶目前未标价",
    "蓝色水壶售价一百二元",
    "蓝色水壶\n标价59元",
    "售价59元",
])
def test_unbound_ambiguous_or_unasserted_amounts_are_not_prices(source):
    assert match_price("蓝色水壶", source) is None


def test_alias_is_caller_supplied_and_matches_a_complete_subject():
    assert match_price("青溪蓝色水壶", "蓝色水壶售价59元") is None
    quote = match_price("青溪蓝色水壶", "蓝色水壶售价59元", aliases=("蓝色水壶",))
    assert quote["matched_subject"] == "蓝色水壶" and quote["amount_cents"] == 5900
    assert match_price("青溪蓝色水壶", "蓝色水壶大号售价59元", aliases=("蓝色水壶",)) is None


@pytest.mark.parametrize(("query", "subject"), [
    ("蓝色水壶多少钱", "蓝色水壶"),
    ("请问这款蓝色水壶的售价是多少", "蓝色水壶"),
    ("刚才那段看完了，这个装备包多少钱，三分钟以内", "装备包"),
    ("多少钱", None),
    ("刚才那款多少钱", None),
    ("这款的价格是多少", None),
    ("蓝色和红色水壶分别多少钱", None),
    ("价格是49元吗", None),
])
def test_explicit_price_query_subject_is_separate_from_reference(query, subject):
    assert price_subject_from_query(query) == subject


def test_reference_is_resolved_only_from_unambiguous_subject_evidence():
    assert is_price_reference("刚才那款多少钱")
    assert is_price_reference("这款的价格是多少")
    assert not is_price_reference("蓝色和红色水壶分别多少钱")
    assert not is_price_reference("蓝色水壶多少钱")
    assert price_subject_from_evidence("这是蓝色水壶") == "蓝色水壶"
    assert price_subject_from_evidence("蓝色水壶售价49元", "蓝色水壶尚未标价") == "蓝色水壶"
    assert price_subject_from_evidence("蓝色水壶尚未标价，旁边帐篷售价199元") is None
    assert price_subject_from_evidence("蓝色水壶售价49元，镜头还有红色水壶") is None
    assert price_subject_from_evidence("售价49元") is None
