from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

try:
    import bcrypt  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    bcrypt = None  # type: ignore[assignment]


@dataclass
class AuthAccount:
    email: str
    name: str
    password_hash: str
    is_admin: bool = False
    source: str = "bookstack"

    def to_dict(self) -> dict[str, Any]:
        return {
            "email": self.email.strip().lower(),
            "name": self.name.strip(),
            "password_hash": self.password_hash.strip(),
            "is_admin": bool(self.is_admin),
            "source": self.source.strip() or "bookstack",
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuthAccount:
        return cls(
            email=str(data.get("email", "")).strip().lower(),
            name=str(data.get("name", "")).strip(),
            password_hash=str(data.get("password_hash", "")).strip(),
            is_admin=bool(data.get("is_admin", False)),
            source=str(data.get("source", "bookstack")).strip() or "bookstack",
        )


def verify_bcrypt_password(password: str, stored_hash: str) -> bool:
    """Verify plaintext password against bcrypt ($2y$, $2a$, or $2b$) hash."""
    if not password or not stored_hash:
        return False
    h = stored_hash.strip()
    if not (h.startswith("$2y$") or h.startswith("$2a$") or h.startswith("$2b$")):
        return False
    if bcrypt is None:
        raise RuntimeError("Knihovna 'bcrypt' není nainstalována. Spusťte: pip install bcrypt")
    # Python's bcrypt expects $2b$ prefix; PHP/Laravel/BookStack uses $2y$ (algorithmically identical)
    normalized = "$2b$" + h[4:] if (h.startswith("$2y$") or h.startswith("$2a$")) else h
    try:
        return bool(bcrypt.checkpw(password.encode("utf-8"), normalized.encode("utf-8")))
    except (ValueError, TypeError):
        return False


def parse_bookstack_tsv(tsv_text: str) -> list[AuthAccount]:
    """Parse TSV lines: <email>\\t<name>\\t<password_hash>\\t<is_admin>."""
    accounts: list[AuthAccount] = []
    for raw_line in tsv_text.splitlines():
        line = raw_line.strip("\r\n")
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        email = parts[0].strip().lower()
        if email in ("email", "user_email") or "@" not in email:
            continue
        name = parts[1].strip() or email.split("@", 1)[0]
        pw_hash = parts[2].strip()
        if not (pw_hash.startswith("$2y$") or pw_hash.startswith("$2a$") or pw_hash.startswith("$2b$")):
            continue
        is_admin = False
        if len(parts) >= 4:
            flag = parts[3].strip().lower()
            is_admin = flag in ("1", "true", "yes", "admin")
        accounts.append(
            AuthAccount(
                email=email,
                name=name,
                password_hash=pw_hash,
                is_admin=is_admin,
                source="bookstack",
            )
        )
    return accounts


class WebAuthStore:
    """Atomic JSON store for imported BookStack / local bcrypt web-login accounts."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load_raw(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        if isinstance(data, dict) and isinstance(data.get("accounts"), list):
            return [x for x in data["accounts"] if isinstance(x, dict)]
        return []

    def _save_raw(self, records: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(json.dumps({"accounts": records}, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def list_accounts(self) -> list[AuthAccount]:
        accounts: list[AuthAccount] = []
        for item in self._load_raw():
            acc = AuthAccount.from_dict(item)
            if acc.email and acc.password_hash:
                accounts.append(acc)
        return accounts

    def has_accounts(self) -> bool:
        return bool(self.list_accounts())

    def import_accounts(self, incoming: list[AuthAccount]) -> int:
        existing: dict[str, AuthAccount] = {acc.email: acc for acc in self.list_accounts()}
        count = 0
        for acc in incoming:
            key = acc.email.strip().lower()
            if not key or not acc.password_hash:
                continue
            existing[key] = AuthAccount(
                email=key,
                name=acc.name.strip() or key.split("@", 1)[0],
                password_hash=acc.password_hash.strip(),
                is_admin=bool(acc.is_admin),
                source=acc.source or "bookstack",
            )
            count += 1
        ordered = [existing[k].to_dict() for k in sorted(existing)]
        self._save_raw(ordered)
        return count

    def authenticate(self, identifier: str, password: str) -> AuthAccount | None:
        ident = identifier.strip().lower()
        if not ident or not password:
            return None
        for acc in self.list_accounts():
            if acc.email.lower() == ident or acc.name.lower() == ident:
                if verify_bcrypt_password(password, acc.password_hash):
                    return acc
        return None


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def parse_cookie_header(cookie_header: str, name: str = "dochazka_session") -> str:
    if not cookie_header:
        return ""
    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:  # noqa: BLE001
        return ""
    morsel = jar.get(name)
    return morsel.value if morsel else ""


class SessionManager:
    """Stateless HMAC-SHA256 signed session tokens for cookies."""

    def __init__(self, secret: str, ttl_seconds: int = 7 * 86400) -> None:
        if not secret:
            raise ValueError("SessionManager requires a non-empty secret.")
        self._secret = secret.encode("utf-8")
        self.ttl_seconds = max(300, int(ttl_seconds))

    def create_token(self, account: AuthAccount) -> str:
        payload = {
            "email": account.email,
            "name": account.name,
            "is_admin": bool(account.is_admin),
            "exp": int(time.time()) + self.ttl_seconds,
        }
        payload_b64 = _b64u_encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        sig = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        return f"{payload_b64}.{_b64u_encode(sig)}"

    def verify_token(self, token: str) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        payload_b64, sig_b64 = token.split(".", 1)
        if not payload_b64 or not sig_b64:
            return None
        expected = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        expected_b64 = _b64u_encode(expected)
        if not hmac.compare_digest(sig_b64, expected_b64):
            return None
        try:
            payload = json.loads(_b64u_decode(payload_b64).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        exp = int(payload.get("exp") or 0)
        if exp <= int(time.time()):
            return None
        return payload
