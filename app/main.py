# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app import __version__, adguard, monitor, network, routing, system, tailscale, wireguard
from app.auth import current_user, router as auth_router
from app.config import settings
from app.templating import APP_TITLE, error_page, templates

logging.basicConfig(
    level=logging.INFO,
    format='{"time":"%(asctime)s","level":"%(levelname)s","service.name":"pi-config-ui","message":"%(message)s"}',
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(monitor.heartbeat_loop())
    app.state.heartbeat_task = task  # strong ref so it isn't garbage-collected
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


app = FastAPI(title=APP_TITLE, version=__version__, lifespan=lifespan)

app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    # "strict" silently drops the cookie on the top-level cross-site
    # redirect Authentik sends back to /auth/callback, breaking every OIDC
    # login (see docs/PROJECT_NOTES.md). "lax" is the
    # standard setting for OAuth/OIDC redirect flows and still blocks the
    # cookie on cross-site POST/subresource requests.
    same_site="lax",
    https_only=True,
)

app.mount("/static", StaticFiles(directory="app/static"), name="static")

app.include_router(auth_router)
app.include_router(network.router)
app.include_router(routing.router)
app.include_router(monitor.router)
app.include_router(system.router)
app.include_router(wireguard.router)
app.include_router(tailscale.router)
app.include_router(adguard.router)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    # AdGuard's own UI ships inline scripts/styles; relax only under its proxy prefix.
    response.headers["Content-Security-Policy"] = (
        adguard.CSP if request.url.path.startswith(adguard.PREFIX + "/")
        else "default-src 'self'; img-src 'self' data:")
    response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.get("/")
async def dashboard(request: Request, user=Depends(current_user)):
    return templates.TemplateResponse(request, "dashboard.html", {"user": user})


@app.get("/network")
async def network_page(request: Request, user=Depends(current_user)):
    return templates.TemplateResponse(request, "network.html", {"user": user})


@app.get("/routing")
async def routing_page(request: Request, user=Depends(current_user)):
    return templates.TemplateResponse(request, "routing.html", {"user": user})


@app.get("/wireguard")
async def wireguard_page(request: Request, user=Depends(current_user)):
    return templates.TemplateResponse(request, "wireguard.html", {"user": user})


@app.get("/tailscale")
async def tailscale_page(request: Request, user=Depends(current_user)):
    return templates.TemplateResponse(request, "tailscale.html", {"user": user})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logging.getLogger("pi_config_ui").exception("unhandled_exception", extra={"event": "http.unhandled_exception"})
    # "/" and /auth/* are where a redirect would loop back to themselves (via current_user).
    if request.method == "GET" and request.url.path != "/" and not request.url.path.startswith("/auth/"):
        return RedirectResponse(url="/")
    if request.method == "GET":
        return error_page(request, 500, "Something went wrong", "The page couldn't be loaded.", "/", "Try again")
    return JSONResponse(status_code=500, content={"detail": "Internal error"})
