"""Client for the FAA Dynamic Regulatory System (https://drs.faa.gov).

The search page is a JavaScript shell; this talks to the JSON service behind it
through the same anonymous guest session the page gives every visitor.  That
service is undocumented, so everything that knows its shape lives here: moving
to the FAA's keyed API should mean replacing this module and nothing else.

Three behaviours that fail silently if forgotten:
  * Make and Model are exact-match filters.  A near miss returns zero results
    with HTTP 200, not an error.
  * Results come 25 to a page.
  * A "Current" AD can be a rescission (87-08-08 R3), and most ADs before
    about 2000 are HTML rather than PDF.
"""
from __future__ import annotations

import html
import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request

BASE = "https://drs.faa.gov"
DOC_TYPE = "ADFRAWD"
USER_AGENT = "ad-tracker/0.1"
MAX_PAGES = 40


class FAAError(RuntimeError):
    """The FAA site refused, failed, or answered in an unexpected shape."""


def _iso(us_date: str | None) -> str | None:
    m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", (us_date or "").strip())
    return f"{m[3]}-{m[1]}-{m[2]}" if m else None


def parse_document(raw: dict) -> dict:
    """Flatten one search hit into the fields the tracker stores."""
    meta = {x["metadataName"]: x.get("metadataValue") or ""
            for x in (raw.get("subText") or []) + (raw.get("description") or [])}
    uid = raw.get("docUniqueId") or ""
    return dict(
        ad_number=raw["headerLink"]["metadataValue"].strip(),
        doc_id=raw["id"], doc_unique_id=uid,
        heading=meta.get("Subject Heading", ""), subject=meta.get("Subject", ""),
        effective_date=_iso(meta.get("Effective Date")),
        faa_status=meta.get("Status") or raw.get("status") or "",
        make=meta.get("Make", ""), models=meta.get("Model", ""),
        product_type=meta.get("Product Type", ""),
        superseded_by=meta.get("Superseded By", ""),
        faa_url=f"{BASE}/browse/excelExternalWindow/{uid}")


class Client:
    def __init__(self, timeout: int = 60):
        self.timeout = timeout
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self._opener.addheaders = [("User-Agent", USER_AGENT), ("Accept", "*/*")]
        self._open(f"{BASE}/guest/login?targetUrl=/browse")

    def _open(self, request) -> bytes:
        try:
            with self._opener.open(request, timeout=self.timeout) as r:
                return r.read()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise FAAError(f"FAA site: {e}") from e

    def search(self, model: str | None = None, ad_number: str | None = None) -> list[dict]:
        """Every matching AD.  Raises rather than returning a partial list."""
        if ad_number:
            filters = {"AD Number": [ad_number]}
        elif model:
            filters = {"Status": ["Current"], "Model": [model]}
        else:
            raise ValueError("search needs a model or an AD number")
        found: dict[str, dict] = {}
        total = None
        for page in range(MAX_PAGES):
            body = json.dumps({"filters": filters, "page": page}).encode()
            raw = self._open(urllib.request.Request(
                f"{BASE}/api/browse/doctype/{DOC_TYPE}/documents/metadatas",
                body, {"Content-Type": "application/json"}))
            try:
                data = json.loads(raw)
                total = int(data["documentListTotalCount"])
                batch = [parse_document(d) for d in data.get("documentList") or []]
            except (ValueError, KeyError, TypeError) as e:
                raise FAAError(f"unexpected search response: {e!r}") from e
            before = len(found)
            found.update((d["doc_id"], d) for d in batch)
            if len(found) >= total or len(found) == before:
                break
        if len(found) != total:
            raise FAAError(f"search returned {len(found)} of {total} ADs")
        return list(found.values())

    def download(self, doc_id: str) -> tuple[str, bytes]:
        """(extension, bytes) of the original document."""
        data = self._open(f"{BASE}/api/content/alf/{doc_id}")
        if data.startswith(b"%PDF-"):
            return "pdf", data
        if b"<html" in data[:2000].lower():
            return "html", data
        raise FAAError(f"document {doc_id} is neither PDF nor HTML")


# --------------------------------------------------------------------------- #
# text extraction, for reading and for checking quotes
# --------------------------------------------------------------------------- #
def html_text(data: bytes) -> str:
    t = data.decode("utf-8", "replace")
    t = re.sub(r"(?is)<(style|script|head)\b.*?</\1>", " ", t)
    t = re.sub(r"(?i)<(br|/p|/div|/tr)[^>]*>", "\n", t)
    return html.unescape(re.sub(r"<[^>]+>", "", t))


def _run(*cmd) -> str:
    return subprocess.run(cmd, capture_output=True, timeout=180,
                          check=True).stdout.decode("utf-8", "replace")


def extract_text(path: str) -> str:
    """Best-effort text.  Scanned PDFs go through OCR when tesseract exists.

    Tables and formulas are often images even in a text PDF (2020-26-16), so
    applicability tables must be checked against the page itself.
    """
    if path.endswith(".html"):
        with open(path, "rb") as f:
            text = html_text(f.read())
    elif not shutil.which("pdftotext"):
        return ""
    else:
        text = _run("pdftotext", "-enc", "UTF-8", path, "-")
        if len(text.strip()) < 200 and shutil.which("tesseract") and shutil.which("pdftoppm"):
            with tempfile.TemporaryDirectory() as tmp:
                _run("pdftoppm", "-r", "200", "-gray", "-png", path, os.path.join(tmp, "p"))
                text = "\n".join(_run("tesseract", os.path.join(tmp, n), "-")
                                 for n in sorted(os.listdir(tmp)))
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()
