import argparse
import json
from pathlib import Path

from .advertising import seed_campaign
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
        seed_campaign(conn)


def main():
    parser = argparse.ArgumentParser(prog="python -m short_video_platform")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="generate local media and initialize PostgreSQL")
    commands.add_parser("search-deploy", help="deploy and wait for the single-node Vespa app")
    models = commands.add_parser("search-prepare-models", help="download the pinned optional weights")
    models.add_argument("--rewrite", action="store_true", help="also prepare the local Qwen model")
    for command in ("search-index", "search-rebuild"):
        index_command = commands.add_parser(command, help="build the Vespa index from PostgreSQL")
        index_command.add_argument("--evidence", choices=("title", "transcript", "action"),
                                   default="action")
        index_command.add_argument("--evaluation", action="store_true")
        index_command.add_argument("--embeddings", action="store_true")
    evaluate = commands.add_parser("search-eval", help="compare search strategies on JSONL examples")
    evaluate.add_argument("--recall", choices=("lexical", "vector", "hybrid"), nargs="+",
                          default=["lexical"])
    evaluate.add_argument("--budget", type=int, choices=range(1, 33), default=4, metavar="1..32")
    evaluate.add_argument("--repeats", type=int, choices=range(1, 21), default=3, metavar="1..20")
    evaluate.add_argument("--rerank", action="store_true")
    evaluate.add_argument("--verify", choices=("legacy", "action", "model"), nargs="+",
                          default=["action"], help="compare evidence gates on identical recalled candidates")
    evaluate.add_argument("--split", choices=("development", "holdout"))
    replay_command = commands.add_parser("replay", help="inspect a saved list decision")
    replay_command.add_argument("request_id")
    replay_command.add_argument("--compare", action="store_true",
                                help="recompute mixed and organic pages with isolated simulated reservations")
    args = parser.parse_args()

    if args.command == "init":
        initialize()
        print(f"Initialized PostgreSQL and {media_dir()}")
    elif args.command == "search-deploy":
        from .search.vespa_client import deploy

        deploy()
        print("Vespa ready")
    elif args.command == "search-prepare-models":
        from .search.model_app import prepare_models

        prepare_models(include_rewriter=args.rewrite)
    elif args.command in {"search-index", "search-rebuild"}:
        from .search.index import index_catalog

        with connect() as conn:
            result = index_catalog(conn, rebuild=args.command == "search-rebuild",
                                   evidence_level=args.evidence, evaluation=args.evaluation,
                                   with_embeddings=args.embeddings)
        print(json.dumps(result))
    elif args.command == "search-eval":
        from .search.evaluation import run_evaluation

        with connect() as conn:
            report = run_evaluation(conn, args.recall, limit=args.budget, repeats=args.repeats,
                                    reranking=args.rerank, split=args.split, verifiers=tuple(args.verify))
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        try:
            decision = replay(args.request_id, compare=args.compare)
        except LookupError as error:
            parser.exit(1, f"{error}\n")
        print(json.dumps(decision, ensure_ascii=False, indent=2,
                         default=lambda time: time.isoformat()))


if __name__ == "__main__":
    main()
