"""Reproduce both versions of the search decision against a fresh isolated demo."""

import argparse
import json
import os
import subprocess
import sys

from playwright.sync_api import expect, sync_playwright

from short_video_platform.catalog import DESCRIPTIONS
from short_video_platform.db import connect
from short_video_platform.fixtures import generate_video
from short_video_platform.replay import replay
from short_video_platform.search.index import active_generation
from short_video_platform.search.vespa_client import namespace


ACTION = "雨天怎么先搭外帐"
REVISED_MEDIA = "A-revised-42.mp4"


def search(page, query):
    page.get_by_role("searchbox", name="搜索片段").fill(query)
    with page.expect_response(lambda response: response.url.endswith("/search")) as hit:
        page.get_by_role("button", name="搜索", exact=True).click()
    response = hit.value
    if not response.ok:
        raise RuntimeError(f"search failed: {response.status} {response.text()}")
    return response.json(), response.request


def play(page, timestamp, seconds, media):
    page.get_by_role("button", name=f"雨天先搭外帐 {timestamp}").click()
    page.wait_for_function(
        """([seconds, media]) => {
            const video = document.querySelector("video");
            return video && !video.seeking && video.readyState >= 2 && video.currentSrc.endsWith(media)
                && video.currentTime >= seconds && video.currentTime < seconds + 1.5;
        }""",
        arg=[seconds, media],
    )


def revise(before):
    saved = replay(before["request_id"])
    with connect() as conn:
        index = active_generation(conn, namespace())
        fixture = conn.execute("SELECT * FROM videos WHERE id = 'A'").fetchone()
        if not fixture or fixture["media_key"] != "A.mp4" or (
            fixture["description"] != DESCRIPTIONS["A"]
            or not fixture["segments"] or fixture["segments"][0]["start_ms"] != 35_000
            or saved["decision"]["index"]["generation"] != index["generation"]
        ):
            raise RuntimeError("expected the original fixture and its active index in the isolated demo")
        generate_video("A", REVISED_MEDIA, fixture["duration_ms"], action_start_ms=42_000)
        changed = conn.execute("""
            UPDATE videos
            SET segments = jsonb_set(segments, '{0,start_ms}', '42000'), media_key = %s
            WHERE id = 'A' AND content_version = %s
            """, (REVISED_MEDIA, fixture["content_version"]))
        if changed.rowcount != 1:
            raise RuntimeError("fixture changed during revision")
    return saved


def reproduce(base_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ.get("PLAYWRIGHT_CHANNEL"))
        page = browser.new_page()
        with page.expect_response(lambda response: response.url.endswith("/feed") and response.ok):
            page.goto(base_url)
        original, request = search(page, ACTION)
        assert original["items"][0]["start_ms"] == 35_000
        play(page, "0:35", 35, "A.mp4")

        whole, _ = search(page, "完整的雨天搭帐教程")
        assert (whole["items"][0]["video_id"], whole["items"][0]["start_ms"]) == ("A", 0)
        play(page, "0:00", 0, "A.mp4")
        missing, _ = search(page, "这款帐篷能扛几级风")
        assert missing["items"] == []
        expect(page.locator("#status")).to_have_text("没有找到相关片段。")

        old = revise(original)
        # PostgreSQL rejects the stale Vespa candidate even before a rebuild.
        stale, _ = search(page, ACTION)
        assert stale["items"] == []
        subprocess.run([sys.executable, "-m", "short_video_platform", "search-index"],
                       check=True, stdout=subprocess.DEVNULL)
        updated, _ = search(page, ACTION)
        assert updated["items"][0]["start_ms"] == 42_000
        play(page, "0:42", 42, REVISED_MEDIA)
        replayed = page.request.post(request.url, data=request.post_data_json, headers={
            "Idempotency-Key": request.headers["idempotency-key"],
        })
        assert replayed.ok and replayed.json() == original
        assert replay(original["request_id"]) == old
        new = replay(updated["request_id"])
        assert new["items"][0]["content_version"] > old["items"][0]["content_version"]
        assert new["items"][0]["evidence"]["end_ms"] == old["items"][0]["evidence"]["end_ms"] == 48_000
        assert old["items"][0]["evidence"]["start_ms"] == 35_000
        assert new["items"][0]["evidence"]["start_ms"] == 42_000
        assert new["decision"]["index"]["generation"] != old["decision"]["index"]["generation"]
        with connect() as conn:
            assert conn.execute("""
                SELECT count(*) AS count FROM player_events
                WHERE request_id = ANY(%s::text[]) AND type = 'seek'
                """, ([original["request_id"], updated["request_id"]],)).fetchone()["count"] == 0
        browser.close()

    return {
        "query": ACTION, "old_request_id": original["request_id"], "new_request_id": updated["request_id"],
        "whole_request_id": whole["request_id"], "no_answer_request_id": missing["request_id"],
        "stale_index_request_id": stale["request_id"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    args = parser.parse_args()
    if namespace() == "platform" or any(
        not os.environ.get(key) for key in ("DATABASE_URL", "PLAYER_DATA_DIR", "VESPA_URL")
    ):
        parser.error("set the isolated demo connection, media directory, and search namespace")
    print(json.dumps(reproduce(args.base_url), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
