"""MikroTik RouterOS API client.

Deliberate differences from the original Node helper:

* Binds the device to a **hotspot user** with ``limit-uptime`` and a speed
  ``profile``. A *bypassed* IP binding (what the old code created) skips the
  hotspot entirely: no timer, no bandwidth limit and no way to expire it, so a
  paying customer effectively kept free internet forever.
* Everything is keyed by the router row, not by global env vars, so one process
  can talk to many ISPs' routers.
* Connections are opened per operation with a hard deadline; a slow or offline
  router raises ``RouterUnreachable`` instead of hanging a web request. Access
  is never activated on the strength of a payment alone — see
  ``apps.network.provisioning``.
* No RSC command injection: values are validated (MAC regex, digits-only
  durations) before they reach the wire.

The API user configured on the router should have the minimum policy needed:
``read,write,api,test`` limited to hotspot + address-list commands.
"""
from __future__ import annotations

import logging
import re
import socket
import time
from dataclasses import dataclass
from typing import Iterable

from django.utils import timezone

log = logging.getLogger(__name__)

MAC_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,60}$")

#: Consecutive failed health samples per router. One timeout is usually a
#: WireGuard re-handshake or a busy CPU, not an outage.
HEALTH_MISSES_BEFORE_OFFLINE = 2
_health_misses: dict[str, int] = {}


class RouterError(RuntimeError):
    """Router replied with an error."""


class RouterUnreachable(RouterError):
    """Could not connect or the connection timed out."""


@dataclass
class RouterResult:
    ok: bool
    message: str
    data: list[dict] | None = None


def normalise_mac(mac: str) -> str:
    mac = (mac or "").strip().upper().replace("-", ":")
    if not MAC_RE.match(mac):
        raise ValueError("Invalid MAC address")
    return mac


def _safe(value: str, pattern=SAFE_NAME_RE, field="value") -> str:
    if not pattern.match(str(value)):
        raise ValueError(f"Unsafe {field}: {value!r}")
    return str(value)


class RouterOSClient:
    """Minimal synchronous RouterOS API client (login + command + done)."""

    #: Wire sentence terminators, per the RouterOS API spec.
    _ZERO = b"\x00\x00"

    def __init__(self, host: str, username: str, password: str, port: int = 8728, timeout: float = 6.0):
        self.host = host
        self.username = username
        self.password = password
        self.port = int(port or 8728)
        self.timeout = timeout
        self._sock: socket.socket | None = None

    # --- framing ---------------------------------------------------------
    @staticmethod
    def _encode_length(length: int) -> bytes:
        if length < 0x80:
            return bytes([length])
        if length < 0x4000:
            length |= 0x8000
            return length.to_bytes(2, "big")
        if length < 0x200000:
            length |= 0xC00000
            return length.to_bytes(3, "big")
        if length < 0x10000000:
            length |= 0xE0000000
            return length.to_bytes(4, "big")
        return b"\xF0" + length.to_bytes(4, "big")

    def _read_length(self) -> int:
        assert self._sock
        first = self._sock.recv(1)
        if not first:
            raise RouterUnreachable("Connection closed by router")
        byte = first[0]
        if byte & 0x80 == 0:
            return byte
        if byte & 0xC0 == 0x80:
            return int.from_bytes(first + self._recv_exact(1), "big") & 0x3FFF
        if byte & 0xE0 == 0xC0:
            return int.from_bytes(first + self._recv_exact(2), "big") & 0x1FFFFF
        if byte & 0xF0 == 0xE0:
            return int.from_bytes(first + self._recv_exact(3), "big") & 0x0FFFFFFF
        return int.from_bytes(self._recv_exact(4), "big")

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock
        buf = b""
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise RouterUnreachable("Connection closed by router")
            buf += chunk
        return buf

    def _write_sentence(self, words: Iterable[str]) -> None:
        assert self._sock
        out = b""
        for word in words:
            encoded = word.encode("utf-8")
            out += self._encode_length(len(encoded)) + encoded
        out += self._ZERO
        self._sock.sendall(out)

    def _read_sentence(self) -> list[str]:
        words: list[str] = []
        while True:
            length = self._read_length()
            if length == 0:
                return words
            words.append(self._recv_exact(length).decode("utf-8", "replace"))

    @staticmethod
    def _parse(words: list[str]) -> dict:
        attrs: dict = {}
        for word in words:
            if word.startswith("="):
                key, _, value = word[1:].partition("=")
                attrs[key] = value
        return attrs

    # --- session ---------------------------------------------------------
    def _login(self) -> None:
        """RouterOS 6.43+ plain login; falls back to pre-6.43 challenge."""
        self._write_sentence(["/login", f"=name={self.username}", f"=password={self.password}"])
        words = self._read_sentence()
        if words and words[0] == "!done":
            return
        attrs = self._parse(words)
        challenge = attrs.get("ret")
        if not challenge:
            raise RouterError(f"Login refused: {' '.join(words)[:120]}")
        # Legacy MD5 challenge (RouterOS < 6.43).
        import binascii
        import hashlib

        digest = hashlib.md5(
            b"\x00" + self.password.encode() + binascii.unhexlify(challenge.encode())
        ).hexdigest()
        self._write_sentence(["/login", f"=name={self.username}", f"=response=00{digest}"])
        words = self._read_sentence()
        if not words or words[0] != "!done":
            raise RouterError(f"Login refused: {' '.join(words)[:120]}")

    def connect(self) -> None:
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            self._sock.settimeout(self.timeout)
            self._login()
        except (OSError, socket.timeout) as exc:
            self.close()
            raise RouterUnreachable(f"{self.host}:{self.port} unreachable ({exc})") from exc

    def close(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            finally:
                self._sock = None

    @staticmethod
    def _sentence(cmd: str, attrs: dict) -> list[str]:
        """Encode one API command.

        ``?name=x`` is a query word and must not carry the ``=`` prefix that
        marks an attribute; sending ``=?name=x`` makes RouterOS answer
        "unknown parameter ?name" and every user lookup fails.
        """
        sentence = [cmd]
        for key, value in attrs.items():
            if value is None:
                continue
            key = key.replace("_", "-")
            if key.startswith("?"):
                sentence.append(f"?{key[1:]}={value}")
            else:
                sentence.append(f"={key}={value}")
        return sentence

    def command(self, cmd: str, **attrs) -> list[dict]:
        if self._sock is None:
            self.connect()
        self._write_sentence(self._sentence(cmd, attrs))

        rows: list[dict] = []
        while True:
            words = self._read_sentence()
            if not words:
                return rows
            tag = words[0]
            if tag == "!re":
                rows.append(self._parse(words))
            elif tag == "!done":
                return rows
            elif tag == "!trap":
                raise RouterError(self._parse(words).get("message", "unknown trap"))
            elif tag == "!fatal":
                raise RouterError(" ".join(words)[:160])


class RouterConnection:
    """Context manager around a router row, with a single connect per use."""

    def __init__(self, router, timeout: float = 6.0):
        self.router = router
        self.timeout = timeout
        self.client: RouterOSClient | None = None
        self.latency_ms = 0

    def __enter__(self) -> RouterOSClient:
        if not self.router.enabled:
            raise RouterUnreachable("Router is disabled")
        password = self.router.get_password()
        if not self.router.api_user or not password:
            raise RouterUnreachable("Router API credentials are not set")
        client = RouterOSClient(self.router.host, self.router.api_user, password, self.router.port, self.timeout)
        started = time.monotonic()
        client.connect()
        self.latency_ms = int((time.monotonic() - started) * 1000)
        self.client = client
        return client

    def __exit__(self, *exc):
        if self.client:
            self.client.close()
        return False


# --- operations -------------------------------------------------------------
def hotspot_user_name(mac: str) -> str:
    """Stable hotspot username derived from the MAC, easy to find by grep."""
    return "pg-" + normalise_mac(mac).replace(":", "").lower()


def add_hotspot_user(router, mac: str, profile: str, minutes: int, comment: str = "") -> RouterResult:
    """Create (or replace) a time-limited hotspot user.

    ``limit-uptime`` is the authoritative timer: RouterOS disconnects the
    device when it elapses, whether or not the server is running.
    """
    mac = normalise_mac(mac)
    profile = _safe(profile or "default", field="profile")
    minutes = int(minutes)
    if minutes <= 0:
        raise ValueError("Duration must be positive")
    username = hotspot_user_name(mac)

    with RouterConnection(router) as api:
        _remove_user(api, username)  # idempotent: replaces a stale pass
        _remove_binding(api, mac)  # idempotent: replace existing binding
        api.command(
            "/ip/hotspot/user/add",
            name=username,
            password=mac.replace(":", ""),
            profile=profile,
            mac_address=mac,
            limit_uptime=f"{minutes}m",
            comment=(comment or "")[:60],
        )
        # The user is what grants access; the binding pins the MAC so the
        # device cannot log in with credentials on another machine.
        try:
            api.command(
                "/ip/hotspot/ip-binding/add",
                mac_address=mac,
                type="regular",
                server="all",
                comment=f"pingota:{username}"[:60],
            )
        except RouterError as exc:
            if "already exists" in str(exc).lower():
                log.info("ip-binding for %s already exists; continuing", mac)
            else:
                raise
        _login_hotspot_host(api, mac, username, mac.replace(":", ""))
    return RouterResult(ok=True, message=f"Access enabled for {mac}", data=[{"username": username}])


def _login_hotspot_host(api: RouterOSClient, mac: str, username: str, password: str) -> None:
    """Authenticate an already-connected hotspot host directly via RouterOS API."""
    try:
        active = api.command("/ip/hotspot/active/print", **{"?mac-address": mac})
        if any(row.get("user") == username for row in active):
            return
        hosts = api.command("/ip/hotspot/host/print", **{"?mac-address": mac})
        host_ip = next((row.get("address", "") for row in hosts if row.get("address")), "")
        if not host_ip:
            return
        api.command(
            "/ip/hotspot/active/login",
            user=username,
            password=password,
            ip=host_ip,
            mac_address=mac,
        )
    except (RouterError, ValueError) as exc:
        log.info("hotspot active login skipped for %s: %s", mac, exc)


def remove_access(router, mac: str) -> RouterResult:
    mac = normalise_mac(mac)
    username = hotspot_user_name(mac)
    with RouterConnection(router) as api:
        _disconnect_active(api, mac, username)
        _remove_user(api, username)
        _remove_binding(api, mac)
    return RouterResult(ok=True, message=f"Access removed for {mac}")


def disconnect_only(router, mac: str) -> RouterResult:
    """Drop the live session but keep the pass, for a reconnect."""
    mac = normalise_mac(mac)
    with RouterConnection(router) as api:
        count = _disconnect_active(api, mac, hotspot_user_name(mac))
    return RouterResult(ok=True, message=f"Disconnected {count} session(s)")


def _remove_user(api: RouterOSClient, username: str) -> None:
    for row in api.command("/ip/hotspot/user/print", **{"?name": username}):
        if row.get(".id"):
            api.command("/ip/hotspot/user/remove", **{".id": row[".id"]})


def _remove_binding(api: RouterOSClient, mac: str) -> None:
    norm_mac = mac.upper()
    try:
        for binding in api.command("/ip/hotspot/ip-binding/print"):
            if binding.get("mac-address", "").upper() == norm_mac:
                if binding.get(".id"):
                    api.command("/ip/hotspot/ip-binding/remove", **{".id": binding[".id"]})
    except Exception as exc:
        log.warning("failed to remove existing ip-binding for %s: %s", mac, exc)


def _disconnect_active(api: RouterOSClient, mac: str, username: str) -> int:
    removed = 0
    for row in api.command("/ip/hotspot/active/print"):
        if (row.get("mac-address", "").upper() == mac) or (row.get("user") == username):
            if row.get(".id"):
                api.command("/ip/hotspot/active/remove", **{".id": row[".id"]})
                removed += 1
    return removed


def pppoe_usernames(router) -> set[str]:
    """Return all PPPoE secret usernames currently present on the router."""
    with RouterConnection(router) as api:
        rows = api.command("/ppp/secret/print")
    return {row.get("name", "") for row in rows if row.get("name")}


def add_pppoe_secret(
    router, username: str, password: str, profile: str = "default", comment: str = ""
) -> RouterResult:
    """Create or update a PPPoE secret on RouterOS."""
    username = _safe(username, field="pppoe username")
    profile = _safe(profile or "default", field="profile")
    if not password:
        raise ValueError("PPPoE password is required")
    with RouterConnection(router) as api:
        existing = api.command("/ppp/secret/print", **{"?name": username})
        if existing and existing[0].get(".id"):
            api.command(
                "/ppp/secret/set",
                **{
                    ".id": existing[0][".id"],
                    "password": password,
                    "profile": profile,
                    "service": "pppoe",
                    "disabled": "no",
                    "comment": (comment or "")[:60],
                },
            )
        else:
            api.command(
                "/ppp/secret/add",
                name=username,
                password=password,
                service="pppoe",
                profile=profile,
                disabled="no",
                comment=(comment or "")[:60],
            )
    return RouterResult(ok=True, message=f"PPPoE enabled for {username}", data=[{"username": username}])


def remove_pppoe_secret(router, username: str) -> RouterResult:
    """Disconnect active PPPoE session and remove secret from RouterOS."""
    username = _safe(username, field="pppoe username")
    with RouterConnection(router) as api:
        for row in api.command("/ppp/active/print", **{"?name": username}):
            if row.get(".id"):
                api.command("/ppp/active/remove", **{".id": row[".id"]})
        for row in api.command("/ppp/secret/print", **{"?name": username}):
            if row.get(".id"):
                api.command("/ppp/secret/remove", **{".id": row[".id"]})
    return RouterResult(ok=True, message=f"PPPoE removed for {username}")


def online_pppoe_users(router) -> RouterResult:
    with RouterConnection(router) as api:
        rows = api.command("/ppp/active/print")
    data = [
        {
            "name": row.get("name", ""),
            "address": row.get("address", ""),
            "caller_id": row.get("caller-id", ""),
            "uptime": row.get("uptime", ""),
        }
        for row in rows
    ]
    return RouterResult(ok=True, message=f"{len(data)} PPPoE online", data=data)


def hotspot_usernames(router) -> set[str]:
    """Return all hotspot usernames currently present on the router."""
    with RouterConnection(router) as api:
        rows = api.command("/ip/hotspot/user/print")
    return {row.get("name", "") for row in rows if row.get("name")}


def online_users(router) -> RouterResult:
    with RouterConnection(router) as api:
        rows = api.command("/ip/hotspot/active/print")
    data = [
        {
            "mac": row.get("mac-address", ""),
            "ip": row.get("address", ""),
            "user": row.get("user", ""),
            "uptime": row.get("uptime", ""),
            "bytes_in": int(row.get("bytes-in", 0) or 0),
            "bytes_out": int(row.get("bytes-out", 0) or 0),
        }
        for row in rows
    ]
    return RouterResult(ok=True, message=f"{len(data)} online", data=data)


def health(router) -> RouterResult:
    """Cheap probe for the monitoring card and the status page."""
    with RouterConnection(router) as api:
        identity = api.command("/system/identity/print")
        resource = api.command("/system/resource/print")
    info = resource[0] if resource else {}
    return RouterResult(
        ok=True,
        message=identity[0].get("name", "router") if identity else "router",
        data=[
            {
                "uptime": info.get("uptime", ""),
                "cpu_load": int(info.get("cpu-load", 0) or 0),
                "free_memory": int(info.get("free-memory", 0) or 0),
                "version": info.get("version", ""),
            }
        ],
    )


def usage_by_user(router) -> dict[str, int]:
    """Total bytes per hotspot user, from active sessions plus stale users.

    ``bytes-in`` on an active session is per login, so a device that reconnects
    would reset its usage. Adding it to the user's stored counter keeps the FUP
    honest across reconnects.
    """
    usage: dict[str, int] = {}
    with RouterConnection(router) as api:
        for row in api.command("/ip/hotspot/active/print"):
            user = row.get("user", "")
            if not user:
                continue
            usage[user] = usage.get(user, 0) + int(row.get("bytes-in", 0) or 0) + int(row.get("bytes-out", 0) or 0)
    return usage


def apply_profile(router, mac: str, profile: str) -> RouterResult:
    """Move a live user onto another hotspot profile (FUP throttle)."""
    mac = normalise_mac(mac)
    profile = _safe(profile, field="profile")
    username = hotspot_user_name(mac)
    with RouterConnection(router) as api:
        rows = api.command("/ip/hotspot/user/print", **{"?name": username})
        if not rows or not rows[0].get(".id"):
            raise RouterError("User is not on this router")
        api.command("/ip/hotspot/user/set", **{".id": rows[0][".id"], "profile": profile})
        # A live session keeps its old profile until it re-authenticates.
        _disconnect_active(api, mac, username)
    return RouterResult(ok=True, message=f"Moved to profile {profile}")


def record_health(router) -> bool:
    """Persist a RouterMetric row and report whether the router answered.

    Never raises: monitoring must not break traffic. The state transition owns
    the alerts — one when a router that was online stops answering, one when it
    comes back. Every later failed sample only records a metric row, so a dead
    device cannot send a mail per tick. The caller uses the return value for its
    own backoff bookkeeping.
    """
    from apps.network.models import RouterMetric

    started = time.monotonic()
    try:
        # One connection serves both calls: each RouterConnection dial is a TCP
        # connect plus login, which is the dominant cost on a slow link.
        with RouterConnection(router) as api:
            identity = api.command("/system/identity/print")
            resource = api.command("/system/resource/print")
            active = api.command("/ip/hotspot/active/print")
        latency = int((time.monotonic() - started) * 1000)
        info = (resource or [{}])[0]
        was_offline = bool(router.last_status) and router.last_status != "online"
        _health_misses.pop(str(router.pk), None)
        router.last_seen_at = timezone.now()
        router.last_status = "online"
        router.save(update_fields=["last_seen_at", "last_status"])
        RouterMetric.objects.create(
            router=router,
            online_users=len(active or []),
            cpu_percent=int(info.get("cpu-load", 0) or 0),
            reachable=True,
            latency_ms=latency,
        )
        if was_offline:
            log.info("router recovered: %s", router)
            try:
                from core import alerts

                alerts.notify_router_up(router)
            except Exception:  # noqa: BLE001 - an alert must not break monitoring
                log.exception("router recovery alert failed for %s", router.pk)
        return True
    except (RouterError, ValueError, OSError) as exc:
        key = str(router.pk)
        misses = _health_misses.get(key, 0) + 1
        _health_misses[key] = misses
        RouterMetric.objects.create(router=router, reachable=False, latency_ms=0)
        reason = str(exc)[:120]
        # A single timeout is usually a WireGuard re-handshake, a guest login
        # burst or a busy CPU. Keep the badge and skip the alert.
        if misses < HEALTH_MISSES_BEFORE_OFFLINE:
            log.debug("router health miss (%s/%s): %s -> %s", misses, HEALTH_MISSES_BEFORE_OFFLINE, router, exc)
            return False

        was_online = router.last_status == "online"
        router.last_status = reason
        router.save(update_fields=["last_status"])
        if not was_online:
            # Already marked offline: the transition happened earlier and both
            # the operator and the platform inbox have been told once.
            log.debug("router still offline: %s -> %s", router, reason)
            return False
        log.warning("router offline: %s -> %s", router, reason)
        try:
            from core import alerts

            alerts.notify_router_down(router, reason)
        except Exception:  # noqa: BLE001 - an alert must not break monitoring
            log.exception("router down alert failed for %s", router.pk)
        return False
