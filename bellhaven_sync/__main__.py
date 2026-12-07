"""CLI entry point.

    python -m bellhaven_sync run            # daily job: scrape + match + queue proposals (read-only on the CRM)
    python -m bellhaven_sync status         # queue summary
    python -m bellhaven_sync serve          # local review app on http://127.0.0.1:5000
"""
from __future__ import annotations

import argparse
import json
import logging
import sys


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass
    parser = argparse.ArgumentParser(prog="bellhaven_sync")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="scrape the website, match against the CRM and queue proposals")
    sub.add_parser("status", help="show the review queue")
    serve = sub.add_parser("serve", help="start the review app")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=5000)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.cmd == "run":
        from .pipeline import run
        print(json.dumps(run(), indent=2))
    elif args.cmd == "status":
        from .config import get_settings
        from .store import Store
        store = Store(get_settings().db_path)
        print(json.dumps(store.counts(), indent=2))
        for p in store.list_proposals("pending"):
            print(f"  {p['fingerprint']}  {p['kind']:<15} {p['confidence']:<7} {p['title']}")
    elif args.cmd == "serve":
        from .web import create_app
        create_app().run(host=args.host, port=args.port, debug=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
