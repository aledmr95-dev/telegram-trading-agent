"""Il PC non va in sospensione da solo mentre l'agente e acceso (solo Windows).

Con la sospensione automatica di Windows l'agente si ferma: niente dati, niente decisioni alle 00:05,
e al risveglio una connessione morta da riaprire. Finche il programma gira chiede a Windows di non
sospendere il sistema per inattivita (SetThreadExecutionState); lo schermo puo spegnersi lo stesso.
Chiudendo l'agente la richiesta decade da sola. Non impedisce la sospensione chiesta a mano o la
chiusura del coperchio di un portatile, e non cambia nessuna impostazione del PC.
"""

from __future__ import annotations

import logging
import sys

log = logging.getLogger(__name__)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _call(flags: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except Exception:  # noqa: BLE001 - senza la richiesta l'agente gira lo stesso
        log.warning("non riesco a chiedere a Windows di restare sveglio", exc_info=True)
        return False


def hold() -> bool:
    """Chiede di non sospendere il PC per inattivita; True se Windows l'ha accettato."""
    ok = _call(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    if ok:
        log.info("PC tenuto sveglio mentre l'agente e acceso (lo schermo puo spegnersi)")
    return ok


def release() -> None:
    _call(ES_CONTINUOUS)
