from pathlib import Path
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from short_video_platform.catalog import seed
from short_video_platform.db import connect
from short_video_platform.search.index import active_generation, index_catalog
from short_video_platform.search.lexical import terms
from short_video_platform.search.vespa_client import IndexUnavailable, Vespa


@pytest.fixture
def index_namespace(monkeypatch):
    name = "test-" + uuid4().hex
    monkeypatch.setenv("SEARCH_NAMESPACE", name)
    yield name
    with Vespa(timeout=30) as vespa:
        vespa.remove_inactive(name, None)


def query(text, generation, **kwargs):
    with Vespa() as vespa:
        return vespa.search(generation, tuple(terms(text)), **kwargs)


def test_vespa_generation_build_change_delete_unpublish_and_recover(
    isolated_index_database, index_namespace, monkeypatch
):
    schema_file = Path(__file__).resolve().parents[1] / "short_video_platform" / "schema.sql"
    with connect() as conn:
        conn.execute(schema_file.read_text())
        seed(conn)
        conn.commit()
        first = index_catalog(conn)
        assert index_catalog(conn) == {**first, "changed": False}
        hits = query("雨天怎么先搭外帐", first["generation"])
        assert any(hit.get("start_ms") == 35_000 for hit in hits)
        assert any(hit["video_id"] == "A" and "segment_id" not in hit for hit in hits)
        assert not any(hit["video_id"] == "A" for hit in
                       query("雨天怎么先搭外帐", first["generation"], max_duration_ms=59_999))

        conn.execute("""
            UPDATE videos SET segments = jsonb_set(segments, '{0,start_ms}', '42000') WHERE id = 'A'
            """)
        conn.execute("UPDATE videos SET segments = '[]' WHERE id = 'D'")
        conn.execute("UPDATE videos SET is_visible = false WHERE id = 'C'")
        conn.execute("""
            INSERT INTO videos (id, title, media_key, duration_ms, segments)
            VALUES ('index-test', '潜水设备', 'test.mp4', 7000, %s)
            """, (Jsonb([
                {"id": "prepare", "start_ms": 1000, "end_ms": 3000, "text": "调整潜水面罩"},
            ]),))
        conn.commit()

        put = Vespa.put

        def fail(vespa, *args):
            put(vespa, *args)
            raise IndexUnavailable("injected failure after a real document write")

        with monkeypatch.context() as patch:
            patch.setattr(Vespa, "put", fail)
            with pytest.raises(IndexUnavailable, match="injected failure"):
                index_catalog(conn, rebuild=True)
        assert active_generation(conn, index_namespace)["generation"] == first["generation"]
        assert any(hit.get("start_ms") == 35_000 for hit in
                   query("雨天怎么先搭外帐", first["generation"]))
        conn.rollback()

        latest = index_catalog(conn, rebuild=True)
        assert latest["generation"] != first["generation"]
        assert not query("雨天怎么先搭外帐", first["generation"])
        hits = query("雨天怎么先搭外帐", latest["generation"])
        assert any(hit.get("start_ms") == 42_000 for hit in hits)
        assert not any(hit["video_id"] == "C" for hit in hits)
        stake = query("地钉操作特写", latest["generation"])
        assert any(hit["video_id"] == "D" for hit in stake)
        assert not any(hit["video_id"] == "D" and hit.get("segment_id") for hit in stake)
        assert query("调整潜水面罩", latest["generation"])[0]["video_id"] == "index-test"
        assert query("调整潜水面罩", latest["generation"]) == query(
            "调整潜水面罩", latest["generation"]
        )
