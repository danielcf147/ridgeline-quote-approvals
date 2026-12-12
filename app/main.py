"""FastAPI service. Run with:  uvicorn app.main:app --port 8000"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Callable, Optional

from fastapi import Body, FastAPI, Header, HTTPException, Request

from app.config import Settings, load_settings
from app.db import Database
from app.reporting import ReportingData, load_drafts, load_reporting_data
from app.routing import process_drafts
from app.stock import StockClient
from app.workflow import decide

log = logging.getLogger("app.main")


def default_seeder(settings: Settings, data: ReportingData) -> tuple[list[dict], list[dict]]:
    """Run the Phase 1 pipeline over data/draft_quotes.json."""
    drafts = load_drafts(settings.data_dir)
    client = StockClient.from_settings(settings)
    return drafts, process_drafts(drafts, data, client, settings.processing_time, settings.rules)


def create_app(settings: Optional[Settings] = None,
               seeder: Optional[Callable[[Settings, ReportingData], tuple[list[dict], list[dict]]]] = None,
               ) -> FastAPI:
    settings = settings or load_settings()
    seeder = seeder or default_seeder

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.basicConfig(level=logging.INFO)
        data = load_reporting_data(settings.data_dir)
        db = Database(settings.db_path)
        if db.quote_count() == 0:
            log.info("Empty database at %s; processing drafts to seed it", settings.db_path)
            drafts, results = seeder(settings, data)
            db.seed(drafts, results)
        app.state.settings, app.state.data, app.state.db = settings, data, db
        yield
        db.close()

    app = FastAPI(title="Ridgeline Quote Approvals", lifespan=lifespan)

    def _db(request: Request) -> Database:
        return request.app.state.db

    def _quote_or_404(request: Request, quote_id: str) -> dict:
        q = _db(request).get_quote(quote_id)
        if q is None:
            raise HTTPException(404, f"quote {quote_id} not found")
        return q

    @app.get("/quotes")
    def list_quotes(request: Request, status: Optional[str] = None):
        return _db(request).list_quotes(status)

    @app.get("/quotes/{quote_id}")
    def get_quote(request: Request, quote_id: str):
        q = _quote_or_404(request, quote_id)
        return {**q, "approvals": _db(request).approvals_for(quote_id)}

    def _act(action: str, request: Request, quote_id: str, user_id: Optional[str], comment: Optional[str]):
        db = _db(request)
        quote = _quote_or_404(request, quote_id)
        user = request.app.state.data.approvers.get(user_id or "")
        d = decide(action, quote, user, request.app.state.settings.rules)
        if not d.allowed:
            db.audit_denied(quote_id, user_id, action, quote["status"], d.reason)
            raise HTTPException(403, d.reason)
        db.transition(quote_id, user.approver_id, action, d.step, d.decision, quote["status"], d.status_after, comment)
        return get_quote(request, quote_id)

    @app.post("/quotes/{quote_id}/signoff")
    def signoff(request: Request, quote_id: str, x_user_id: Optional[str] = Header(None),
                comment: Optional[str] = Body(None, embed=True)):
        return _act("signoff", request, quote_id, x_user_id, comment)

    @app.post("/quotes/{quote_id}/approve")
    def approve(request: Request, quote_id: str, x_user_id: Optional[str] = Header(None),
                comment: Optional[str] = Body(None, embed=True)):
        return _act("approve", request, quote_id, x_user_id, comment)

    @app.post("/quotes/{quote_id}/reject")
    def reject(request: Request, quote_id: str, x_user_id: Optional[str] = Header(None),
               comment: Optional[str] = Body(None, embed=True)):
        return _act("reject", request, quote_id, x_user_id, comment)

    @app.get("/audit")
    def audit(request: Request, quote_id: Optional[str] = None):
        return _db(request).audit_entries(quote_id)

    return app


app = create_app()
