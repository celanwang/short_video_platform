import argparse
from pathlib import Path

from .catalog import media_dir, seed
from .db import connect


def initialize():
    from .fixtures import generate_media

    generate_media()
    with connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(709835201)")
        conn.execute(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
        seed(conn)


def main():
    parser = argparse.ArgumentParser(prog="python -m video_player")
    parser.add_argument("command", choices=["init"])
    parser.parse_args()
    initialize()
    print(f"Initialized PostgreSQL and {media_dir()}")


if __name__ == "__main__":
    main()
