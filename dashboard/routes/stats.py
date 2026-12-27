from pathlib import Path

from fastapi import APIRouter, Request, Depends
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from dashboard.auth import require_auth
from dashboard.routes.accounts import _alert
import dashboard.api_client as api

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
router = APIRouter()

PERIODS = [(7, "7 days"), (30, "30 days"), (90, "90 days"), (0, "All time")]


@router.get("/stats", response_class=HTMLResponse)
def stats_page(request: Request, user: str = Depends(require_auth), account_id: int = 0, days: int = 30,
               sort: str = "views"):
    s, accounts, error = None, [], None
    try:
        s, accounts = api.get_stats(account_id, days, sort), api.list_accounts()
    except Exception as e:
        error = str(e)
    return templates.TemplateResponse(request, "stats.html", {
        "active": "stats", "user": user, "s": s, "accounts": accounts, "error": error, "periods": PERIODS,
        "account_id": account_id, "days": days})


@router.post("/stats/sync", response_class=HTMLResponse)
def stats_sync(user: str = Depends(require_auth)):
    try:
        api.sync_stats()
        return _alert("Refreshing from Instagram. Reload this page in a minute or two.")
    except Exception as e:
        return _alert(e, ok=False)
