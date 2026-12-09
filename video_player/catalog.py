from pathlib import Path
import os

from psycopg.types.json import Jsonb


VIDEOS = (
    ("A", "雨天先搭外帐", "A.mp4", 60_000, [
        {"start_ms": 35_000, "end_ms": 48_000, "text": "雨天怎么搭外帐：先撑外帐"},
    ]),
    ("B", "山径营地装备包", "B.mp4", 15_000, []),
    ("C", "外帐搭法对比", "C.mp4", 22_000, []),
    ("D", "地钉操作特写", "D.mp4", 18_000, []),
)


def data_dir():
    return Path(os.environ.get("PLAYER_DATA_DIR", "var")).resolve()


def media_dir():
    return data_dir() / "media-v1"


def seed(conn):
    with conn.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO videos (id, title, media_key, duration_ms, segments)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title,
                media_key = EXCLUDED.media_key, duration_ms = EXCLUDED.duration_ms,
                segments = EXCLUDED.segments
            """,
            [(vid, title, media, duration, Jsonb(segments))
             for vid, title, media, duration, segments in VIDEOS],
        )
