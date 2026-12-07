"""Filtro dei log che oscura token e segreti, anche dentro gli URL dell'API Telegram."""

from __future__ import annotations

import logging
import re

_TG_TOKEN = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b")


class RedactSecrets(logging.Filter):
    def __init__(self, secrets: list[str]):
        super().__init__()
        self._secrets = [s for s in secrets if s and len(s) >= 6]

    def _clean(self, text: str) -> str:
        for s in self._secrets:
            text = text.replace(s, "***")
        return _TG_TOKEN.sub("***", text)

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        record.msg = self._clean(message)
        record.args = None
        if record.exc_text:
            record.exc_text = self._clean(record.exc_text)
        return True


def install(secrets: list[str]) -> None:
    """Applica il filtro a tutti gli handler del logger radice."""
    f = RedactSecrets(secrets)
    root = logging.getLogger()
    for h in root.handlers:
        h.addFilter(f)
