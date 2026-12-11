# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com
#
# Light-weight Tailscale controls. Everything goes through pi-wg-helperd's
# fixed ts_* commands; nothing here can log out, re-authenticate or change
# SSH/subnet routes, so the Pi's tailnet registration cannot be disrupted.

import ipaddress
import logging

from fastapi import APIRouter, Depends
from pydantic import BaseModel, field_validator

from app.auth import current_user
from app.wg_helper_client import _call as _helper_call

logger = logging.getLogger("pi_config_ui.tailscale")

router = APIRouter(prefix="/api/tailscale", tags=["tailscale"], dependencies=[Depends(current_user)])


async def _call(cmd: str, **params) -> dict:
    return await _helper_call(cmd, _service="Tailscale", **params)


class ExitNodeRequest(BaseModel):
    enabled: bool


class PingRequest(BaseModel):
    peer: str

    @field_validator("peer")
    @classmethod
    def _ip_only(cls, value: str) -> str:
        return str(ipaddress.ip_address(value))


@router.get("/status")
async def status() -> dict:
    return await _call("ts_info")


@router.post("/exit-node")
async def exit_node(body: ExitNodeRequest) -> dict:
    result = await _call("ts_exit_node", enabled=body.enabled)
    logger.info("exit_node_changed", extra={"event": "tailscale.exit_node.changed", "enabled": body.enabled})
    return result


@router.post("/ping")
async def ping(body: PingRequest) -> dict:
    return await _call("ts_ping", peer=body.peer)


@router.post("/netcheck")
async def netcheck() -> dict:
    return await _call("ts_netcheck")
