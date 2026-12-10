from random import Random
from uuid import uuid4

from psycopg.types.json import Jsonb

from short_video_platform.db import connect
from short_video_platform.recommendation import recommend
from short_video_platform.replay import replay
from test_recommendation_replay import submit


def test_cold_page_covers_topics_after_id_and_ingest_order_change(client):
    suffix = uuid4().hex[:8]
    clones = [(
        f"器材整理实测第 {i} 集", "器材整理的完整步骤，讲解收纳结构、工具用途和安全检查",
        "清点工具，再装入分隔袋，检查侧袋并扣好搭扣", "gear",
    ) for i in range(8)]
    diverse = [
        ("野外观星望远镜调焦", "分辨星体亮度和方位，比较焦距和不同倍率，逐步调清远处星像",
         "转动旋钮让光点收束，切换目镜并对准北极星", "astronomy"),
        ("溪边水样酸碱度检测", "介绍采集水样、对照显色试纸以及避免交叉污染的步骤",
         "依次加试剂观察颜色，和参考色卡核对", "water"),
        ("家用咖啡器具清洁指南", "演示咖啡壶与滤网的日常保养，说明除垢顺序和温水用量",
         "拆下滤纸支架，浸洗滤筒并冲彻壶身", "coffee"),
    ]
    records = clones + diverse
    rng = Random(3881)
    first_ids = [f"0cold-{suffix}-{i:02}" for i in range(len(records))]
    ids = first_ids[:]
    rankings = []
    for phase in range(2):
        if phase:
            rng.shuffle(ids)
        order = list(range(len(records)))
        rng.shuffle(order)
        with connect() as conn, conn.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO videos (id, title, description, media_key, duration_ms, segments)
                VALUES (%s, %s, %s, 'A.mp4', 60000, %s)
                """, [(ids[i], records[i][0], records[i][1],
                        Jsonb([{"id": "guide", "start_ms": 0, "end_ms": 55000,
                                "text": records[i][1], "action": records[i][2]}]))
                       for i in order])
        try:
            with connect() as conn:
                videos = {row["id"]: row for row in conn.execute("SELECT * FROM videos ORDER BY id")}
                choices, decision = recommend(conn, f"cold-{suffix}-{phase}", None, None, videos)
            natural = decision["natural_order"]
            assert [item.video_id for item in choices] == natural
            topics = {ids[i]: record[3] for i, record in enumerate(records)}
            assert len(natural) == 4
            assert not set(natural) - topics.keys()
            assert {topics[vid] for vid in natural} == {"gear", "astronomy", "water", "coffee"}
            evidence = decision["cold_start"]
            assert [item["video_id"] for item in evidence["selected"][:4]] == natural
            assert all("metadata_score" in item and "novelty" in item for item in evidence["selected"])
            client.cookies.clear()
            result = submit(client, "feed", f"cold-{phase}")
            saved = replay(result["request_id"])["decision"]
            assert saved["natural_order"] == natural
            assert saved["cold_start"] == evidence
            rankings.append([records[ids.index(vid)][0] for vid in natural])
        finally:
            with connect() as conn:
                conn.execute("DELETE FROM videos WHERE id = ANY(%s::text[])", (ids,))
    assert rankings[0] == rankings[1]
