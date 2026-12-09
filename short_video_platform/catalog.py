from psycopg.types.json import Jsonb

from .settings import data_dir


VIDEOS = (
    ("A", "雨天先搭外帐", "A.mp4", 60_000, [
        {"id": "outer-first", "start_ms": 35_000, "end_ms": 48_000,
         "text": "雨天怎么搭外帐：先撑外帐",
         "action": "先撑起外帐，再挂内帐，遮住搭建区以免内帐被雨淋湿"},
    ]),
    ("B", "山径营地装备包", "B.mp4", 15_000, [
        {"id": "pack", "start_ms": 0, "end_ms": 15_000,
         "text": "山径营地装备包收纳演示", "action": "把外帐、地钉和营绳装进装备包"},
    ]),
    ("C", "外帐搭法对比", "C.mp4", 22_000, []),
    ("D", "地钉操作特写", "D.mp4", 18_000, [
        {"id": "drive-stake", "start_ms": 4_000, "end_ms": 14_000,
         "text": "敲入地钉，固定帐篷的拉绳",
         "action": "将营钉敲入地面，把拉绳挂上地钉并拉紧"},
    ]),
)


DESCRIPTIONS = {
    "A": "完整雨天搭帐篷教程，从选址和布置营绳到搭好外帐、拉紧四角",
    "B": "营地装备包及其收纳方式",
    "C": "对比高脊和低脊两种外帐搭法，观察空间和排水的区别",
    "D": "用营钉和拉绳固定帐篷",
}


def media_dir():
    return data_dir() / "media-v1"


def seed(conn):
    with conn.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO videos (id, title, media_key, duration_ms, segments, description)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO NOTHING
            """,
            [(vid, title, media, duration, Jsonb(segments), DESCRIPTIONS[vid])
             for vid, title, media, duration, segments in VIDEOS],
        )
