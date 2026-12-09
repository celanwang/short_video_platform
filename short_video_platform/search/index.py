from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from .content import Segment
from .lexical import indexed_text
from .vespa_client import IndexUnavailable, Vespa, namespace

INDEX_FORMAT = "camp-search-v1"
EVIDENCE_LEVELS = ("title", "transcript", "action")


def documents(videos, evidence_level):
    for video in videos:
        base = {key: video[key] for key in (
            "duration_ms", "title", "description", "content_version",
        )}
        video_id = video["id"]
        base["video_id"] = video_id
        base["title_terms"] = indexed_text(base["title"])
        description = base["description"] if evidence_level != "title" else ""
        yield "video", {
            **base, "search_id": f"v:{video_id}", "description": description,
            "evidence_terms": indexed_text(description),
        }
        if evidence_level == "title":
            continue
        for segment in map(Segment.from_record, video["segments"]):
            action = segment.action if evidence_level == "action" else ""
            if not segment.transcript and not action:
                continue
            yield "segment", {
                **base, "search_id": f"s:{video_id}:{segment.id}", "segment_id": segment.id,
                "description": "", "start_ms": segment.start_ms, "end_ms": segment.end_ms,
                "transcript": segment.transcript, "action": action,
                "evidence_terms": indexed_text(f"{segment.transcript} {action}"),
            }


def active_generation(conn, name):
    # Held to transaction end so a request can finish before its generation is retired.
    row = conn.execute("""
        SELECT generation, fingerprint FROM search_indexes WHERE namespace = %s FOR SHARE
        """, (name,)).fetchone()
    if row is None:
        raise IndexUnavailable("Vespa index is not built")
    return row


def index_catalog(conn, *, rebuild=False, evidence_level="action", evaluation=False):
    name = namespace()
    if evaluation and name == "platform":
        raise ValueError("evaluation needs a separate SEARCH_NAMESPACE")
    with Vespa(timeout=30) as vespa:
        # Serialize writers across staging, publication and cleanup. All processes
        # using a namespace must share its PostgreSQL database.
        conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (f"index:{name}",))
        try:
            return publish(conn, vespa, name, rebuild, evidence_level, evaluation)
        finally:
            conn.rollback()
            conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (f"index:{name}",))


def publish(conn, vespa, name, rebuild, evidence_level, evaluation):
    state = conn.execute("SELECT * FROM search_indexes WHERE namespace = %s", (name,)).fetchone()
    videos = conn.execute("SELECT * FROM videos WHERE is_visible ORDER BY id").fetchall()
    if evaluation:
        fixture = Path(__file__).with_name("evaluation") / "catalog.json"
        videos += [
            {**row, "content_version": 1} for row in json.loads(fixture.read_text(encoding="utf-8"))
        ]
    docs = list(documents(videos, evidence_level))
    payload = json.dumps([INDEX_FORMAT, evidence_level, docs], sort_keys=True, ensure_ascii=False)
    fingerprint = sha256(payload.encode()).hexdigest()
    generation = state["generation"] if state else None

    # Remove staging data left by interrupted writers. Active data is still queryable.
    vespa.remove_inactive(name, generation)
    if state and state["fingerprint"] == fingerprint and not rebuild:
        try:
            vespa.check_generation(name, generation)
        except IndexUnavailable:
            pass  # A clean Vespa volume can be rebuilt from PostgreSQL.
        else:
            return {"generation": generation, "documents": len(docs), "changed": False}

    generation = uuid4().hex
    for kind, fields in docs:
        key = sha256(fields["search_id"].encode()).hexdigest()
        vespa.put(name, kind, f"{generation}-{key}", {**fields, "generation": generation})
    vespa.put(name, "video", generation + "-manifest", {
        "generation": generation, "search_id": "__manifest__",
    })
    conn.execute("""
        INSERT INTO search_indexes (namespace, generation, fingerprint) VALUES (%s, %s, %s)
        ON CONFLICT (namespace) DO UPDATE SET generation = EXCLUDED.generation,
            fingerprint = EXCLUDED.fingerprint
        """, (name, generation, fingerprint))
    conn.commit()
    vespa.remove_inactive(name, generation)
    return {"generation": generation, "documents": len(docs), "changed": True}
