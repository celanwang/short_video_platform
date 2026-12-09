import subprocess

from imageio_ffmpeg import get_ffmpeg_exe

from short_video_platform.__main__ import initialize
from short_video_platform.catalog import media_dir
from short_video_platform.db import connect


def test_seed_can_be_repeated_and_media_supports_ranges(client):
    files = sorted(media_dir().glob("*.mp4"))
    times = [path.stat().st_mtime_ns for path in files]
    initialize()
    assert [path.name for path in files] == ["A.mp4", "B.mp4", "C.mp4", "D.mp4"]
    assert [path.stat().st_mtime_ns for path in files] == times
    with connect() as conn:
        rows = conn.execute("SELECT id, duration_ms, segments FROM videos ORDER BY id").fetchall()
    assert [(row["id"], row["duration_ms"]) for row in rows] == [
        ("A", 60_000), ("B", 15_000), ("C", 22_000), ("D", 18_000),
    ]
    assert rows[0]["segments"][0]["start_ms"] == 35_000
    for path in files:
        response = client.get("/media/" + path.name, headers={"Range": "bytes=0-1023"})
        assert response.status_code == 206
        assert response.headers["content-type"] == "video/mp4"
        assert response.headers["content-range"] == f"bytes 0-1023/{path.stat().st_size}"
        assert response.content[4:8] == b"ftyp"
    frame = subprocess.run(
        [get_ffmpeg_exe(), "-v", "error", "-ss", "48", "-i", str(files[0]),
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        check=True, stdout=subprocess.PIPE,
    ).stdout
    assert len(frame) == 360 * 640 * 3
