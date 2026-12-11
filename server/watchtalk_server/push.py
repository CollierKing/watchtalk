"""Agent-initiated calls (SPEC section 6.13): VoIP push tokens, APNs, and pending rings.

The Watch registers its PushKit VoIP token with `PUT /push/voip` between
calls. `POST /calls` sends a VoIP push through APNs, authenticated with a
token-based `.p8` key that stays outside git. The push carries only a call
id; the Watch reports it to CallKit, and on answer opens a normal session
whose `session.start` names that id, so the agent speaks first.

A ring with a reason that goes unanswered (the Watch reports it missed, or
it expires) is handed to `on_missed`, which leaves a voicemail (section 6.14). The voicemail's notification is an ordinary alert push, sent
to the separate alert tokens from `PUT /push/alert`.

```text
[POST /calls {reason}] -> ring -> pending -> answer (session.start call_id)
                                          -> missed / expired -> on_missed(call_id, ring)
```

Device tokens and the signing key are never logged.
"""

import asyncio
import base64
import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from loguru import logger

from watchtalk_server.config import ConfigError

# MARK: - Constants

ENVIRONMENTS = {
    "development": "https://api.sandbox.push.apple.com",
    "production": "https://api.push.apple.com",
}
# APNs device tokens are 32 bytes today; accept up to 100 bytes of hex.
TOKEN_PATTERN = re.compile(r"[0-9a-f]{64,200}")
# Most devices kept; the newest registrations win.
MAX_DEVICES = 8
# Apple: refresh the provider token between 20 and 60 minutes.
JWT_LIFETIME_SECONDS = 40 * 60
# The Watch stops ringing after 30 s (SPEC section 4.7); an answer can
# arrive a little later than the ring started.
PENDING_RING_SECONDS = 60
# Section 6.13: the longest `caller` a ring push carries; the Watch shows it on the incoming call.
MAX_CALLER_LENGTH = 40

# APNs reasons that mean the device token is no longer valid.
DEAD_TOKEN_REASONS = {"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic"}
DEFAULT_STORE = Path.home() / ".local" / "state" / "watchtalk" / "push-devices.json"
# The alert tokens live next to the VoIP store, in their own file.
ALERT_STORE_NAME = "push-alert-devices.json"


# MARK: - Settings


@dataclass(frozen=True)
class ApnsSettings:
    """`WATCHTALK_APNS_*` from `.env`: the `.p8` key file, its key ID, the team ID, and the app's bundle ID."""

    key_file: Path
    key_id: str
    team_id: str
    bundle_id: str

    @property
    def topic(self) -> str:
        # VoIP pushes use the bundle ID with `.voip` appended.
        return f"{self.bundle_id}.voip"

    @property
    def alert_topic(self) -> str:
        # Alert pushes use the bundle ID itself.
        return self.bundle_id


def load_apns_settings(env: dict[str, str]) -> ApnsSettings | None:
    """All four values, or none (push turned off). Raises ConfigError otherwise."""
    keys = ("WATCHTALK_APNS_KEY_FILE", "WATCHTALK_APNS_KEY_ID", "WATCHTALK_APNS_TEAM_ID", "WATCHTALK_APNS_BUNDLE_ID")
    values = {k: env.get(k, "").strip() for k in keys}
    if not any(values.values()):
        return None
    missing = [k for k, v in values.items() if not v]
    if missing:
        raise ConfigError(f"Set all of {', '.join(keys)} or none; missing {', '.join(missing)}")
    key_file = Path(os.path.expanduser(values["WATCHTALK_APNS_KEY_FILE"]))
    if not key_file.is_file():
        raise ConfigError("WATCHTALK_APNS_KEY_FILE does not name a readable file")
    return ApnsSettings(
        key_file=key_file,
        key_id=values["WATCHTALK_APNS_KEY_ID"],
        team_id=values["WATCHTALK_APNS_TEAM_ID"],
        bundle_id=values["WATCHTALK_APNS_BUNDLE_ID"],
    )


# MARK: - Provider token


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class ProviderToken:
    """The APNs provider JWT (ES256), signed with the `.p8` key and reused for `JWT_LIFETIME_SECONDS`."""

    def __init__(self, settings: ApnsSettings, clock=time.time):
        try:
            key = serialization.load_pem_private_key(settings.key_file.read_bytes(), password=None)
        except (ValueError, TypeError, OSError):
            raise ConfigError("WATCHTALK_APNS_KEY_FILE is not an unencrypted PEM private key") from None
        if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
            raise ConfigError("WATCHTALK_APNS_KEY_FILE is not an APNs (P-256) key")
        self._key = key
        self._key_id = settings.key_id
        self._team_id = settings.team_id
        self._clock = clock
        self._token: str | None = None
        self._issued_at = 0.0

    def current(self) -> str:
        now = self._clock()
        if self._token is None or now - self._issued_at >= JWT_LIFETIME_SECONDS:
            self._token = self._sign(int(now))
            self._issued_at = now
        return self._token

    def _sign(self, issued_at: int) -> str:
        header = _b64(json.dumps({"alg": "ES256", "kid": self._key_id}, separators=(",", ":")).encode())
        claims = _b64(json.dumps({"iss": self._team_id, "iat": issued_at}, separators=(",", ":")).encode())
        signing_input = f"{header}.{claims}".encode()
        r, s = decode_dss_signature(self._key.sign(signing_input, ec.ECDSA(hashes.SHA256())))
        signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return f"{header}.{claims}.{_b64(signature)}"


# MARK: - Device store


@dataclass
class Device:
    """One registered Watch: its push token, which APNs environment issued it, and whose bearer token sent it.

    `owner` is `owner_id` of that bearer token; empty for a registration from before it was kept.
    """

    token: str
    environment: str
    registered_at: float = field(default_factory=time.time)
    owner: str = ""


def owner_id(bearer: str) -> str:
    """A bearer token's id in the device stores: its SHA-256, shortened, so the file never holds the token."""
    return hashlib.sha256(bearer.encode()).hexdigest()[:16]


class DeviceStore:
    """Registered push tokens (VoIP, or alert) in a JSON file outside the repository (mode 0600)."""

    def __init__(self, path: Path):
        self.path = path
        self._devices: dict[str, Device] = {}
        self._load()

    @property
    def devices(self) -> list[Device]:
        return sorted(self._devices.values(), key=lambda d: d.registered_at, reverse=True)

    def register(self, token: str, environment: str, owner: str = "") -> None:
        self._devices[token] = Device(token, environment, owner=owner)
        for stale in self.devices[MAX_DEVICES:]:
            del self._devices[stale.token]
        self._save()

    def remove(self, token: str) -> None:
        if self._devices.pop(token, None) is not None:
            self._save()

    def keep_owners(self, owners: set[str]) -> None:
        """Drops each device that a bearer token no longer in `owners` registered: removing a Watch's token
        stops its rings and voicemail alerts. A device registered before owners were kept stays until it
        registers again."""
        revoked = [d.token for d in self._devices.values() if d.owner and d.owner not in owners]
        for token in revoked:
            del self._devices[token]
        if revoked:
            self._save()

    def _load(self):
        try:
            entries = json.loads(self.path.read_text())
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            logger.warning("Push device store unreadable; starting empty")
            return
        for entry in entries if isinstance(entries, list) else []:
            try:
                device = Device(
                    entry["token"], entry["environment"], float(entry["registered_at"]), str(entry.get("owner", ""))
                )
            except (KeyError, TypeError, ValueError):
                continue
            if valid_token(device.token) and device.environment in ENVIRONMENTS:
                self._devices[device.token] = device

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        data = [vars(d) for d in self.devices]
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(temporary, self.path)


def valid_token(value: object) -> bool:
    return isinstance(value, str) and TOKEN_PATTERN.fullmatch(value) is not None


# MARK: - Ringer


@dataclass
class RingResult:
    """The outcome of `POST /calls`. `failures` holds APNs reason strings, never tokens."""

    call_id: str
    delivered: int = 0
    failures: list[str] = field(default_factory=list)


@dataclass
class PendingRing:
    """A delivered ring waiting for an answer: when it expires, and why the agent called.

    A scheduled check-in's ring also carries the words to leave as its
    voicemail and the check it is about (`check_ins.CheckRef.encode()`).
    """

    expires: float
    reason: str | None = None
    voicemail: str | None = None
    check_in: str | None = None
    # The ring's title on the Watch, and for "Call me" the chat thread it continues and the call's
    # opening context (`pipelines.Opening`); such a ring leaves no voicemail.
    caller: str | None = None
    thread_id: int | None = None
    opening: Any = None


Missed = Callable[[str, PendingRing], Awaitable[None]]


class Ringer:
    """Sends VoIP pushes and remembers each ring's call id until it is answered, missed, or expires.

    A missed or expired ring with a reason goes to `on_missed` once, in a
    background task. `alert` sends an ordinary notification to the alert tokens.
    """

    def __init__(
        self,
        settings: ApnsSettings | None,
        store: DeviceStore,
        client: httpx.AsyncClient | None = None,
        clock=time.monotonic,
        alerts: DeviceStore | None = None,
    ):
        self.store = store
        self.alerts = alerts or DeviceStore(store.path.with_name(ALERT_STORE_NAME))
        self.on_missed: Missed | None = None
        self._settings = settings
        self._token = ProviderToken(settings) if settings else None
        self._client = client
        self._clock = clock
        self._pending: dict[str, PendingRing] = {}
        # Voicemails being left, and the timers that sweep expired rings.
        self._tasks: set[asyncio.Task] = set()
        self._timers: set[asyncio.Task] = set()

    @property
    def configured(self) -> bool:
        return self._settings is not None

    async def ring(
        self,
        reason: str | None = None,
        voicemail: str | None = None,
        check_in: str | None = None,
        caller: str | None = None,
        before_send: Callable[[str], None] | None = None,
        thread_id: int | None = None,
        opening: Any = None,
    ) -> RingResult:
        """Pushes one call id to every registered device, with what the call is about as its `caller` if given.

        `before_send` gets the call id before the push leaves, so the Watch never asks about a ring the server
        does not know yet.
        """
        assert self._settings is not None
        result = RingResult(call_id=str(uuid.uuid4()).upper())
        if before_send is not None:
            before_send(result.call_id)
        headers = {
            "apns-push-type": "voip",
            "apns-topic": self._settings.topic,
            "apns-priority": "10",
            # Deliver now or never: a late ring is worse than none.
            "apns-expiration": "0",
        }
        payload = {"call_id": result.call_id}
        if caller:
            payload["caller"] = caller[:MAX_CALLER_LENGTH]
        result.delivered, result.failures = await self._send(self.store, payload, headers)
        if result.delivered:
            self.sweep()
            self._pending[result.call_id] = PendingRing(
                self._clock() + PENDING_RING_SECONDS, reason, voicemail, check_in, caller, thread_id, opening
            )
            if reason:
                self._spawn(self._sweep_later(), self._timers)
        logger.info(f"Ring {result.call_id}: delivered {result.delivered}, failures {result.failures}")
        return result

    def answer(self, call_id: str | None) -> PendingRing | None:
        """The pending ring, once, for a call id this server rang within `PENDING_RING_SECONDS`."""
        self.sweep()
        return self._pending.pop(call_id, None) if call_id is not None else None

    def missed(self, call_id: str) -> bool:
        """The Watch declined the ring or let it ring out. False for an unknown or answered call id."""
        self.sweep()
        ring = self._pending.pop(call_id, None)
        if ring is None:
            return False
        logger.info(f"Ring {call_id}: missed")
        self._leave_voicemail(call_id, ring)
        return True

    def sweep(self):
        """Ends expired rings; each one with a reason counts as missed."""
        now = self._clock()
        for call_id in [c for c, ring in self._pending.items() if ring.expires <= now]:
            ring = self._pending.pop(call_id)
            logger.info(f"Ring {call_id}: expired unanswered")
            self._leave_voicemail(call_id, ring)

    async def alert(self, payload: dict, expiration: int, collapse_id: str) -> int:
        """Sends an alert push to every alert token; returns how many devices accepted it."""
        if self._settings is None:
            return 0
        headers = {
            "apns-push-type": "alert",
            "apns-topic": self._settings.alert_topic,
            "apns-priority": "10",
            "apns-expiration": str(expiration),
            "apns-collapse-id": collapse_id,
        }
        delivered, failures = await self._send(self.alerts, payload, headers)
        logger.info(f"Alert push: delivered {delivered}, failures {failures}")
        return delivered

    async def _send(self, store: DeviceStore, payload: dict, headers: dict[str, str]) -> tuple[int, list[str]]:
        assert self._token is not None
        content = json.dumps(payload, separators=(",", ":"))
        headers = {"authorization": f"bearer {self._token.current()}", **headers}
        if self._client is None:
            self._client = httpx.AsyncClient(http2=True, timeout=10)
        delivered, failures = 0, []
        for device in store.devices:
            url = f"{ENVIRONMENTS[device.environment]}/3/device/{device.token}"
            try:
                response = await self._client.post(url, content=content, headers=headers)
            except httpx.HTTPError as e:
                failures.append(type(e).__name__)
                continue
            if response.status_code == 200:
                delivered += 1
                continue
            reason = _reason(response)
            failures.append(reason)
            if reason in DEAD_TOKEN_REASONS or response.status_code == 410:
                store.remove(device.token)
        return delivered, failures

    def _leave_voicemail(self, call_id: str, ring: PendingRing):
        if ring.reason and self.on_missed is not None:
            self._spawn(self.on_missed(call_id, ring), self._tasks)

    async def _sweep_later(self):
        # A little past the expiry, so the clock has passed it.
        await asyncio.sleep(PENDING_RING_SECONDS + 0.5)
        self.sweep()

    @staticmethod
    def _spawn(coroutine, tasks: set[asyncio.Task]):
        task = asyncio.create_task(coroutine)
        tasks.add(task)

        def finished(task: asyncio.Task):
            tasks.discard(task)
            if not task.cancelled() and task.exception() is not None:
                logger.error(f"Missed-ring task failed ({type(task.exception()).__name__})")

        task.add_done_callback(finished)

    async def drain(self):
        """Waits until no voicemail is being left."""
        # Only unfinished tasks: gather of finished ones returns without yielding,
        # so a finished task whose done callback has not removed it yet would
        # keep this loop from ever letting that callback run.
        while pending := [task for task in self._tasks if not task.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    async def close(self):
        for task in [*self._tasks, *self._timers]:
            task.cancel()
        if self._client is not None:
            await self._client.aclose()


def _reason(response: httpx.Response) -> str:
    try:
        reason = response.json().get("reason")
    except ValueError:
        reason = None
    return reason if isinstance(reason, str) and len(reason) <= 64 else f"HTTP {response.status_code}"
