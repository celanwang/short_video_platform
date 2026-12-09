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
    commands.add_parser("search-deploy", help="deploy and wait for the single-node Vespa app")
    for command in ("search-index", "search-rebuild"):
        index_command = commands.add_parser(command, help="build the Vespa index from PostgreSQL")
        index_command.add_argument("--evidence", choices=("title", "transcript", "action"),
                                   default="action")
        index_command.add_argument("--evaluation", action="store_true")
    replay_command = commands.add_parser("replay", help="inspect a saved list decision")
    replay_command.add_argument("request_id")
    args = parser.parse_args()

    if args.command == "init":
        initialize()
        print(f"Initialized PostgreSQL and {media_dir()}")
    elif args.command == "search-deploy":
        from .search.vespa_client import deploy

        deploy()
        print("Vespa ready")
    elif args.command in {"search-index", "search-rebuild"}:
        from .search.index import index_catalog

        with connect() as conn:
            result = index_catalog(conn, rebuild=args.command == "search-rebuild",
                                   evidence_level=args.evidence, evaluation=args.evaluation)
        print(json.dumps(result))
    else:
        try:
            decision = replay(args.request_id)
        except LookupError as error:
            parser.exit(1, f"{error}\n")
        print(json.dumps(decision, ensure_ascii=False, indent=2,
                         default=lambda time: time.isoformat()))


if __name__ == "__main__":
    main()
