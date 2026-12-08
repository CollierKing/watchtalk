"""Multi-tenant per-user workspaces, device token hashes, and 1-step pairing codes."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from watchtalk_server.auth import authorized, bearer_token
from watchtalk_server.call_threads import CALL_HISTORY_CHARS, CALL_HISTORY_TURNS, THREAD_REASON, CallThreads, thread_opening
from watchtalk_server.chat import CHAT_PROMPT_FILE, Chat, chat_available, profile_parts
from watchtalk_server.chat_store import ChatStore
from watchtalk_server.check_ins import CheckIns, CheckInState, RulesStore
from watchtalk_server.openings import RING_SECONDS, Openings, ring_key, voicemail_key
from watchtalk_server.pipelines import Opening, call_timing
from watchtalk_server.push import DeviceStore, PendingRing, Ringer
from watchtalk_server.recordings import Recordings
from watchtalk_server.tool_settings import ToolSettings, ToolSettingsStore
from watchtalk_server.voicemail import VOICEMAIL_SECONDS, Voicemails, VoicemailStore, callback_opening
from watchtalk_server.warmup import prime_agent

if TYPE_CHECKING:
    from watchtalk_server.acknowledgment import Acknowledgments
    from watchtalk_server.config import Settings
    from watchtalk_server.tracing import Tracer

USER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
PAIRING_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
PAIRING_CODE_LEN = 6
DEFAULT_PAIRING_TTL_SECONDS = 300
MAX_PAIRING_TTL_SECONDS = 900
MAX_PENDING_PAIRINGS = 200
MAX_LABEL_LEN = 64
MAX_PLATFORM_LEN = 32
MAX_MODEL_LEN = 64


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def valid_user_id(value: str) -> str:
    cleaned = value.strip().lower()
    if not USER_ID_RE.fullmatch(cleaned) or cleaned == "owner":
        raise ValueError("Invalid user_id (must match [a-z0-9._-], 1-63 chars, not 'owner').")
    return cleaned


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class TenantDevice:
    """One paired Watch bearer token belonging to a user. Only `token_sha256` is persisted."""

    device_id: str
    label: str
    platform: str
    device_model: str
    token_sha256: str = field(repr=False)
    created_at: str
    last_seen_at: str | None = None

    def public_view(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "label": self.label,
            "platform": self.platform,
            "device_model": self.device_model,
            "created_at": self.created_at,
            "last_seen_at": self.last_seen_at,
        }


@dataclass
class TenantRecord:
    """One provisioned user in `tenants.json`."""

    user_id: str
    display_name: str
    suspended: bool = False
    created_at: str = field(default_factory=_now_iso)
    devices: list[TenantDevice] = field(default_factory=list)


class TenantWorkspace:
    """Isolated per-user runtime stores (settings, chats, voicemails, push tokens, check-ins)."""

    def __init__(
        self,
        *,
        user_id: str,
        tool_settings: ToolSettingsStore,
        chat_store: ChatStore,
        call_threads: CallThreads,
        chat: Chat,
        ringer: Ringer,
        voicemails: Voicemails,
        openings: Openings,
        recordings: Recordings,
        check_ins: CheckIns,
    ):
        self.user_id = user_id
        self.tool_settings = tool_settings
        self.chat_store = chat_store
        self.call_threads = call_threads
        self.chat = chat
        self.ringer = ringer
        self.voicemails = voicemails
        self.openings = openings
        self.recordings = recordings
        self.check_ins = check_ins

    async def ring_watch(
        self,
        sessions: set[Any],
        reason: str | None,
        voicemail: str | None = None,
        check_in: str | None = None,
        caller: str | None = None,
        thread_id: int | None = None,
        opening: Opening | None = None,
    ):
        if not self.ringer.configured:
            return "push_off"
        if not self.ringer.store.devices:
            return "no_device"
        if any(not s.closed and getattr(s, "user_id", "owner") == self.user_id for s in sessions):
            return "busy"

        def prepare(call_id: str):
            if thread_id is not None:
                self.call_threads.ringing(call_id, thread_id)
            if opening is not None:
                self.openings.prepare(ring_key(call_id), opening, self.voicemails.last_voice, RING_SECONDS)
            elif reason:
                from watchtalk_server.voicemail import ring_opening

                self.openings.prepare(ring_key(call_id), ring_opening(reason), self.voicemails.last_voice, RING_SECONDS)

        result = await self.ringer.ring(
            reason, voicemail, check_in, caller, before_send=prepare, thread_id=thread_id, opening=opening
        )
        if not result.delivered:
            self.openings.discard(ring_key(result.call_id))
            self.call_threads.rang(result.call_id)
        return result

    async def missed(self, call_id: str, ring: PendingRing):
        self.openings.discard(ring_key(call_id))
        if ring.thread_id is not None:
            self.call_threads.rang(call_id)
            await self.call_threads.missed(ring.thread_id)
            return
        if (ref := self.check_ins.call(ring.check_in)) is not None:
            await asyncio.to_thread(self.check_ins.state.record, ref.ref, "voicemail")
        left = await self.voicemails.leave(call_id, ring)
        await self.call_threads.voicemail(left, ring.caller)
        opening = callback_opening(left, self.tool_settings.current.zone())
        self.openings.prepare(voicemail_key(left.id), opening, self.voicemails.last_voice, VOICEMAIL_SECONDS)

    def answer_ring(self, call_id: str | None) -> PendingRing | None:
        ring = self.ringer.answer(call_id)
        if ring is not None and ring.thread_id is not None:
            self.call_threads.rang(call_id)
        if ring is not None and (ref := self.check_ins.call(ring.check_in)) is not None:
            ref.state.record(ref.ref, "answered")
        return ring

    async def ring_thread(self, sessions: set[Any], thread_id: int) -> str:
        thread = await asyncio.to_thread(self.chat_store.thread, thread_id)
        if thread is None:
            return "not_found"
        if self.chat.running is not None or thread_id in self.call_threads.states():
            return "busy"
        history = await asyncio.to_thread(self.chat_store.history, thread_id, CALL_HISTORY_CHARS, CALL_HISTORY_TURNS)
        caller = (thread.title or thread.caller or "Chat")[:40]
        result = await self.ring_watch(sessions, THREAD_REASON, caller=caller, thread_id=thread_id, opening=thread_opening(history))
        if isinstance(result, str):
            return result
        return "ringing" if result.delivered else "not_delivered"

    def can_ring(self) -> bool:
        return self.ringer.configured and bool(self.ringer.store.devices)

    async def close(self):
        await self.chat.close()
        await self.ringer.close()


@dataclass(frozen=True)
class Principal:
    """Authenticated caller resolved to a specific isolated `TenantWorkspace`."""

    user_id: str
    is_owner: bool
    device_id: str | None
    workspace: TenantWorkspace


@dataclass
class PendingPairing:
    """Single-use 6-character watch pairing invitation stored in RAM until redeemed or expired."""

    normalized_code: str
    display_code: str
    user_id: str
    display_name: str
    device_label: str
    tailnet_url: str | None
    tunnel_url: str | None
    access_client_id: str | None = field(default=None, repr=False)
    access_client_secret: str | None = field(default=None, repr=False)
    expires_at: float = 0.0


class PairingStore:
    """In-memory store of short-lived one-time Watch pairing codes."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, PendingPairing] = {}

    @staticmethod
    def normalize(raw_code: str) -> str:
        return re.sub(r"[\s-]+", "", raw_code).upper()

    def _prune(self, now: float):
        expired = [k for k, v in self._entries.items() if v.expires_at <= now]
        for k in expired:
            del self._entries[k]

    def create(
        self,
        *,
        user_id: str,
        display_name: str,
        device_label: str = "Wear OS Watch",
        tailnet_url: str | None = None,
        tunnel_url: str | None = None,
        access_client_id: str | None = None,
        access_client_secret: str | None = None,
        ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS,
    ) -> PendingPairing:
        ttl = min(max(int(ttl_seconds), 30), MAX_PAIRING_TTL_SECONDS)
        now = self._clock()
        with self._lock:
            self._prune(now)
            if len(self._entries) >= MAX_PENDING_PAIRINGS:
                oldest = min(self._entries, key=lambda k: self._entries[k].expires_at)
                del self._entries[oldest]
            while True:
                raw = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(PAIRING_CODE_LEN))
                if raw not in self._entries:
                    break
            entry = PendingPairing(
                normalized_code=raw,
                display_code=f"{raw[:3]}-{raw[3:]}",
                user_id=user_id,
                display_name=display_name,
                device_label=device_label[:MAX_LABEL_LEN] or "Watch",
                tailnet_url=tailnet_url,
                tunnel_url=tunnel_url,
                access_client_id=access_client_id,
                access_client_secret=access_client_secret,
                expires_at=now + ttl,
            )
            self._entries[raw] = entry
            return entry

    def pop_valid(self, raw_code: str) -> PendingPairing | None:
        cleaned = self.normalize(raw_code)
        if len(cleaned) != PAIRING_CODE_LEN:
            return None
        now = self._clock()
        with self._lock:
            matched_key: str | None = None
            for k in self._entries:
                if hmac.compare_digest(cleaned, k):
                    matched_key = k
            if matched_key is None:
                self._prune(now)
                return None
            entry = self._entries.pop(matched_key)
            self._prune(now)
            return entry if entry.expires_at > now else None


class TenantRegistry:
    """Manages persistent tenant records, hashed watch device tokens, and isolated per-user workspaces."""

    def __init__(
        self,
        root_dir: Path,
        settings: Settings,
        owner_workspace: TenantWorkspace,
        sessions: set[Any],
        acknowledgments: Acknowledgments,
        tracer: Tracer | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.root_dir = root_dir
        self.tenants_file = root_dir / "tenants.json"
        self.settings = settings
        self.owner_workspace = owner_workspace
        self.sessions = sessions
        self.acknowledgments = acknowledgments
        self.tracer = tracer
        self.pairings = PairingStore(clock=clock)
        self._lock = threading.Lock()
        self._records: dict[str, TenantRecord] = {}
        self._workspaces: dict[str, TenantWorkspace] = {}
        self._load()

    def _load(self):
        if not self.tenants_file.is_file():
            return
        try:
            raw = json.loads(self.tenants_file.read_text())
        except (OSError, ValueError):
            logger.warning("tenants.json is unreadable; starting with empty tenant registry")
            return
        for item in raw.get("users", []) if isinstance(raw, dict) else []:
            try:
                uid = valid_user_id(str(item.get("user_id", "")))
            except ValueError:
                continue
            devices = []
            for d in item.get("devices", []):
                sha = str(d.get("token_sha256", ""))
                did = str(d.get("device_id", ""))
                if len(sha) != 64 or not did:
                    continue
                devices.append(
                    TenantDevice(
                        device_id=did,
                        label=str(d.get("label", "Watch"))[:MAX_LABEL_LEN],
                        platform=str(d.get("platform", ""))[:MAX_PLATFORM_LEN],
                        device_model=str(d.get("device_model", ""))[:MAX_MODEL_LEN],
                        token_sha256=sha,
                        created_at=str(d.get("created_at") or _now_iso()),
                        last_seen_at=d.get("last_seen_at"),
                    )
                )
            self._records[uid] = TenantRecord(
                user_id=uid,
                display_name=str(item.get("display_name") or uid)[:80],
                suspended=bool(item.get("suspended", False)),
                created_at=str(item.get("created_at") or _now_iso()),
                devices=devices,
            )

    def _save_locked(self):
        self.root_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "users": [
                {
                    "user_id": rec.user_id,
                    "display_name": rec.display_name,
                    "suspended": rec.suspended,
                    "created_at": rec.created_at,
                    "devices": [asdict(d) for d in rec.devices],
                }
                for rec in self._records.values()
            ],
        }
        fd, tmp = tempfile.mkstemp(dir=self.root_dir, prefix=".tenants.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.tenants_file)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def workspace_for(self, user_id: str) -> TenantWorkspace:
        uid = valid_user_id(user_id)
        with self._lock:
            existing = self._workspaces.get(uid)
            if existing is not None:
                return existing
            user_dir = self.root_dir / "users" / uid
            user_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(user_dir, 0o700)
            notes_path = user_dir / "notes.md"
            if not notes_path.exists():
                notes_path.write_text(f"# {uid} Notes\n")
            store = ToolSettingsStore(
                user_dir / "settings.local.json",
                self.settings.profile_tools,
                call_timing(self.settings.profile, ToolSettings()),
            )
            if store.current.notes_file is None:
                try:
                    store.save(
                        ToolSettings(
                            **{**asdict(store.current), "notes_file": str(notes_path.resolve())}
                        )
                    )
                except Exception:  # noqa: BLE001 - best-effort default notes path
                    pass

            chat_store = ChatStore(user_dir / "chat.sqlite3")
            call_threads = CallThreads(chat_store)
            ringer = Ringer(self.settings.apns, DeviceStore(user_dir / "push-devices.json"))
            voicemails = Voicemails(
                self.settings.profile, VoicemailStore(user_dir / "voicemails"), ringer
            )
            openings = Openings(self.settings.profile)
            recordings = Recordings(user_dir / "recordings")

            async def ring_check_in(reason: str, voicemail: str, check_in: str, caller: str) -> str:
                result = await ws.ring_watch(self.sessions, reason, voicemail, check_in, caller)
                if isinstance(result, str):
                    return result
                return "rang" if result.delivered else "not_delivered"

            check_ins = CheckIns(
                RulesStore(user_dir / "check-ins.local.json"),
                CheckInState(user_dir / "check-ins.json"),
                lambda: store.current,
                ring_check_in,
            )
            chat = Chat(
                chat_store,
                store,
                profile_parts(self.settings.profile) if chat_available(self.settings.profile) else None,
                call_active=lambda: any(not s.closed and getattr(s, "user_id", "owner") == uid for s in self.sessions),
                tracer=self.tracer,
                profile_name=self.settings.profile.name,
                prime_chat=lambda snapshot: prime_agent(self.settings.profile, snapshot, CHAT_PROMPT_FILE.read_text().strip()),
                prime_voice=lambda snapshot: prime_agent(self.settings.profile, snapshot),
            )
            chat.call_threads = call_threads.states
            ws = TenantWorkspace(
                user_id=uid,
                tool_settings=store,
                chat_store=chat_store,
                call_threads=call_threads,
                chat=chat,
                ringer=ringer,
                voicemails=voicemails,
                openings=openings,
                recordings=recordings,
                check_ins=check_ins,
            )

            async def _on_missed(call_id: str, ring: PendingRing):
                await ws.missed(call_id, ring)

            ringer.on_missed = _on_missed
            self._workspaces[uid] = ws
            return ws

    def authenticate(self, authorization: str | None) -> Principal | None:
        token = bearer_token(authorization)
        if not token:
            return None
        owner_match = authorized(authorization, self.settings.tokens)
        presented_sha = hash_token(token)

        matched_uid: str | None = None
        matched_device: TenantDevice | None = None
        matched_suspended = False
        with self._lock:
            for rec in self._records.values():
                for dev in rec.devices:
                    is_match = hmac.compare_digest(presented_sha, dev.token_sha256)
                    if is_match:
                        matched_uid = rec.user_id
                        matched_device = dev
                        matched_suspended = rec.suspended

        if owner_match:
            return Principal(user_id="owner", is_owner=True, device_id=None, workspace=self.owner_workspace)
        if matched_uid is not None and matched_device is not None and not matched_suspended:
            matched_device.last_seen_at = _now_iso()
            return Principal(
                user_id=matched_uid,
                is_owner=False,
                device_id=matched_device.device_id,
                workspace=self.workspace_for(matched_uid),
            )
        return None

    def upsert_user(self, user_id: str, display_name: str | None = None, suspended: bool | None = None) -> TenantRecord:
        uid = valid_user_id(user_id)
        with self._lock:
            rec = self._records.get(uid)
            if rec is None:
                rec = TenantRecord(
                    user_id=uid,
                    display_name=(display_name or uid).strip()[:80] or uid,
                    suspended=bool(suspended) if suspended is not None else False,
                )
                self._records[uid] = rec
            else:
                if display_name is not None and display_name.strip():
                    rec.display_name = display_name.strip()[:80]
                if suspended is not None:
                    rec.suspended = bool(suspended)
            self._save_locked()
        self.workspace_for(uid)
        return rec

    def get_user(self, user_id: str) -> TenantRecord | None:
        uid = valid_user_id(user_id)
        with self._lock:
            return self._records.get(uid)

    def list_users(self) -> list[TenantRecord]:
        with self._lock:
            return sorted(self._records.values(), key=lambda r: r.user_id)

    def delete_user(self, user_id: str) -> bool:
        uid = valid_user_id(user_id)
        with self._lock:
            removed = self._records.pop(uid, None)
            self._workspaces.pop(uid, None)
            if removed is None:
                return False
            self._save_locked()
            return True

    def mint_device(
        self,
        user_id: str,
        *,
        label: str = "Watch",
        platform: str = "",
        device_model: str = "",
    ) -> tuple[TenantDevice, str]:
        uid = valid_user_id(user_id)
        plaintext = secrets.token_urlsafe(33)
        device = TenantDevice(
            device_id=f"dev_{secrets.token_hex(6)}",
            label=(label.strip() or "Watch")[:MAX_LABEL_LEN],
            platform=platform.strip()[:MAX_PLATFORM_LEN],
            device_model=device_model.strip()[:MAX_MODEL_LEN],
            token_sha256=hash_token(plaintext),
            created_at=_now_iso(),
        )
        with self._lock:
            rec = self._records.get(uid)
            if rec is None:
                rec = TenantRecord(user_id=uid, display_name=uid)
                self._records[uid] = rec
            rec.devices.append(device)
            self._save_locked()
        self.workspace_for(uid)
        return device, plaintext

    def revoke_device(self, user_id: str, device_id: str) -> bool:
        uid = valid_user_id(user_id)
        with self._lock:
            rec = self._records.get(uid)
            if rec is None:
                return False
            before = len(rec.devices)
            rec.devices = [d for d in rec.devices if d.device_id != device_id]
            if len(rec.devices) == before:
                return False
            self._save_locked()
            return True

    def redeem_pairing(
        self, raw_code: str, *, platform: str = "", device_model: str = ""
    ) -> dict[str, Any] | None:
        entry = self.pairings.pop_valid(raw_code)
        if entry is None:
            return None
        rec = self.get_user(entry.user_id)
        if rec is not None and rec.suspended:
            return None
        device, token = self.mint_device(
            entry.user_id,
            label=device_model or entry.device_label,
            platform=platform,
            device_model=device_model,
        )
        return {
            "user_id": entry.user_id,
            "display_name": entry.display_name,
            "device_id": device.device_id,
            "token": token,
            "tailnet_url": entry.tailnet_url,
            "tunnel_url": entry.tunnel_url,
            "access_client_id": entry.access_client_id,
            "access_client_secret": entry.access_client_secret,
        }

    def all_workspaces(self) -> list[TenantWorkspace]:
        with self._lock:
            return list(self._workspaces.values())
