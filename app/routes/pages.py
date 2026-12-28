from dataclasses import asdict

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import get_settings
from app.repository.db import read_snapshot
from app.services.valuation import build_dashboard_data


router = APIRouter()
templates = Jinja2Templates(directory="templates")


def _render_page(request: Request, active: str):
    with read_snapshot(get_settings().database_path) as conn:
        data = build_dashboard_data(conn)
    return templates.TemplateResponse(
        request,
        f"{active}.html",
        {"active": active, "page_data": asdict(data)},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/overview", response_class=HTMLResponse)
def overview(request: Request):
    return _render_page(request, "overview")


@router.get("/landing", include_in_schema=False)
def legacy_landing():
    return RedirectResponse("/overview")


@router.get("/analyst", response_class=HTMLResponse)
def analyst(request: Request):
    return _render_page(request, "analyst")
