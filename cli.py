import argparse
import logging

import sys
import time

from services.data_services import DataServices

logger = logging.getLogger('cli')
logger.setLevel(logging.DEBUG)
fh = logging.FileHandler('cli.log')
fh.setLevel(logging.DEBUG)
sh = logging.StreamHandler(sys.stdout)
sh.setLevel(logging.DEBUG)
formatter = logging.Formatter(
    '[%(asctime)s] [%(threadName)s] %(levelname)s [%(filename)s.%(funcName)s:%(lineno)d] %(message)s',
    datefmt='%a, %d %b %Y %H:%M:%S')
fh.setFormatter(formatter)
sh.setFormatter(formatter)
logger.addHandler(fh)
logger.addHandler(sh)


def get_arg_parser():
    parser = argparse.ArgumentParser(prog="n38701-cli", description="Utils for N38701 data analysis",
                                     epilog="Created by James P. Sefton (james.sefton@9bit-tech.com)")

    general = parser.add_argument_group("General Options", "Arguments used in general across several features")
    # GENERAL
    general.add_argument("--load-directory", help="Load using csv format")
    general.add_argument("--load-file", help="Load using csv format")
    general.add_argument("--analyze-error", help="Generate plot of error codes over time")

    dash = parser.add_argument_group(
        "Dashboard", "Typed analysis database and the web dashboard over it")
    dash.add_argument("--build", metavar="CSV_DIR", nargs="?", const="scratch",
                      help="Re-ingest the exports into the analysis database and derive "
                           "summaries and findings (default directory: scratch)")
    dash.add_argument("--serve", action="store_true",
                      help="Serve the dashboard at http://127.0.0.1:8701")
    dash.add_argument("--db", default="n38701_analysis.db",
                      help="Analysis database used by --build and --serve")
    dash.add_argument("--port", type=int, default=8701, help="Port for --serve")

    return parser


def run():
    parser = get_arg_parser()
    args = parser.parse_args()
    data = DataServices()

    if args.load_directory:
        data.load_csvs(path=args.load_directory)
        return

    if args.load_file:
        data.load_csv(path=args.load_file)
        return

    if args.analyze_error:
        error_code = args.analyze_error
        data.analyze_error(error_code=error_code)
        return

    if args.build:
        from app import analysis, etl
        etl.build(csv_dir=args.build, db_path=args.db)
        analysis.build(args.db)
        return

    if args.serve:
        import os
        import uvicorn
        if not os.path.exists(args.db):
            raise SystemExit(f"{args.db} not found - run `uv run python cli.py --build` first")
        os.environ["N38701_DB"] = os.path.abspath(args.db)
        logger.info(f"Dashboard on http://127.0.0.1:{args.port}")
        uvicorn.run("app.api:app", host="127.0.0.1", port=args.port)
        return

    parser.print_help()

def execute():
    try:
        start_time = time.perf_counter()
        run()
        elapsed_time = time.perf_counter() - start_time

        logger.info(f'Finished. Execution time: {time.strftime("%H:%M:%S", time.gmtime(elapsed_time))}')
    except RuntimeError as e:
        logger.error(e, stack_info=False, exc_info=True)


if __name__ == "__main__":
    execute()
