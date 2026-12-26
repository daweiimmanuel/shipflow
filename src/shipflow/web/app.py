"""The review screen. It runs on the reviewer's own computer and is the only place where proposals are decided."""

import sqlite3
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from shipflow import approvals, db
from shipflow.proposals import ProposalError
from shipflow.web import views

HERE = Path(__file__).parent
LOCAL_NAMES = {"127.0.0.1", "localhost"}
HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; script-src 'self'; font-src 'self'; img-src 'self' data:; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}

templates = Jinja2Templates(HERE / "templates")
templates.env.trim_blocks = templates.env.lstrip_blocks = True


def _day(value: date | str) -> str:
    value = date.fromisoformat(value[:10]) if isinstance(value, str) else value
    return f"{value:%a, %b} {value.day}, {value.year}"


templates.env.filters["day"] = _day
templates.env.filters["usd"] = lambda cents: f"${cents / 100:,.2f}"


def create_app(db_path: Path) -> FastAPI:
    app = FastAPI(title="ShipFlow", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def only_this_browser_page(request: Request, call_next):
        """There is no login, so refuse requests that another website could cause."""
        host = request.headers.get("host", "")
        if urlsplit(f"//{host}").hostname not in LOCAL_NAMES:
            return PlainTextResponse("ShipFlow only answers on 127.0.0.1.", 403)
        if request.method not in ("GET", "HEAD") and request.headers.get("origin") != f"http://{host}":
            return PlainTextResponse("Decisions can only be made from the ShipFlow page itself.", 403)
        response = await call_next(request)
        response.headers.update(HEADERS)
        return response

    def read(build) -> dict:
        conn = db.connect(db_path)
        try:
            conn.execute("PRAGMA query_only = ON")
            return {"queue": views.queue(conn)} | build(conn)
        finally:
            conn.close()

    def page(request: Request, build, status: int = 200) -> HTMLResponse:
        try:
            context = read(build)
        except views.NotFound as error:
            context, status = read(lambda conn: {"problem": str(error)}), 404
        return templates.TemplateResponse(request, "review.html", context, status_code=status)

    @app.get("/")
    def home(request: Request):
        queue = read(lambda conn: {})["queue"]
        if waiting := queue["open"] + queue["failed"]:
            return RedirectResponse(waiting[0]["href"], 303)
        return page(request, lambda conn: {})

    @app.get("/review/{proposal_id}")
    def review(request: Request, proposal_id: int):
        def build(conn):
            root = views.root_id(conn, proposal_id)
            return {"redirect": root} if root != proposal_id else views.proposal_page(conn, proposal_id)

        try:
            context = read(build)
        except views.NotFound:
            return page(request, build)
        if "redirect" in context:
            return RedirectResponse(f"/review/{context['redirect']}#freight", 303)
        return templates.TemplateResponse(request, "review.html", context)

    @app.get("/runs/{run_id}")
    def run(request: Request, run_id: str):
        return page(request, lambda conn: views.run_page(conn, run_id))

    def decide(request: Request, proposal_id: int, action):
        conn: sqlite3.Connection = db.connect(db_path)
        try:
            root = views.root_id(conn, proposal_id)
            action(conn)
        except views.NotFound:
            return page(request, lambda c: views.proposal_page(c, proposal_id))
        except ProposalError as error:
            refusal = {"proposal_id": proposal_id, "message": str(error)}
            return page(request, lambda c: views.proposal_page(c, root) | {"refusal": refusal}, 409)
        finally:
            conn.close()
        return RedirectResponse(f"/review/{root}#result", 303)

    @app.post("/review/{proposal_id}/approve")
    def approve(request: Request, proposal_id: int):
        return decide(request, proposal_id, lambda conn: approvals.approve(conn, proposal_id))

    @app.post("/review/{proposal_id}/reject")
    def reject(request: Request, proposal_id: int, reason: str = Form("")):
        if not reason.strip():
            return page(
                request,
                lambda conn: views.proposal_page(conn, views.root_id(conn, proposal_id)) | {"no_reason": proposal_id},
                422,
            )
        return decide(request, proposal_id, lambda conn: approvals.reject(conn, proposal_id, reason))

    return app
