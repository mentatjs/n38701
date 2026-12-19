"""HTTP routes for the AD tracker.  These are the app's only write endpoints.

There is no authentication: the server binds to 127.0.0.1.  Hosting this
elsewhere needs a login in front of it first.
"""
from __future__ import annotations

import os
from datetime import date
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app import ads, ads_faa

router = APIRouter(prefix="/api/ads")
Kind = Literal["airframe", "engine", "propeller"]

# FAA documents are third-party HTML served from our own origin.
DOC_HEADERS = {
    "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:",
    "X-Content-Type-Options": "nosniff",
}


def analysis_db() -> str:
    return os.environ.get("N38701_DB", "n38701_analysis.db")


class Compliance(BaseModel):
    ad_number: str
    task: str
    date: date
    tach: float | None = Field(None, ge=0, le=50000)
    airframe_total: float | None = Field(None, ge=0, le=100000)
    part_hours: float | None = Field(None, ge=0, le=50000)
    method: str = ""
    logbook_ref: str = ""
    performed_by: str = ""
    notes: str = ""
    terminates: bool = False


class Applicability(BaseModel):
    applicability: Literal["applies", "check", "not_applicable"] | None = None
    note: str = ""
    confirmed_by: str = ""


class Component(BaseModel):
    make: str = ""
    model: str = Field(min_length=1)
    serial: str = ""
    ref_date: date | None = None
    ref_tach: float | None = Field(None, ge=0)
    ref_hours: float | None = Field(None, ge=0)
    hours_label: str = "total time"


class Settings(BaseModel):
    tach: float | None = Field(None, ge=0, le=50000)
    tach_date: date | None = None
    alert_hours: float = Field(25, ge=0)
    alert_days: int = Field(60, ge=0)
    spar_100h_inspections: int | None = Field(None, ge=0)


class Search(BaseModel):
    component: Kind
    model: str = ""
    ad_number: str = ""


@router.get("")
def tracker():
    return ads.snapshot(analysis_db())


@router.get("/alerts")
def alerts():
    return ads.alerts(analysis_db())


@router.post("/sync")
def sync():
    try:
        return ads.sync()
    except ads_faa.FAAError as e:
        raise HTTPException(502, str(e)) from e


@router.post("/compliance")
def add_compliance(body: Compliance):
    data = body.model_dump()
    data["date_"] = data.pop("date")
    try:
        return dict(id=ads.add_compliance(analysis_db(), **data))
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@router.delete("/compliance/{record_id}")
def delete_compliance(record_id: int):
    if not ads.owner_write("DELETE FROM compliance WHERE id=?", (record_id,)):
        raise HTTPException(404, "no such record")
    return dict(ok=True)


@router.put("/applicability/{ad_number}")
def set_applicability(ad_number: str, body: Applicability):
    rv = ads.load_reviews().get(ad_number)
    signed = bool(body.confirmed_by and rv)
    ads.owner_write("INSERT OR REPLACE INTO track VALUES (?,?,?,?,?,?)", (
        ad_number, body.applicability, body.note, body.confirmed_by if signed else None,
        date.today().isoformat() if signed else None, ads.review_key(rv) if signed else None))
    return dict(ok=True)


@router.put("/components/{kind}")
def set_component(kind: Kind, body: Component):
    ads.owner_write("INSERT OR REPLACE INTO component VALUES (?,?,?,?,?,?,?,?)", (
        kind, body.make.strip(), body.model.strip(), body.serial.strip(),
        body.ref_date.isoformat() if body.ref_date else None, body.ref_tach, body.ref_hours,
        body.hours_label))
    return dict(ok=True)


@router.put("/settings")
def set_settings(body: Settings):
    if (body.tach is None) != (body.tach_date is None):
        raise HTTPException(422, "a tach reading needs both a value and a date")
    with ads.connect() as conn:
        for k, v in body.model_dump(mode="json").items():
            conn.execute("INSERT OR REPLACE INTO setting VALUES (?,?)",
                         (k, None if v is None else f"{v:.10g}" if isinstance(v, float) else str(v)))
        ads.write_backup(conn)
    return dict(ok=True)


@router.post("/searches")
def add_search(body: Search):
    model, number = body.model.strip(), body.ad_number.strip()
    if bool(model) == bool(number):
        raise HTTPException(422, "give either a model or an AD number")
    ads.owner_write("INSERT INTO extra_search (component, model, ad_number) VALUES (?,?,?)",
                    (body.component, model or None, number or None))
    return dict(ok=True)


@router.delete("/searches/{search_id}")
def delete_search(search_id: int):
    if not ads.owner_write("DELETE FROM extra_search WHERE id=?", (search_id,)):
        raise HTTPException(404, "no such search")
    return dict(ok=True)


@router.get("/document/{ad_number}")
def document(ad_number: str):
    with ads.connect() as conn:
        r = conn.execute("SELECT file FROM ad WHERE ad_number=?", (ad_number,)).fetchone()
    path = os.path.join(ads.docs_dir(), r["file"]) if r and r["file"] else None
    if not path or not os.path.exists(path):
        raise HTTPException(404, "document not stored; run a sync")
    pdf = path.endswith(".pdf")
    # A sandboxed response disables the browser's PDF viewer, and a PDF cannot
    # script this origin, so only the HTML gets the policy.
    return FileResponse(path, media_type="application/pdf" if pdf else "text/html",
                        headers={"X-Content-Type-Options": "nosniff"} if pdf else DOC_HEADERS)
