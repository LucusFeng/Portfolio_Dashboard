import sqlite3
from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.repository.db import read_snapshot
from app.services.valuation import build_dashboard_data, build_dashboard_meta


router = APIRouter(prefix="/api")


def api_db_conn(request: Request):
    if request.url.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise HTTPException(status_code=400, detail="Use a localhost URL for the portfolio API.")
    with read_snapshot(get_settings().database_path) as conn:
        yield conn


@router.get("/dashboard")
def dashboard_json(conn: sqlite3.Connection = Depends(api_db_conn)):
    return JSONResponse(asdict(build_dashboard_data(conn)), headers={"Cache-Control": "no-store"})


@router.get("/meta")
def dashboard_meta(conn: sqlite3.Connection = Depends(api_db_conn)):
    return JSONResponse(asdict(build_dashboard_meta(conn)), headers={"Cache-Control": "no-store"})
