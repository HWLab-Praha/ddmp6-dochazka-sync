from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def normalize_match_key(text: str) -> str:
    """Lowercase, trim, and strip diacritics for stable BookStack <-> WireGuard matching."""
    decomposed = unicodedata.normalize("NFKD", (text or "").strip().lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def sanitize_tunnel_name(raw: str, default: str = "work-vpn") -> str:
    """Sanitize a WireGuard tunnel/service name to [A-Za-z0-9_-], max 32 chars."""
    decomposed = unicodedata.normalize("NFKD", (raw or "").strip())
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", ascii_only).strip("-_")
    if not cleaned:
        cleaned = default
    return cleaned[:32]


@dataclass(frozen=True)
class WireGuardProfile:
    client_id: str
    name: str
    email: str
    address: str
    enabled: bool
    conf_text: str
    tunnel_name: str = "work-vpn"

    def to_dict(self) -> dict[str, Any]:
        return {
            "client_id": self.client_id,
            "name": self.name,
            "email": self.email.strip().lower(),
            "address": self.address,
            "enabled": bool(self.enabled),
            "tunnel_name": sanitize_tunnel_name(self.tunnel_name),
            "conf_text": self.conf_text,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WireGuardProfile:
        return cls(
            client_id=str(data.get("client_id", "")).strip(),
            name=str(data.get("name", "")).strip(),
            email=str(data.get("email", "")).strip().lower(),
            address=str(data.get("address", "")).strip(),
            enabled=bool(data.get("enabled", True)),
            conf_text=str(data.get("conf_text", "")),
            tunnel_name=sanitize_tunnel_name(str(data.get("tunnel_name", "work-vpn"))),
        )


class WireGuardStore:
    """Private JSON store mapping BookStack users to their personal WireGuard configs (chmod 0600)."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def list_profiles(self) -> list[WireGuardProfile]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        items = raw.get("profiles") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return []
        profiles: list[WireGuardProfile] = []
        for item in items:
            if isinstance(item, dict) and str(item.get("conf_text", "")).strip():
                profiles.append(WireGuardProfile.from_dict(item))
        return profiles

    def has_profiles(self) -> bool:
        return bool(self.list_profiles())

    def find_for_user(
        self,
        *,
        email: str = "",
        display_name: str = "",
        user_id: str = "",
    ) -> WireGuardProfile | None:
        profiles = self.list_profiles()
        if not profiles:
            return None

        email_norm = (email or "").strip().lower()
        if email_norm:
            for p in profiles:
                if p.email and p.email.lower() == email_norm:
                    return p

        candidates: list[str] = []
        for raw in (display_name, user_id):
            key = normalize_match_key(raw)
            if key:
                candidates.append(key)
                first = key.split()[0]
                if first and first not in candidates:
                    candidates.append(first)
        if email_norm and "@" in email_norm:
            local = normalize_match_key(email_norm.split("@", 1)[0])
            if local:
                candidates.append(local)
                for part in re.split(r"[._-]+", local):
                    if part and part not in candidates:
                        candidates.append(part)

        for cand in candidates:
            for p in profiles:
                if email_norm and p.email and p.email.lower() != email_norm:
                    continue
                if normalize_match_key(p.name) == cand:
                    return p
        return None

    def save_profiles(self, profiles: list[WireGuardProfile]) -> int:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"profiles": [p.to_dict() for p in profiles]}
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        return len(profiles)


def _normalize_peer_ip(address: str) -> str:
    return (address or "").strip().split("/", 1)[0].strip()


@dataclass(frozen=True)
class WireGuardPeerStatus:
    address: str
    latest_handshake: int
    transfer_rx: int
    transfer_tx: int
    has_connected: bool
    connected_now: bool
    last_seen_at: str


class WireGuardStatusStore:
    """Reader for non-secret WireGuard runtime status exported by sync-wireguard-status.sh."""

    def __init__(self, path: Path, active_window_seconds: int = 180) -> None:
        self.path = path
        self.active_window_seconds = max(1, int(active_window_seconds))

    def _load_raw(self) -> dict[str, Any] | None:
        if not self.path.is_file():
            return None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return raw if isinstance(raw, dict) else None

    def is_available(self) -> bool:
        raw = self._load_raw()
        return bool(raw is not None and isinstance(raw.get("peers"), dict))

    def get_all(self, now_ts: int | None = None) -> dict[str, WireGuardPeerStatus]:
        raw = self._load_raw()
        if raw is None or not isinstance(raw.get("peers"), dict):
            return {}
        now = int(time.time()) if now_ts is None else int(now_ts)
        raw_win = raw.get("active_window_seconds")
        try:
            window = int(raw_win) if raw_win is not None and int(raw_win) > 0 else self.active_window_seconds
        except (TypeError, ValueError):
            window = self.active_window_seconds

        result: dict[str, WireGuardPeerStatus] = {}
        for raw_ip, item in raw["peers"].items():
            if not isinstance(item, dict):
                continue
            ip = _normalize_peer_ip(str(raw_ip))
            if not ip:
                continue
            try:
                latest_hs = max(0, int(item.get("latest_handshake") or 0))
            except (TypeError, ValueError):
                latest_hs = 0
            try:
                rx = max(0, int(item.get("transfer_rx") or 0))
            except (TypeError, ValueError):
                rx = 0
            try:
                tx = max(0, int(item.get("transfer_tx") or 0))
            except (TypeError, ValueError):
                tx = 0
            has_connected = bool(item.get("has_connected") or latest_hs > 0 or rx > 0 or tx > 0)
            connected_now = bool(latest_hs > 0 and (now - latest_hs) <= window)
            last_seen = str(item.get("last_seen_at") or "").strip()
            if not last_seen and latest_hs > 0:
                last_seen = datetime.fromtimestamp(latest_hs, tz=timezone.utc).replace(microsecond=0).isoformat()
            result[ip] = WireGuardPeerStatus(
                address=ip,
                latest_handshake=latest_hs,
                transfer_rx=rx,
                transfer_tx=tx,
                has_connected=has_connected,
                connected_now=connected_now,
                last_seen_at=last_seen,
            )
        return result

    def get_for_address(self, address: str, now_ts: int | None = None) -> WireGuardPeerStatus | None:
        ip = _normalize_peer_ip(address)
        if not ip:
            return None
        return self.get_all(now_ts=now_ts).get(ip)
