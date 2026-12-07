"""Token Telegram e ID del proprietario, salvati cifrati sul PC.

Su Windows i segreti sono cifrati con DPAPI (CurrentUser): il file si apre solo con lo stesso
utente Windows sullo stesso PC, quindi copiarlo altrove non serve a nulla. Altrove, o se si
preferisce, valgono le variabili d'ambiente TELEGRAM_TOKEN e TELEGRAM_OWNER_ID.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from getpass import getpass
from pathlib import Path

DEFAULT_PATH = Path("secrets") / "telegram.bin"
TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,}$")


class SecretsError(RuntimeError):
    pass


@dataclass(frozen=True)
class TelegramSecrets:
    token: str
    owner_id: int


# --- DPAPI (solo Windows) --------------------------------------------------------------

def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    src = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    dst = Blob()
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(dst))  # 0x1 = UI_FORBIDDEN
    if not ok:
        raise SecretsError("DPAPI: impossibile cifrare o decifrare i segreti con questo utente Windows")
    try:
        return ctypes.string_at(dst.pbData, dst.cbData)
    finally:
        kernel32.LocalFree(dst.pbData)


def dpapi_protect(data: bytes) -> bytes:
    return _dpapi(data, True)


def dpapi_unprotect(data: bytes) -> bytes:
    return _dpapi(data, False)


# --- validazione e archivio -----------------------------------------------------------

def validate(token: str, owner_id: str | int) -> TelegramSecrets:
    # Toglie spazi e caratteri invisibili (Ctrl+V nella console di Windows ne inserisce uno).
    token = "".join(ch for ch in str(token) if ch.isprintable()).strip()
    if not TOKEN_RE.match(token):
        raise SecretsError("token non valido: deve avere la forma 123456789:ABC... come lo da @BotFather. "
                           "Per incollare usa il tasto destro del mouse, non Ctrl+V")
    try:
        oid = int(str(owner_id).strip())
    except ValueError as exc:
        raise SecretsError("ID non valido: deve essere un numero, come lo da @userinfobot") from exc
    if oid <= 0:
        raise SecretsError("ID non valido: deve essere un numero positivo")
    return TelegramSecrets(token, oid)


def save(s: TelegramSecrets, path: Path, protect: Callable[[bytes], bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = protect(json.dumps({"token": s.token, "owner_id": s.owner_id}).encode())
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(blob)
    tmp.replace(path)


def load(path: Path, unprotect: Callable[[bytes], bytes]) -> TelegramSecrets:
    try:
        data = json.loads(unprotect(path.read_bytes()).decode())
    except SecretsError:
        raise
    except Exception as exc:
        raise SecretsError(f"file dei segreti illeggibile: cancella {path} e riavvia") from exc
    return validate(data["token"], data["owner_id"])


def get_secrets(
    path: Path = DEFAULT_PATH,
    env: dict | None = None,
    ask: Callable[[str], str] = input,
    ask_secret: Callable[[str], str] = getpass,
    protect: Callable[[bytes], bytes] | None = None,
    unprotect: Callable[[bytes], bytes] | None = None,
    interactive: bool | None = None,
) -> TelegramSecrets:
    """Ordine: variabili d'ambiente, poi file cifrato, poi domanda (solo la prima volta)."""
    env = os.environ if env is None else env
    if env.get("TELEGRAM_TOKEN") and env.get("TELEGRAM_OWNER_ID"):
        return validate(env["TELEGRAM_TOKEN"], env["TELEGRAM_OWNER_ID"])

    on_windows = sys.platform == "win32"
    protect = protect or (dpapi_protect if on_windows else None)
    unprotect = unprotect or (dpapi_unprotect if on_windows else None)
    if protect is None or unprotect is None:
        raise SecretsError("imposta TELEGRAM_TOKEN e TELEGRAM_OWNER_ID (il file cifrato e solo per Windows)")

    if path.exists():
        return load(path, unprotect)

    if interactive is None:
        interactive = sys.stdin is not None and sys.stdin.isatty()
    if not interactive:
        raise SecretsError("segreti mancanti: avvia avvia.bat con doppio clic per inserirli")

    print("\nPrimo avvio: servono il token del bot e il tuo ID Telegram.")
    print("Vengono salvati cifrati in", path, "e leggibili solo dal tuo utente Windows.\n")
    for _ in range(3):
        try:
            token = ask_secret("Token del bot (da @BotFather, incolla col tasto destro, non viene mostrato): ")
            owner = ask("Il tuo ID numerico (da @userinfobot): ")
            s = validate(token, owner)
        except SecretsError as exc:
            print(f"  {exc}. Riprova.\n")
            continue
        save(s, path, protect)
        print("Salvati. Per cambiarli in futuro cancella", path, "e riavvia.\n")
        return s
    raise SecretsError("troppi tentativi non validi")
