"""Password della dashboard, sessioni e freno ai tentativi sbagliati.

La password non viene mai salvata: nel file c'e solo un hash PBKDF2-SHA256 con sale casuale.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from getpass import getpass
from pathlib import Path

DEFAULT_PATH = Path("secrets") / "dashboard.json"
ITERATIONS = 600_000
MIN_LENGTH = 8
SESSION_TTL = timedelta(days=30)
MAX_FAILURES = 5
LOCKOUT = timedelta(minutes=5)


class AuthError(RuntimeError):
    pass


def hash_password(password: str, salt: bytes | None = None, iterations: int = ITERATIONS) -> dict:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return {"algo": "pbkdf2_sha256", "iterations": iterations, "salt": salt.hex(), "hash": digest.hex()}


def verify_password(password: str, record: dict) -> bool:
    try:
        salt = bytes.fromhex(record["salt"])
        expected = bytes.fromhex(record["hash"])
        iterations = int(record["iterations"])
    except (KeyError, ValueError, TypeError):
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return hmac.compare_digest(digest, expected)


def check_new_password(password: str) -> str:
    password = "".join(ch for ch in password if ch.isprintable()).strip()
    if len(password) < MIN_LENGTH:
        raise AuthError(f"la password deve avere almeno {MIN_LENGTH} caratteri")
    return password


def save_record(record: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record))
    tmp.replace(path)


def get_password_record(
    path: Path = DEFAULT_PATH,
    env: dict | None = None,
    ask_secret: Callable[[str], str] = getpass,
    interactive: bool | None = None,
    iterations: int = ITERATIONS,
) -> dict | None:
    """Ordine: variabile DASHBOARD_PASSWORD, poi file, poi domanda al primo avvio.

    Restituisce None se non c'e modo di avere una password: la dashboard resta spenta.
    """
    env = os.environ if env is None else env
    if env.get("DASHBOARD_PASSWORD"):
        return hash_password(check_new_password(env["DASHBOARD_PASSWORD"]), iterations=iterations)
    if path.exists():
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise AuthError(f"file della password illeggibile: cancella {path} e riavvia") from exc
        if not {"salt", "hash", "iterations"} <= set(record):
            raise AuthError(f"file della password non valido: cancella {path} e riavvia")
        return record
    if interactive is None:
        interactive = sys.stdin is not None and sys.stdin.isatty()
    if not interactive:
        return None
    print("\nDashboard: scegli una password (almeno 8 caratteri). Serve per aprirla dal browser,")
    print("anche dal telefono connesso al Wi-Fi di casa. Non viene mostrata mentre scrivi.\n")
    for _ in range(3):
        try:
            first = check_new_password(ask_secret("Password della dashboard: "))
        except AuthError as exc:
            print(f"  {exc}. Riprova.\n")
            continue
        again = "".join(ch for ch in ask_secret("Ripetila: ") if ch.isprintable()).strip()
        if again != first:
            print("  Le due password non coincidono. Riprova.\n")
            continue
        record = hash_password(first, iterations=iterations)
        save_record(record, path)
        print("Password salvata (solo in forma cifrata). Per cambiarla cancella", path, "e riavvia.\n")
        return record
    raise AuthError("troppi tentativi non validi")


@dataclass
class Sessions:
    """Sessioni in memoria (si perdono al riavvio) e blocco dopo troppi errori per indirizzo."""

    record: dict
    clock: Callable[[], datetime]
    _sessions: dict[str, datetime] = field(default_factory=dict)
    _failures: dict[str, tuple[int, datetime]] = field(default_factory=dict)

    def locked(self, ip: str) -> bool:
        count, since = self._failures.get(ip, (0, self.clock()))
        if count < MAX_FAILURES:
            return False
        if self.clock() - since >= LOCKOUT:
            del self._failures[ip]
            return False
        return True

    def login(self, ip: str, password: str) -> str | None:
        if self.locked(ip):
            return None
        if not verify_password(password, self.record):
            count, _ = self._failures.get(ip, (0, self.clock()))
            self._failures[ip] = (count + 1, self.clock())
            return None
        self._failures.pop(ip, None)
        token = secrets.token_urlsafe(32)
        self._sessions[token] = self.clock() + SESSION_TTL
        return token

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        exp = self._sessions.get(token)
        if exp is None:
            return False
        if exp < self.clock():
            del self._sessions[token]
            return False
        return True

    def logout(self, token: str | None) -> None:
        if token:
            self._sessions.pop(token, None)
