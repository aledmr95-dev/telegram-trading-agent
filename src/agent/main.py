"""Avvio dell'agente: python -m agent.main [percorso config]."""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

from . import logsafe
from .config import ConfigError, load_config
from .engine import Engine
from .events import EventStore

log = logging.getLogger("agent")


def make_source(exchange: str, pairs: list[str]):
    if exchange == "binance":
        from .data.binance_live import BinanceLiveSource

        return BinanceLiveSource(pairs)
    raise SystemExit(f"Exchange non supportato: {exchange}. Serve un adattatore in agent/data/.")


def build_strategies(cfg):
    from .strategies.flow_divergence import FlowDivergence
    from .strategies.funding_squeeze import FundingSqueeze
    from .strategies.trend_basket import TrendBasket

    available = {"trend_basket": TrendBasket, "funding_squeeze": FundingSqueeze,
                 "flow_divergence": FlowDivergence}
    out = []
    for name, sc in cfg.strategies.items():
        cls = available.get(name)
        if cls is None:
            log.info("Strategia %s non ancora implementata: budget tenuto in cassa", name)
            continue
        out.append(cls(sc.symbols))
    return out


async def amain(config_path: Path) -> None:
    cfg = load_config(config_path)
    from .secrets_store import SecretsError, get_secrets

    try:
        secrets = get_secrets()
    except SecretsError as exc:
        raise SystemExit(f"Segreti Telegram: {exc}") from exc
    token, owner_id = secrets.token, secrets.owner_id
    logsafe.install([token])

    from .telegram.bot import TelegramBot
    from .telegram.panel import ControlPanel

    Path("data").mkdir(exist_ok=True)
    store = EventStore(Path("data") / "events.sqlite3")
    ok, broken = store.verify()
    if not ok:
        raise SystemExit(f"Registro eventi alterato all'evento {broken}: avvio bloccato.")

    pairs = sorted({p for s in cfg.strategies.values() for p in s.symbols})
    bot = TelegramBot(token, owner_id)
    engine = Engine(cfg, store, pairs, strategies=build_strategies(cfg), notify=bot.notify)
    panel = ControlPanel(engine, owner_id)

    await bot.notify(f"Agente avviato (capitale virtuale, dati {cfg.exchange} {cfg.quote}). /start per il menu.")
    try:
        await asyncio.gather(engine.run(make_source(cfg.exchange, pairs)), bot.run(panel))
    finally:
        store.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Le librerie di rete registrano ogni richiesta a livello INFO: troppo rumore.
    for noisy in ("httpx", "httpcore", "websockets", "aiogram.event"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "config/config.toml")
    try:
        asyncio.run(amain(path))
    except ConfigError as exc:
        raise SystemExit(f"Configurazione non valida: {exc}") from exc
    except KeyboardInterrupt:
        log.info("Arresto richiesto da tastiera")


if __name__ == "__main__":
    main()
