"""VoxNexus control-plane admin API (`/api/admin/*`) and public 1-step Watch pairing (`/pair`)."""

from __future__ import annotations

import asyncio
import math
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from loguru import logger

from watchtalk_server.auth import FailureLimiter, authorized, client_key
from watchtalk_server.config import Settings
from watchtalk_server.eluvix import resolve_eluvix
from watchtalk_server.tenants import TenantRegistry, valid_user_id
from watchtalk_server.tool_settings import SettingsError, ToolSettingsStore

NO_STORE = {"Cache-Control": "no-store"}


def _apply_eluvix_patch(store: ToolSettingsStore, body: dict[str, Any]):
    def _mutate(current):
        nxt = current
        if "eluvix_url" in body:
            raw = body.get("eluvix_url")
            val = raw.strip() if isinstance(raw, str) else ""
            nxt = replace(nxt, eluvix_url=val or None)
        if body.get("clear_eluvix_api_key") is True:
            nxt = replace(nxt, eluvix_api_key=None)
        elif "eluvix_api_key" in body and isinstance(body["eluvix_api_key"], str) and body["eluvix_api_key"].strip():
            nxt = replace(nxt, eluvix_api_key=body["eluvix_api_key"].strip())
        if "eluvix_tier" in body:
            raw_tier = body.get("eluvix_tier")
            tier_val = raw_tier.strip() if isinstance(raw_tier, str) else ""
            nxt = replace(nxt, eluvix_tier=tier_val or None)
        if "eluvix_memory_on" in body and isinstance(body["eluvix_memory_on"], bool):
            nxt = replace(nxt, eluvix_memory_on=body["eluvix_memory_on"])
        return nxt

    store.update(_mutate)


async def _disconnect_sessions(sessions: set[Any], *, user_id: str | None = None, device_id: str | None = None):
    targets = [
        s
        for s in list(sessions)
        if not s.closed
        and (user_id is None or getattr(s, "user_id", None) == user_id)
        and (device_id is None or getattr(s, "device_id", None) == device_id)
    ]
    if targets:
        await asyncio.gather(*(s.finish("agent_ended") for s in targets), return_exceptions=True)


def add_admin_and_pairing_api(
    app: FastAPI,
    settings: Settings,
    tenants: TenantRegistry,
    sessions: set[Any],
    limiter: FailureLimiter,
):
    """Registers public `POST /pair` (rate-limited) and `/api/admin/*` (requires `WATCHTALK_ADMIN_TOKEN`)."""

    def admin_denial(request: Request) -> Response | None:
        if not settings.admin_token:
            return JSONResponse({"error": "admin_api_not_configured"}, status_code=503, headers=NO_STORE)
        client = client_key(request.headers, request.client.host if request.client else None)
        retry_after = limiter.retry_after(client)
        if retry_after is not None:
            return Response(status_code=429, headers={"Retry-After": str(max(math.ceil(retry_after), 1)), **NO_STORE})
        if not authorized(request.headers.get("authorization"), [settings.admin_token]):
            limiter.record_failure(client)
            logger.info("Rejected /api/admin request: invalid or missing admin token")
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer", **NO_STORE})
        return None

    # MARK: Public Watch Pairing Redemption

    @app.post("/pair")
    async def redeem_pair(request: Request):
        client = client_key(request.headers, request.client.host if request.client else None)
        retry_after = limiter.retry_after(client)
        if retry_after is not None:
            return Response(status_code=429, headers={"Retry-After": str(max(math.ceil(retry_after), 1)), **NO_STORE})
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "invalid_json"}, status_code=400, headers=NO_STORE)
        if not isinstance(body, dict) or not isinstance(body.get("code"), str):
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=NO_STORE)
        platform = str(body.get("platform") or "")
        device_model = str(body.get("device_model") or "")
        redeemed = await asyncio.to_thread(
            tenants.redeem_pairing,
            body["code"],
            platform=platform,
            device_model=device_model,
        )
        if redeemed is None:
            limiter.record_failure(client)
            logger.info("Watch pairing attempt rejected (invalid or expired code)")
            return JSONResponse({"error": "invalid_or_expired_code"}, status_code=401, headers=NO_STORE)
        logger.info(f"Watch paired for user {redeemed['user_id']} ({redeemed['device_id']})")
        return JSONResponse(redeemed, status_code=200, headers=NO_STORE)

    # MARK: Control-Plane Tenant & Device Administration

    def _user_summary(rec) -> dict[str, Any]:
        ws = tenants.workspace_for(rec.user_id)
        ts = ws.tool_settings.current
        eluvix = resolve_eluvix(tool_settings=ts)
        active = sum(
            1 for s in sessions if not s.closed and getattr(s, "user_id", None) == rec.user_id
        )
        return {
            "user_id": rec.user_id,
            "display_name": rec.display_name,
            "suspended": rec.suspended,
            "created_at": rec.created_at,
            "device_count": len(rec.devices),
            "devices": [d.public_view() for d in rec.devices],
            "active_sessions": active,
            "eluvix_url": ts.eluvix_url or eluvix.base_url,
            "eluvix_key_set": bool(ts.eluvix_api_key),
            "eluvix_tier": ts.eluvix_tier or "auto",
            "eluvix_memory_on": ts.eluvix_memory_on,
        }

    @app.get("/api/admin/users")
    async def list_users(request: Request):
        if denied := admin_denial(request):
            return denied
        recs = await asyncio.to_thread(tenants.list_users)
        return JSONResponse({"users": [_user_summary(r) for r in recs]}, headers=NO_STORE)

    @app.put("/api/admin/users/{user_id}")
    async def upsert_user(user_id: str, request: Request):
        if denied := admin_denial(request):
            return denied
        try:
            uid = valid_user_id(user_id)
            body = await request.json()
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400, headers=NO_STORE)
        if not isinstance(body, dict):
            return JSONResponse({"error": "Request body must be JSON object."}, status_code=400, headers=NO_STORE)

        display_name = body.get("display_name") if isinstance(body.get("display_name"), str) else None
        suspended = body.get("suspended") if isinstance(body.get("suspended"), bool) else None
        rec = await asyncio.to_thread(tenants.upsert_user, uid, display_name, suspended)
        ws = tenants.workspace_for(uid)
        try:
            await asyncio.to_thread(_apply_eluvix_patch, ws.tool_settings, body)
        except SettingsError as e:
            return JSONResponse({"error": str(e)}, status_code=400, headers=NO_STORE)
        if rec.suspended:
            await _disconnect_sessions(sessions, user_id=uid)
        return JSONResponse(_user_summary(rec), headers=NO_STORE)

    @app.delete("/api/admin/users/{user_id}")
    async def delete_user(user_id: str, request: Request):
        if denied := admin_denial(request):
            return denied
        try:
            uid = valid_user_id(user_id)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400, headers=NO_STORE)
        await _disconnect_sessions(sessions, user_id=uid)
        deleted = await asyncio.to_thread(tenants.delete_user, uid)
        if not deleted:
            return JSONResponse({"error": "not_found"}, status_code=404, headers=NO_STORE)
        return Response(status_code=204, headers=NO_STORE)

    @app.get("/api/admin/users/{user_id}/devices")
    async def list_devices(user_id: str, request: Request):
        if denied := admin_denial(request):
            return denied
        try:
            uid = valid_user_id(user_id)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400, headers=NO_STORE)
        rec = await asyncio.to_thread(tenants.get_user, uid)
        if rec is None:
            return JSONResponse({"error": "not_found"}, status_code=404, headers=NO_STORE)
        return JSONResponse({"devices": [d.public_view() for d in rec.devices]}, headers=NO_STORE)

    @app.post("/api/admin/users/{user_id}/devices")
    async def create_device(user_id: str, request: Request):
        if denied := admin_denial(request):
            return denied
        try:
            uid = valid_user_id(user_id)
            raw = await request.body()
            body = await request.json() if raw.strip() else {}
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400, headers=NO_STORE)
        if not isinstance(body, dict):
            body = {}
        device, token = await asyncio.to_thread(
            tenants.mint_device,
            uid,
            label=str(body.get("label") or "Watch"),
            platform=str(body.get("platform") or ""),
            device_model=str(body.get("device_model") or ""),
        )
        return JSONResponse({**device.public_view(), "token": token}, status_code=201, headers=NO_STORE)

    @app.delete("/api/admin/users/{user_id}/devices/{device_id}")
    async def delete_device(user_id: str, device_id: str, request: Request):
        if denied := admin_denial(request):
            return denied
        try:
            uid = valid_user_id(user_id)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400, headers=NO_STORE)
        await _disconnect_sessions(sessions, user_id=uid, device_id=device_id)
        removed = await asyncio.to_thread(tenants.revoke_device, uid, device_id)
        if not removed:
            return JSONResponse({"error": "not_found"}, status_code=404, headers=NO_STORE)
        return Response(status_code=204, headers=NO_STORE)

    @app.post("/api/admin/pairings")
    async def create_pairing(request: Request):
        if denied := admin_denial(request):
            return denied
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "invalid_json"}, status_code=400, headers=NO_STORE)
        if not isinstance(body, dict) or not isinstance(body.get("user_id"), str):
            return JSONResponse({"error": "user_id is required"}, status_code=400, headers=NO_STORE)
        try:
            uid = valid_user_id(body["user_id"])
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400, headers=NO_STORE)

        display_name = body.get("display_name") if isinstance(body.get("display_name"), str) else uid
        rec = await asyncio.to_thread(tenants.upsert_user, uid, display_name)
        if rec.suspended:
            return JSONResponse({"error": "user_suspended"}, status_code=403, headers=NO_STORE)

        ws = tenants.workspace_for(uid)
        try:
            await asyncio.to_thread(_apply_eluvix_patch, ws.tool_settings, body)
        except SettingsError as e:
            return JSONResponse({"error": str(e)}, status_code=400, headers=NO_STORE)

        ttl = body.get("ttl_seconds")
        ttl_seconds = ttl if isinstance(ttl, int) and not isinstance(ttl, bool) else 300
        entry = tenants.pairings.create(
            user_id=uid,
            display_name=rec.display_name,
            device_label=str(body.get("device_label") or "Wear OS Watch"),
            tailnet_url=body.get("tailnet_url") if isinstance(body.get("tailnet_url"), str) else None,
            tunnel_url=body.get("tunnel_url") if isinstance(body.get("tunnel_url"), str) else None,
            access_client_id=body.get("access_client_id") if isinstance(body.get("access_client_id"), str) else None,
            access_client_secret=(
                body.get("access_client_secret") if isinstance(body.get("access_client_secret"), str) else None
            ),
            ttl_seconds=ttl_seconds,
        )
        expires_iso = datetime.fromtimestamp(entry.expires_at, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        return JSONResponse(
            {
                "code": entry.display_code,
                "user_id": uid,
                "display_name": rec.display_name,
                "expires_at": expires_iso,
                "ttl_seconds": ttl_seconds,
            },
            status_code=201,
            headers=NO_STORE,
        )
