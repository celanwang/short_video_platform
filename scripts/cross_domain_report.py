"""Score frozen search, recommendation and advertising observations, without reranking the service."""
import argparse
import json
from collections import defaultdict
from pathlib import Path

from short_video_platform.search.evaluation import Answer


MODES = ("original", "watch", "combined")
LABELS = {
    "search_recall": "召回到有答案的视频",
    "segment_recall": "有答案片段进入候选",
    "segment_retained": "有答案片段保留在可播自然结果",
    "search_first_video": "自然首条视频正确",
    "search_first_playable": "自然首条起播正确",
    "search_first_segment": "自然首条证据区间 IoU ≥ 0.5",
    "search_grounded_start": "自然首条起播与证据均命中同一标注片段",
    "search_false_return": "标注无答案却返回自然结果",
    **{f"{mode}_hit_{k}": f"{label} Hit@{k}"
       for mode, label in zip(MODES, ("原词", "观看", "联合")) for k in (1, 3)},
    "online_hit_1": "实际自然队列 Hit@1",
    "online_hit_3": "实际自然队列 Hit@3",
    "ads_recalled": "至少召回一个广告的页",
    "ads_eligible": "至少一个广告有投放资格的页",
    "ads_absent": "全自然页",
    "ads_first": "广告在首位的页",
    "organic_first_preserved": "自然首条以自然身份留在首位",
    "ads_wrong_display": "展示未获样本标签允许的广告页",
    "ads_expected_eligible": "正例页合格广告命中",
    "ads_wrong_hold_page": "发生错误预占的有标注页",
    "ads_wrong_hold": "与样本标签冲突的预占笔数",
}


def overlaps_answer(video_id, interval, answers):
    left, right = interval
    if left < 0 or left >= right:
        raise ValueError("invalid observed evidence interval")
    for answer in answers:
        if video_id != answer.video_id:
            continue
        a, b = answer.answer_ms
        intersection = max(0, min(right, b) - max(left, a))
        if 2 * intersection >= max(right, b) - min(left, a):
            return True
    return False


def search_result(search, add):
    raw_answers = search.get("answers")
    if raw_answers is None:
        return None
    answers = [Answer.model_validate(item) for item in raw_answers]
    first = next(iter(search["items"]), None)
    if not answers:
        add("search_false_return", bool(first))
        return "unanswerable_returned" if first else None

    target_ids = {a.video_id for a in answers}
    candidates = search.get("candidate_video_ids")
    if candidates is not None:
        add("search_recall", bool(target_ids.intersection(candidates)))
    stage_hits = {}
    retained = search.get("retained_segments", search.get("verified_segments"))
    for rows, metric in ((search.get("candidate_segments"), "segment_recall"), (retained, "segment_retained")):
        if rows is not None:
            stage_hits[metric] = any(overlaps_answer(item["video_id"], item["segment_ms"], answers) for item in rows)
            add(metric, stage_hits[metric])
    matched = [a for a in answers if first and first["video_id"] == a.video_id]
    start_matches = [a for a in matched if a.start_ms[0] <= first["start_ms"] <= a.start_ms[1]]
    playable = bool(start_matches)
    add("search_first_video", bool(matched))
    add("search_first_playable", playable)
    # Unknown evidence range remains unscored; a wrong or empty top result is a miss.
    interval = first.get("segment_ms") if first else None
    grounded = None
    if not matched or interval is not None:
        segment_match = bool(matched) and overlaps_answer(first["video_id"], interval, answers)
        add("search_first_segment", segment_match)
        grounded = playable and overlaps_answer(first["video_id"], interval, start_matches)
        add("search_grounded_start", grounded)
    if matched:
        if not playable:
            return "wrong_start"
        if grounded is False:
            return "wrong_evidence_for_playback_start"
        return None
    if stage_hits.get("segment_recall") is False:
        return "answer_segment_not_recalled"
    if stage_hits.get("segment_retained") is False:
        return "answer_segment_not_retained"
    if candidates is not None and not target_ids.intersection(candidates):
        return "not_recalled"
    admitted = search.get("retained_video_ids", search.get("verified_video_ids"))
    if admitted is None:
        return "missing_or_displaced_answer"
    return "not_retained_after_recall" if not target_ids.intersection(admitted) else "not_ranked_first"


def recommendation_result(rec, add):
    orders = rec["orders"]
    pool = set(orders["combined"])
    for mode in MODES:
        order = orders[mode]
        if set(order) != pool or len(order) != len(pool):
            raise ValueError("all ablations in an arm must rank the same distinct candidates")
    acceptable = rec.get("acceptable_video_ids")
    if not acceptable:
        return None
    targets = set(acceptable)
    for mode in MODES:
        for k in (1, 3):
            add(f"{mode}_hit_{k}", bool(targets.intersection(orders[mode][:k])))
    if rec.get("natural_order") is not None:
        for k in (1, 3):
            add(f"online_hit_{k}", bool(targets.intersection(rec["natural_order"][:k])))
    if not targets.intersection(pool):
        return "no_acceptable_candidate_in_fixed_pool"
    if not targets.intersection(orders["combined"][:1]):
        return "combined_top_miss"
    return None


def advertising_result(ads, add):
    items = ads["items"]
    ranked = [(i, item["campaign_id"]) for i, item in enumerate(items, 1) if item.get("campaign_id")]
    for field, metric in (("recalled_campaign_ids", "ads_recalled"), ("eligible_campaign_ids", "ads_eligible")):
        if ads.get(field) is not None:
            add(metric, bool(ads[field]))
    add("ads_absent", not ranked)
    add("ads_first", bool(ranked and ranked[0][0] == 1))
    natural = ads.get("natural_first")
    if natural:
        add("organic_first_preserved", bool(items and not items[0].get("campaign_id")
            and (items[0]["video_id"], items[0]["start_ms"]) == (natural["video_id"], natural["start_ms"])))
    allowed = ads.get("allowed_campaign_ids")
    failures = []
    expected = ads.get("expected_eligible_campaign_ids")
    if expected and ads.get("eligible_campaign_ids") is not None:
        qualified = bool(set(expected).intersection(ads["eligible_campaign_ids"]))
        add("ads_expected_eligible", qualified)
        if not qualified:
            failures.append("expected_ad_ineligible")
    if allowed is not None:
        invalid = any(campaign not in allowed for _, campaign in ranked)
        add("ads_wrong_display", invalid)
        if invalid:
            failures.append("unapproved_ad")
        add("ads_wrong_hold_page", any(campaign not in allowed for campaign in ads["reserved_campaign_ids"]))
        for campaign in ads["reserved_campaign_ids"]:
            add("ads_wrong_hold", campaign not in allowed)
            if campaign not in allowed and "unapproved_reservation" not in failures:
                failures.append("unapproved_reservation")
    return [rank for rank, _ in ranked], failures


def assess(group):
    counts = {metric: [0, 0] for metric in LABELS}
    failures, arms = [], defaultdict(dict)

    def add(metric, hit):
        counts[metric][0] += int(hit)
        counts[metric][1] += 1

    for row in group:
        search, rec, ads = row["search"], row.get("recommendation"), row.get("ads")
        search_failure = search_result(search, add)
        rec_failure = recommendation_result(rec, add) if rec is not None else None
        positions, ad_failures = advertising_result(ads, add) if ads is not None else (None, [])
        issues = [issue for issue in [search_failure, rec_failure, *ad_failures] if issue]
        if issues:
            failures.append({"id": row["id"], "issues": issues, "query": search["query"],
                             "search_request": search.get("request_id"), "feed_request": (rec or {}).get("request_id")})
        if rec is None or "pair_id" not in row:
            continue
        branches = arms[row["pair_id"]]
        branch = row["branch"]
        if branch in branches:
            raise ValueError(f"duplicate arm in pair {row['pair_id']}: {branch}")
        scored_ids = {item["video_id"] for item in rec["candidates"]} if "candidates" in rec else None
        if scored_ids is not None and not set(rec["orders"]["combined"]) <= scored_ids:
            raise ValueError("fixed candidates must belong to the actual scored pool")
        branches[branch] = {"id": row["id"], "pool": sorted(rec["orders"]["combined"]),
                            "actual_pool_size": len(scored_ids) if scored_ids is not None else None,
                            "online_natural_first": next(iter(rec.get("natural_order") or []), None),
                            "top": {mode: next(iter(rec["orders"][mode]), None) for mode in MODES},
                            "ad_positions": positions}
    pairs = []
    for pair_id, branches in arms.items():
        pools = [arm["pool"] for arm in branches.values()]
        comparable = len(branches) == 2 and bool(pools[0]) and pools[0] == pools[1]
        pairs.append({"pair_id": pair_id, "same_candidate_pool": comparable, "arms": branches})
    return {"cases": len(group), "distinct_queries": len({row["search"]["query"] for row in group}), "metrics": {
        key: {"numerator": hits, "denominator": n, "rate": hits / n if n else None}
        for key, (hits, n) in counts.items()
    }, "pairs": pairs, "failures": failures}


def build_report(raw):
    if raw["schema_version"] != 1:
        raise ValueError("unsupported replay schema")
    groups = defaultdict(list)
    seen, pair_splits = set(), {}
    for row in raw["cases"]:
        key = row["domain"], row["source_kind"], row["split"]
        if row["id"] in seen:
            raise ValueError(f"duplicate case id: {row['id']}")
        seen.add(row["id"])
        if "pair_id" in row and pair_splits.setdefault((*key[:2], row["pair_id"]), key[2]) != key[2]:
            raise ValueError(f"pair crosses splits: {row['pair_id']}")
        groups[key].append(row)
    return {"schema_version": 1, "baseline": raw["baseline"], "groups": [
        {"domain": domain, "source_kind": kind, "split": split, **assess(rows)}
        for (domain, kind, split), rows in sorted(groups.items())
    ]}


def markdown(report):
    lines = ["# 跨题材会话评测", "", f"策略基线 `{report['baseline']}`。每个分组分别统计，N/A 表示无可评分样本。"]
    for group in report["groups"]:
        lines += ["", f"## {group['domain']} · {group['source_kind']} · {group['split']}", "",
                  f"共 {group['cases']} 条观测，原始问法去重后为 {group['distinct_queries']} 种。"
                  "相同问法在不同会话分支按请求分别计分。", "", "| 指标 | 命中数 / 样本数 |",
                  "|---|---:|"]
        for key, metric in group["metrics"].items():
            value = (f"{metric['numerator']}/{metric['denominator']}"
                     if metric["denominator"] else "N/A (0/0)")
            lines.append(f"| {LABELS[key]} | {value} |")
        if group["pairs"]:
            lines += ["", "| 会话对 | 分支 | 两臂固定池一致 | 固定池 / 原池数量 | 固定池联合首条 | 实际自然首条 | 广告位 |",
                      "|---|---|---|---|---:|---|---|"]
        for pair in group["pairs"]:
            for branch, arm in pair["arms"].items():
                ranks = ("N/A" if arm["ad_positions"] is None else
                         ", ".join(map(str, arm["ad_positions"])) or "无")
                original_size = arm["actual_pool_size"] if arm["actual_pool_size"] is not None else "N/A"
                lines.append(f"| {pair['pair_id']} | {branch} | {'是' if pair['same_candidate_pool'] else '否'}"
                             f" | {len(arm['pool'])}/{original_size} | {arm['top']['combined'] or '空'}"
                             f" | {arm['online_natural_first'] or '—'} | {ranks} |")
        if group["failures"]:
            lines += ["", "失败样本", ""]
            lines += [f"- {item['id']} · {', '.join(item['issues'])}" for item in group["failures"]]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("replay", type=Path)
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args()
    try:
        report = build_report(json.loads(args.replay.read_text(encoding="utf-8")))
    except (KeyError, ValueError, TypeError) as exc:
        parser.error(f"invalid replay: {exc}")
    if args.format == "markdown":
        print(markdown(report), end="")
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
