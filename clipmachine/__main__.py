"""CLI: python -m clipmachine <command>"""
from __future__ import annotations

import argparse
import json
import logging
import os


def pick_host(requested: str | None) -> str:
    """Only open to the home network when phone access is on AND an app password protects it."""
    if requested:
        return requested
    phone = os.environ.get("CM_PHONE_ACCESS", "").lower() in ("on", "1", "yes", "true")
    if phone and not os.environ.get("CM_APP_PASSWORD"):
        print("Phone access needs a password: set CM_APP_PASSWORD in Settings. Staying on this computer only.")
    return "0.0.0.0" if phone and os.environ.get("CM_APP_PASSWORD") else "127.0.0.1"


def main() -> None:
    p = argparse.ArgumentParser(prog="clipmachine")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="web dashboard + background worker")
    s.add_argument("--host", default=None, help="default 127.0.0.1; 0.0.0.0 when phone access is on (CM_PHONE_ACCESS=on)")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--no-worker", action="store_true", help="run the worker separately")
    s.add_argument("--no-live", action="store_true", help="run the live watcher separately")
    sub.add_parser("worker", help="background worker only")
    sub.add_parser("live", help="live watcher/recorder only (if not running inside serve)")
    d = sub.add_parser("discover", help="run discovery for all niches now")
    d.add_argument("--niche", type=int)
    a = sub.add_parser("analyze", help="analyze a source id synchronously")
    a.add_argument("source_id", type=int)
    r = sub.add_parser("render", help="render a clip id synchronously")
    r.add_argument("clip_id", type=int)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.cmd == "serve":
        import uvicorn

        if args.no_worker:
            os.environ["CM_RUN_WORKER"] = "0"
        if args.no_live:
            os.environ["CM_RUN_LIVE"] = "0"
        from .config import settings as _s  # noqa: F401  (loads .env)

        args.host = pick_host(args.host)
        uvicorn.run("clipmachine.web.app:app", host=args.host, port=args.port)
    elif args.cmd == "worker":
        import threading

        from .worker import loop

        threading.Thread(target=loop, kwargs={"fast_lane": True}, daemon=True).start()
        loop()
    elif args.cmd == "live":
        import threading

        from .db import engine
        from .live.manager import LiveManager

        engine()
        LiveManager().run(threading.Event())
    elif args.cmd == "discover":
        from .discovery import discover_all, discover_niche

        print(json.dumps(discover_niche(args.niche) if args.niche else discover_all(), indent=2, default=str))
    elif args.cmd == "analyze":
        from .pipeline import analyze_source

        print(f"{analyze_source(args.source_id)} candidates")
    elif args.cmd == "render":
        from .pipeline import render_clip

        print(render_clip(args.clip_id))


if __name__ == "__main__":
    main()
