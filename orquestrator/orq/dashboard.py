"""Dashboard local: HTML/CSS/JS sem CDN, servido pelo proprio agendador."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse, Response

WEB = Path(__file__).resolve().parent / "web"


def register_dashboard(app: FastAPI):
    @app.get("/")
    async def root():
        return RedirectResponse("/dashboard")

    @app.get("/dashboard")
    async def dashboard():
        return HTMLResponse((WEB / "index.html").read_text(encoding="utf-8"))

    @app.get("/dashboard/app.css")
    async def css():
        return Response((WEB / "app.css").read_text(encoding="utf-8"),
                        media_type="text/css", headers={"Cache-Control": "no-store"})

    @app.get("/dashboard/app.js")
    async def js():
        return Response((WEB / "app.js").read_text(encoding="utf-8"),
                        media_type="application/javascript", headers={"Cache-Control": "no-store"})
