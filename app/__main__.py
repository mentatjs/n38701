"""`uv run python -m app` - serve the dashboard."""
import argparse
import os

import uvicorn


def main():
    ap = argparse.ArgumentParser(prog="n38701", description="N38701 engine monitor dashboard")
    ap.add_argument("--db", default=os.environ.get("N38701_DB", "n38701_analysis.db"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8701)
    ap.add_argument("--reload", action="store_true")
    args = ap.parse_args()

    os.environ["N38701_DB"] = os.path.abspath(args.db)
    if not os.path.exists(args.db):
        raise SystemExit(f"{args.db} not found.  Build it first:\n"
                         f"    uv run python -m app.etl --csv-dir scratch --db {args.db}\n"
                         f"    uv run python -m app.analysis --db {args.db}")
    print(f"N38701 dashboard  ->  http://{args.host}:{args.port}")
    uvicorn.run("app.api:app", host=args.host, port=args.port, reload=args.reload)


if __name__ == "__main__":
    main()
