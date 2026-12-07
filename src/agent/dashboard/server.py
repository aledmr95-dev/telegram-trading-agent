"""Server web della dashboard (aiohttp, nello stesso processo dell'agente).

Sola lettura: niente pulsanti che muovono soldi o cambiano lo stato (quelli restano su Telegram).
Accetta solo indirizzi del PC stesso o della rete di casa, chiede la password, e manda
intestazioni di sicurezza restrittive.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from aiohttp import web

from .auth import Sessions
from .snapshot import SnapshotBuilder

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
COOKIE = "agente_sessione"
SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'none'; script-src 'self'; style-src 'self'; "
                                "style-src-attr 'unsafe-inline'; "
                                "img-src 'self' data:; connect-src 'self'; form-action 'self'; "
                                "frame-ancestors 'none'; base-uri 'none'"),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
LOGIN_ERRORS = {
    "password": "Password sbagliata.",
    "bloccato": "Troppi tentativi sbagliati: riprova tra 5 minuti.",
}
_FILES = {"app.js": "application/javascript", "style.css": "text/css"}


def is_local_address(ip: str | None) -> bool:
    """Vero per il PC stesso e per gli indirizzi privati della rete di casa."""
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_loopback or addr.is_private or addr.is_link_local


def lan_address() -> str | None:
    """Indirizzo del PC nella rete di casa (nessun pacchetto viene inviato)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
    except OSError:
        return None
    return ip if is_local_address(ip) and not ip.startswith("127.") else None


BACKTEST_PAGE = Path("data") / "backtest" / "ultimo.html"
BACKTEST_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'none'; "
                "frame-ancestors 'none'; base-uri 'none'")


def build_app(engine, sessions: Sessions, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
              backtest_page: Path = BACKTEST_PAGE) -> web.Application:
    snapshots = SnapshotBuilder(engine)

    @web.middleware
    async def guard(request: web.Request, handler):
        if not is_local_address(request.remote):
            engine.record("unauthorized", {"where": "dashboard", "ip": request.remote})
            raise web.HTTPForbidden(text="Accesso consentito solo dalla rete di casa.")
        try:
            resp = await handler(request)
        except web.HTTPException as exc:
            for k, v in SECURITY_HEADERS.items():
                exc.headers.setdefault(k, v)
            raise
        for k, v in SECURITY_HEADERS.items():
            resp.headers.setdefault(k, v)
        return resp

    def logged_in(request: web.Request) -> bool:
        return sessions.valid(request.cookies.get(COOKIE))

    def redirect(url: str) -> web.Response:
        return web.Response(status=303, headers={"Location": url})

    def page(name: str, **fields: str) -> web.Response:
        text = (STATIC / name).read_text(encoding="utf-8")
        for k, v in fields.items():
            text = text.replace("{{" + k + "}}", v)
        return web.Response(text=text, content_type="text/html")

    async def index(request: web.Request) -> web.StreamResponse:
        if not logged_in(request):
            return redirect("/accesso")
        return page("index.html")

    async def login_page(request: web.Request) -> web.StreamResponse:
        if logged_in(request):
            return redirect("/")
        return page("login.html", errore=LOGIN_ERRORS.get(request.query.get("errore", ""), ""))

    async def login(request: web.Request) -> web.StreamResponse:
        form = await request.post()
        ip = request.remote or "?"
        if sessions.locked(ip):
            return redirect("/accesso?errore=bloccato")
        token = sessions.login(ip, str(form.get("password", ""))[:200])
        if token is None:
            engine.record("unauthorized", {"where": "dashboard_login", "ip": ip})
            return redirect("/accesso?errore=" + ("bloccato" if sessions.locked(ip) else "password"))
        engine.record("command", {"dashboard": "login", "ip": ip})
        resp = redirect("/")
        resp.set_cookie(COOKIE, token, max_age=30 * 24 * 3600, httponly=True, samesite="Strict", path="/")
        return resp

    async def logout(request: web.Request) -> web.StreamResponse:
        sessions.logout(request.cookies.get(COOKIE))
        resp = redirect("/accesso")
        resp.del_cookie(COOKIE, path="/")
        return resp

    async def api_state(request: web.Request) -> web.StreamResponse:
        if not logged_in(request):
            raise web.HTTPUnauthorized(text="accesso richiesto")
        data = snapshots.build(clock())
        return web.Response(text=json.dumps(data), content_type="application/json")

    async def trades_csv(request: web.Request) -> web.StreamResponse:
        if not logged_in(request):
            raise web.HTTPUnauthorized(text="accesso richiesto")
        name = f"registro-trade-{clock().strftime('%Y%m%d')}.csv"
        return web.Response(text=snapshots.trades_csv(), content_type="text/csv", charset="utf-8",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})

    async def backtest(request: web.Request) -> web.StreamResponse:
        if not logged_in(request):
            return redirect("/accesso")
        back = "<p><a href='/'>Torna alla dashboard</a></p>"
        if backtest_page.exists():
            text = backtest_page.read_text(encoding="utf-8").replace("<main>", "<main>" + back, 1)
        else:
            text = ("<!DOCTYPE html><html lang='it'><head><meta charset='utf-8'><title>Backtest</title></head>"
                    f"<body><main>{back}<h1>Nessun backtest ancora</h1><p>Fai doppio clic su backtest.bat "
                    "nella cartella dell'agente: alla fine il report compare qui.</p></main></body></html>")
        return web.Response(text=text, content_type="text/html", headers={"Content-Security-Policy": BACKTEST_CSP})

    async def static_file(request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        if name not in _FILES:
            raise web.HTTPNotFound()
        return web.Response(text=(STATIC / name).read_text(encoding="utf-8"), content_type=_FILES[name])

    app = web.Application(middlewares=[guard], client_max_size=16 * 1024)
    app.router.add_get("/", index)
    app.router.add_get("/accesso", login_page)
    app.router.add_post("/accesso", login)
    app.router.add_post("/esci", logout)
    app.router.add_get("/api/stato", api_state)
    app.router.add_get("/api/registro.csv", trades_csv)
    app.router.add_get("/backtest", backtest)
    app.router.add_get("/static/{name}", static_file)
    return app


async def serve(app: web.Application, host: str, port: int) -> web.AppRunner:
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    return runner
