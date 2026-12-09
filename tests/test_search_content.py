from pathlib import Path

from psycopg.errors import CheckViolation
from psycopg.types.json import Jsonb
import pytest

from short_video_platform.catalog import seed
from short_video_platform.db import connect
from short_video_platform.search.content import Segment
from short_video_platform.search.evaluation import load_examples


def test_upgrade_legacy_catalog_and_seed_without_overwriting(isolated_database):
    with connect() as conn:
        conn.execute("CREATE SCHEMA legacy_search")
        try:
            conn.execute("SET LOCAL search_path = legacy_search")
            conn.execute("""
                CREATE TABLE videos (id text PRIMARY KEY, title text NOT NULL, media_key text NOT NULL,
                    duration_ms integer NOT NULL, segments jsonb NOT NULL);
                INSERT INTO videos VALUES ('A', '用户修订', 'A.mp4', 60000,
                    '[{"start_ms":42000,"end_ms":48000,"text":"雨天怎么搭外帐"}]');
                """)
            schema = Path(__file__).resolve().parents[1] / "short_video_platform" / "schema.sql"
            conn.execute(schema.read_text())
            conn.execute(schema.read_text())
            seed(conn)
            original = conn.execute("SELECT * FROM videos WHERE id = 'A'").fetchone()
            assert original["title"] == "用户修订"
            assert original["content_version"] == 1
            assert original["is_visible"]
            assert Segment.from_record(original["segments"][0]).start_ms == 42_000
            updated = conn.execute("""
                UPDATE videos SET title = '再次修订' WHERE id = 'A' RETURNING *
                """).fetchone()
            assert updated["content_version"] > original["content_version"]
            seed(conn)
            assert conn.execute("SELECT * FROM videos WHERE id = 'A'").fetchone() == updated
        finally:
            conn.rollback()


@pytest.mark.parametrize("bad", [
    {"start_ms": -1, "end_ms": 1000, "text": "字幕"},
    {"start_ms": 10, "end_ms": 10, "text": "字幕"},
    {"start_ms": 0, "end_ms": 61_000, "text": "字幕"},
    {"start_ms": 0.5, "end_ms": 1000, "text": "字幕"},
    {"start_ms": 0, "end_ms": 1000},
])
def test_invalid_evidence_is_rejected(isolated_database, bad):
    # Run against the upgraded table without requiring media or the HTTP app.
    schema = Path(__file__).resolve().parents[1] / "short_video_platform" / "schema.sql"
    with pytest.raises(CheckViolation), connect() as conn:
        conn.execute(schema.read_text())
        conn.execute("""
            INSERT INTO videos (id, title, media_key, duration_ms, segments)
            VALUES ('bad', '错误区间', 'A.mp4', 60000, %s)
            """, (Jsonb([bad]),))


def test_evaluation_has_grouped_splits_and_explicit_no_answers():
    examples = load_examples()
    assert {row.split for row in examples} == {"development", "holdout"}
    assert any(not row.answers for row in examples)
    assert any(answer.answer_ms != answer.start_ms for row in examples for answer in row.answers)
