# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com
#
# SSO-protected reverse proxy to the local AdGuard Home UI at
# https://<app>/adguard/. AdGuard keeps its own login; only its agh_session
# cookie is forwarded, never this app's session cookie. Upstream is fixed to
# loopback so the path can never redirect the request elsewhere.

import logging
import re

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from app.auth import current_user

logger = logging.getLogger("pi_config_ui.adguard")

PREFIX = "/adguard"
UPSTREAM_HOST = "127.0.0.1"
UPSTREAM_PORT = 30005
MAX_BODY = 10 * 1024 * 1024
METHODS = ["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"]
FORWARD_REQUEST_HEADERS = {"accept", "accept-encoding", "accept-language", "content-type", "user-agent",
                           "if-none-match", "if-modified-since", "range"}
DROP_RESPONSE_HEADERS = {"date", "server", "connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
                         "proxy-authenticate", "proxy-authorization", "set-cookie", "location",
                         "content-security-policy", "x-frame-options", "strict-transport-security"}
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: https:; connect-src 'self'; frame-ancestors 'none'")
_COOKIE_PATH = re.compile(r"(?i)(;\s*path=)/(?=\s*(;|$))")

router = APIRouter(dependencies=[Depends(current_user)])


def _transport() -> httpx.AsyncBaseTransport:
    return httpx.AsyncHTTPTransport()


async def _body(request: Request) -> bytes | None:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY:
        return None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.get(PREFIX, include_in_schema=False)
async def adguard_root() -> RedirectResponse:
    return RedirectResponse(PREFIX + "/", status_code=307)


@router.api_route(PREFIX + "/{path:path}", methods=METHODS, include_in_schema=False)
async def adguard_proxy(path: str, request: Request) -> Response:
    body = await _body(request)
    if body is None:
        return Response("Request too large", status_code=413)
    headers = {k: v for k, v in request.headers.items() if k in FORWARD_REQUEST_HEADERS}
    # Raw bytes are relayed, so never let httpx add encodings the browser didn't ask for.
    headers["accept-encoding"] = headers.get("accept-encoding") or "identity"
    if "agh_session" in request.cookies:
        headers["cookie"] = "agh_session=" + request.cookies["agh_session"]
    if request.client:
        headers["x-forwarded-for"] = request.client.host
    url = httpx.URL(scheme="http", host=UPSTREAM_HOST, port=UPSTREAM_PORT, path="/" + path,
                    query=request.url.query.encode())
    client = httpx.AsyncClient(transport=_transport(), timeout=httpx.Timeout(30, connect=5),
                               follow_redirects=False)
    try:
        upstream = await client.send(client.build_request(request.method, url, headers=headers, content=body),
                                     stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        logger.error("adguard_unreachable", extra={"event": "adguard.proxy.unreachable", "error": str(exc)})
        return Response("AdGuard is unavailable", status_code=502)

    async def close() -> None:
        await upstream.aclose()
        await client.aclose()

    response = StreamingResponse(
        upstream.aiter_raw(), status_code=upstream.status_code, background=BackgroundTask(close),
        headers={k: v for k, v in upstream.headers.items() if k.lower() not in DROP_RESPONSE_HEADERS})
    location = upstream.headers.get("location")
    if location:
        response.headers["location"] = PREFIX + location if location.startswith("/") and not location.startswith("//") else location
    for cookie in upstream.headers.get_list("set-cookie"):
        response.headers.append("set-cookie", _COOKIE_PATH.sub(r"\1" + PREFIX + "/", cookie))
    return response
