"""Una sola istanza dell'agente alla volta.

Due agenti accesi insieme si contendono il bot Telegram (errore "Conflict" a ripetizione) e
scrivono nello stesso registro. All'avvio si prende un lock esclusivo su un file: il sistema
operativo lo rilascia da solo quando il processo termina, anche se si chiude la finestra.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def default_path() -> Path:
    """Un lock per utente, non per cartella: copre anche due copie del programma in cartelle diverse."""
    base = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
    root = Path(base) if base else Path.home() / ".cache"
    return root / "agente-trading" / "agente.lock"


class AlreadyRunning(RuntimeError):
    pass


class InstanceLock:
    def __init__(self, path: Path | None = None):
        self.path = path or default_path()
        self._fh = None

    def acquire(self) -> InstanceLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")  # noqa: SIM115 - resta aperto finche il processo vive
        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise AlreadyRunning(
                "l'agente e gia acceso in un'altra finestra (anche da un'altra cartella). Chiudi "
                "questa finestra e usa quella gia aperta, oppure chiudile tutte e riavvia avvia.bat "
                "una volta sola"
            ) from exc
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        return self

    def release(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
