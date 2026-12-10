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
        mask = query("调整潜水面罩", latest["generation"])
        assert mask[0]["video_id"] == "index-test"
        again = query("调整潜水面罩", latest["generation"])
        # BM25 corpus statistics are shared by namespaces and can change while a
        # previous generation is being removed. Check the ordered document IDs.
        assert [hit["search_id"] for hit in mask] == [hit["search_id"] for hit in again]


def test_vector_search_applies_duration_before_budget_and_falls_back_on_timeout(
    isolated_index_database, index_namespace, monkeypatch
):
    from short_video_platform.search.models import ModelUnavailable
    from short_video_platform.search.query import prepare
    from short_video_platform.search.recall import retrieve

    schema_file = Path(__file__).resolve().parents[1] / "short_video_platform" / "schema.sql"
    vector = [1.0] + [0.0] * 511
    monkeypatch.setattr("short_video_platform.search.index.embeddings",
                        lambda texts, **kwargs: [vector] * len(texts))
    monkeypatch.setattr("short_video_platform.search.recall.embeddings",
                        lambda texts, **kwargs: [vector] * len(texts))
    with connect() as conn:
        conn.execute(schema_file.read_text())
        seed(conn)
        conn.commit()
        index_catalog(conn, with_embeddings=True)
        plan = prepare("装备包，二十秒以内")
        recalled = retrieve(conn, plan, mode="vector", limit=1)
        assert recalled.actual == "vector"
        assert len(recalled.hits) == 1
        assert recalled.hits[0]["duration_ms"] <= 20_000
        assert recalled.hits[0]["channels"]["vector"]["score"] == pytest.approx(1)

        def timeout(*args, **kwargs):
            raise ModelUnavailable("model_timeout")

        monkeypatch.setattr("short_video_platform.search.recall.embeddings", timeout)
        degraded = retrieve(conn, plan, mode="hybrid", limit=1)
        assert degraded.actual == "lexical"
        assert degraded.degradations == {"vector": "model_timeout"}
        assert degraded.hits[0]["video_id"] == "B"
