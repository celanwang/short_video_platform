import argparse
import json
from pathlib import Path

from .catalog import media_dir, seed
from .db import connect
from .replay import replay


def initialize():
    from .fixtures import generate_media

    generate_media()
    with connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(709835201)")
        conn.execute(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
        seed(conn)


def main():
    parser = argparse.ArgumentParser(prog="python -m short_video_platform")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="generate local media and initialize PostgreSQL")
    replay_command = commands.add_parser("replay", help="inspect a saved list decision")
    replay_command.add_argument("request_id")
    args = parser.parse_args()

    if args.command == "init":
        initialize()
        print(f"Initialized PostgreSQL and {media_dir()}")
    else:
        try:
            decision = replay(args.request_id)
        except LookupError as error:
            parser.exit(1, f"{error}\n")
        print(json.dumps(decision, ensure_ascii=False, indent=2,
                         default=lambda time: time.isoformat()))


if __name__ == "__main__":
    main()
