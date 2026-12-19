"""Find logbook pages that have not been read yet, and render them for reading.

The scans in .logs/ are photographs, many handwritten, so a person or Claude has
to read them.  This keeps track of which pages that has been done for.  A page is
known by the content of its image, so renaming a PDF, or replacing it with a
longer one that has the same scans in it, brings up only the new pages.

    uv run python -m app.logbook_pages         render unread pages to .logs/pages/
    uv run python -m app.logbook_pages done    record the rendered pages as read

Used by the /logbook-check command.  Needs poppler (pdfimages, pdftoppm).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from glob import glob

LOGS = os.environ.get("N38701_LOGS", ".logs")


def _paths():
    return os.path.join(LOGS, "read_pages.json"), os.path.join(LOGS, "pages")


def _run(*cmd) -> str:
    return subprocess.run(cmd, check=True, capture_output=True).stdout.decode("utf-8", "replace")


def page_hashes(pdf: str) -> dict[int, str]:
    """Page number -> hash of everything scanned onto it."""
    n = int(re.search(r"^Pages:\s+(\d+)", _run("pdfinfo", pdf), re.M)[1])
    parts: dict[int, list[str]] = {p: [] for p in range(1, n + 1)}
    with tempfile.TemporaryDirectory() as tmp:
        _run("pdfimages", "-all", "-p", pdf, os.path.join(tmp, "i"))
        for name in sorted(os.listdir(tmp)):
            with open(os.path.join(tmp, name), "rb") as f:
                parts[int(name.split("-")[1])].append(hashlib.sha256(f.read()).hexdigest())
    for p, found in parts.items():
        if not found:                      # no scan: identify it by its text
            found.append(_run("pdftotext", "-f", str(p), "-l", str(p), pdf, "-"))
    return {p: hashlib.sha256("".join(v).encode()).hexdigest()[:20] for p, v in parts.items()}


def render(pdf: str, page: int, out: str) -> None:
    _run("pdftoppm", "-jpeg", "-scale-to", "1600", "-singlefile",
         "-f", str(page), "-l", str(page), pdf, out)


def prepare() -> dict[str, str]:
    """Render unread pages; returns image name -> 'file, page N'."""
    state, pages = _paths()
    read = {}
    if os.path.exists(state):
        with open(state, encoding="utf-8") as f:
            read = json.load(f)
    pdfs = sorted(glob(os.path.join(LOGS, "*.pdf")))
    if not pdfs:
        raise SystemExit(f"No PDFs in {LOGS}/")
    shutil.rmtree(pages, ignore_errors=True)
    os.makedirs(pages)
    pending, images = {}, {}
    with ThreadPoolExecutor(4) as pool:
        jobs = []
        for pdf, hashes in zip(pdfs, pool.map(page_hashes, pdfs)):
            name = os.path.splitext(os.path.basename(pdf))[0]
            stem = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")
            for p, h in hashes.items():
                if h not in read and h not in pending:
                    pending[h] = f"{name}, page {p}"
                    images[f"{stem}-{p:03d}.jpg"] = pending[h]
                    jobs.append(pool.submit(render, pdf, p, os.path.join(pages, f"{stem}-{p:03d}")))
        for j in jobs:
            j.result()
    with open(os.path.join(pages, "pending.json"), "w", encoding="utf-8") as f:
        json.dump(pending, f, indent=1)
    return images


def mark_done() -> int:
    """Record exactly the pages the last run rendered, not whatever is there now."""
    state, pages = _paths()
    todo = os.path.join(pages, "pending.json")
    if not os.path.exists(todo):
        raise SystemExit("Nothing to record: run without arguments first.")
    with open(todo, encoding="utf-8") as f:
        pending = json.load(f)
    read = {}
    if os.path.exists(state):
        with open(state, encoding="utf-8") as f:
            read = json.load(f)
    with open(state + ".tmp", "w", encoding="utf-8") as f:
        json.dump(read | pending, f, indent=1)
    os.replace(state + ".tmp", state)
    shutil.rmtree(pages)
    return len(pending)


if __name__ == "__main__":
    if sys.argv[1:] == ["done"]:
        print(f"{mark_done()} pages recorded as read")
    elif not sys.argv[1:]:
        found = prepare()
        print(f"{len(found)} unread pages in {_paths()[1]}/")
        for image, where in found.items():
            print(f"  {image}  ({where})")
    else:
        raise SystemExit(__doc__)
