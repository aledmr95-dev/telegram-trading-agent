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


# Strategie spente (decisione dell'8/12/2026): restano nel codice ma non aprono piu nulla, anche se
# config.toml le elenca ancora. Dal vivo girano "solo uscite": una posizione gia aperta tiene stop, target
# e le uscite della sua strategia (scadenze, funding), anche nel ripasso a PC spento. Nel backtest non si
# costruiscono (non hanno posizioni). Per riaccenderle in un backtest: retired=frozenset().
# Dal 9/12/2026 anche la vecchia A (trend_basket, A-v1): C1-v1 va su carta da solo, come e stato provato.
RETIRED = frozenset({"funding_squeeze", "flow_divergence", "trend_basket"})

# Candidati congelati nel registro prove: girano solo nei backtest finche non superano sviluppo e mesi
# tenuti da parte. Dal vivo partono solo se promossi qui (nome e versione), anche se config.toml li elenca.
CANDIDATES = frozenset({"trend_cassa", "trend_basket_v2", "paniere_rotture"})
# C1-v1: soglie di sviluppo (corsa 2, 8/12/2026) e mesi tenuti da parte (verdetto finale, 9/12/2026) superati.
# C3-v1: soglie di sviluppo superate (backtest del 15/12/2026, 8 controlli su 8); l'esame e su carta, almeno
# 3 mesi, con la regola scritta prima nel registro prove ([esame_carta_c3]).
# Su carta: capitale solo virtuale, nessun ordine reale.
PROMOTED: frozenset[tuple[str, str]] = frozenset({("trend_cassa", "C1-v1"), ("paniere_rotture", "C3-v1")})


async def _guarded(name: str, coro) -> None:
    """Un compito accessorio (l'ombra) che fallisce si ferma da solo: non porta giu motore e Telegram."""
    try:
        await coro
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("%s fermata per un errore: l'agente continua", name)


def orphan_holdings(engine) -> list[str]:
    """Posizioni riprese dal registro che nessuna strategia in configurazione segue (strategia tolta, o la
    coppia tolta dalle sue monete, o la coppia senza dati sottoscritti): Codex PR 22 H5."""
    out = []
    for strategy, symbol in sorted(engine.portfolio.positions):
        followed = any(s.name == strategy and (getattr(s, "rotating", False) or symbol in getattr(s, "symbols", ()))
                       for s in engine.strategies)
        if not followed or symbol not in engine.state.markets:
            out.append(f"{strategy} su {symbol}")
    return out


def build_strategies(cfg, retired: frozenset[str] = RETIRED, live: bool = False):
    """Strategie dalla configurazione. `live`: spente in modalita solo uscite, candidati solo se promossi.

    I candidati girano sempre sul loro universo registrato: un paniere diverso e un'altra prova."""
    from .strategies.flow_divergence import FlowDivergence
    from .strategies.funding_squeeze import FundingSqueeze
    from .strategies.breakout_basket import BreakoutBasket
    from .strategies.trend_basket import TrendBasket
    from .strategies.trend_basket_v2 import TrendBasketV2
    from .strategies.trend_cash import TrendCash

    available = {"trend_basket": TrendBasket, "funding_squeeze": FundingSqueeze,
                 "flow_divergence": FlowDivergence, "trend_cassa": TrendCash,
                 "trend_basket_v2": TrendBasketV2, "paniere_rotture": BreakoutBasket}
    out = []
    for name, sc in cfg.strategies.items():
        cls = available.get(name)
        if cls is None:
            log.info("Strategia %s non ancora implementata: budget tenuto in cassa", name)
            continue
        if name in retired and not live:
            log.info("Strategia %s spenta: budget tenuto in cassa", name)
            continue
        universe = getattr(cls, "universe", None)
        if isinstance(universe, str):  # paniere a rotazione (C3): le monete le sceglie la strategia ogni giorno
            if not sc.rotating:
                raise ConfigError(f"{name}: serve paniere = true (monete scelte ogni giorno), senza symbols")
        elif sc.rotating:
            raise ConfigError(f"{name}: paniere = true vale solo per le strategie a paniere (paniere_rotture)")
        elif universe is not None and sorted(sc.symbols) != sorted(universe):
            raise ConfigError(f"{name}: le monete devono essere quelle registrate ({', '.join(universe)}), "
                              f"non {', '.join(sc.symbols)}")
        if live and name in CANDIDATES and (name, cls.version) not in PROMOTED:
            log.info("Strategia %s %s: candidato non ancora promosso, budget tenuto in cassa", name, cls.version)
            continue
        if isinstance(universe, str):
            from .live_basket import LiveBasket

            strat = LiveBasket(cls(), quote=cfg.quote) if live else cls()
        else:
            strat = cls(sc.symbols)
        if name in retired:
            strat.exit_only = True  # il motore e il Risk Manager rifiutano ogni nuovo ingresso
            log.info("Strategia %s spenta: solo uscite delle posizioni gia aperte", name)
        out.append(strat)
    return out


async def amain(config_path: Path) -> None:
    cfg = load_config(config_path)
    from .instance_lock import AlreadyRunning, InstanceLock

    try:
        lock = InstanceLock().acquire()
    except AlreadyRunning as exc:
        raise SystemExit(f"\nAttenzione: {exc}.\n") from exc
    from . import keep_awake

    keep_awake.hold()
    try:
        await _run(cfg)
    finally:
        keep_awake.release()
        lock.release()


async def _run(cfg) -> None:
    from .secrets_store import SecretsError, get_secrets

    try:
        secrets = get_secrets()
    except SecretsError as exc:
        raise SystemExit(f"Segreti Telegram: {exc}") from exc
    token, owner_id = secrets.token, secrets.owner_id
    logsafe.install([token])
    password_record = _dashboard_password(cfg)

    from .telegram.bot import TelegramBot
    from .telegram.panel import ControlPanel

    Path("data").mkdir(exist_ok=True)
    try:
        store = EventStore(Path("data") / "events.sqlite3")
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc
    ok, broken = store.verify()
    if not ok:
        raise SystemExit(f"Registro eventi alterato o incompleto all'evento {broken}: avvio bloccato. "
                         "Se hai rimesso un backup vecchio, cancella data\\events.sqlite3.ancora.")

    pairs = sorted({p for s in cfg.strategies.values() for p in s.symbols})
    if not pairs:
        raise SystemExit("Nessuna moneta fissa in config.toml: serve almeno una strategia con symbols.")
    bot = TelegramBot(token, owner_id)
    try:
        strategies = build_strategies(cfg, live=True)
    except ConfigError as exc:
        raise SystemExit(f"Configurazione non valida: {exc}") from exc
    engine = Engine(cfg, store, pairs, strategies=strategies, notify=bot.notify)
    panel = ControlPanel(engine, owner_id)
    from .daily import DailySummary

    engine.daily = DailySummary(engine)  # ogni mattina dalle 8 (ora del PC): "sono vivo" con il riepilogo

    from .recovery import RecoveryError, restore

    try:
        resumed = restore(engine)
    except RecoveryError as exc:
        raise SystemExit(f"Ripresa dello stato impossibile: {exc}. Avvio bloccato.") from exc

    # Monete delle posizioni riprese (anche fuori da config.toml, per il paniere di C3): seguite da subito.
    await engine.follow()
    orphans = orphan_holdings(engine)
    if orphans:
        raise SystemExit("Posizioni aperte senza strategia o senza coppia in config.toml: "
                         f"{', '.join(orphans)}. Rimettile in config.toml (una strategia spenta fa solo le uscite) "
                         "e riavvia: altrimenti nessuno le chiuderebbe con le sue regole.")

    runner, links = await _start_dashboard(cfg, engine, password_record)
    await bot.notify(start_message(cfg, resumed, engine.clock(), links))
    end = {"kind": "normal"}
    try:
        source = make_source(cfg.exchange, sorted(engine.state.markets))
        if hasattr(source, "follow"):
            engine.follow_pairs = source.follow
        for strat in engine.strategies:
            if hasattr(strat, "fetcher"):
                strat.fetcher = source  # C3: candele giornaliere di tutte le coppie e date di quotazione
        tasks = [engine.run(source), bot.run(panel)]
        if hasattr(source, "tickers"):
            from .shadow import Shadow

            # Candidato 5 in ombra: registra setup e trade teorici, senza capitale (vedi shadow.py).
            tasks.append(_guarded("ombra", Shadow(engine, source.history, source.tickers, cfg.quote).run()))
        await asyncio.gather(*tasks)
    except asyncio.CancelledError:  # Ctrl+C: chiusura voluta
        raise
    except Exception as exc:
        end = {"kind": "error", "error": type(exc).__name__}
        log.exception("errore che ferma l'agente")
        try:
            await asyncio.wait_for(bot.notify(
                f"L'agente si e fermato per un errore ({type(exc).__name__}). Le posizioni restano nel "
                "registro: riavvialo con doppio clic su avvia.bat."), 10)
        except Exception:
            pass
        raise
    finally:
        try:
            engine.record("shutdown", end)  # il prossimo avvio dira come si era chiusa questa sessione
        except Exception:
            log.exception("arresto non registrato")
        if runner is not None:
            await runner.cleanup()
        store.close()


def _duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "meno di un minuto"
    if minutes < 120:
        return f"{minutes} minut{'o' if minutes == 1 else 'i'}"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} ore"
    return f"{hours // 24} giorni"


def start_message(cfg, resumed: dict, now, links: list[str]) -> str:
    """Messaggio d'avvio: primo avvio o riavvio, da quanto era spento, come si era fermato, da dove riparte."""
    from datetime import datetime

    q = cfg.quote
    where = f"capitale virtuale, dati {cfg.exchange} {q}"
    state = (f"patrimonio {resumed['equity']:.2f} {q}, {len(resumed['positions'])} posizioni aperte, "
             f"{resumed['trades']} trade chiusi" + (", agente in pausa" if resumed["paused"] else ""))
    if resumed.get("first_start", True):
        text = f"Agente avviato per la prima volta ({where}). Parte con {state}."
    else:
        text = f"Agente riavviato ({where})."
        if resumed.get("last_seen"):
            off = (now - datetime.fromisoformat(resumed["last_seen"])).total_seconds()
            text += f" Era spento da {_duration(max(off, 0))}."
        stop = resumed.get("last_stop") or {"kind": "unknown"}
        if stop.get("kind") == "normal":
            text += " L'ultima volta si era chiuso normalmente."
        elif stop.get("kind") == "error":
            text += f" L'ultima volta si era fermato per un errore ({stop.get('error', 'sconosciuto')})."
        else:
            text += (" L'ultima volta non ha registrato la chiusura: finestra chiusa, PC spento o "
                     "interruzione improvvisa.")
        text += f" Riparte da {state}."
    text += " /start per il menu."
    if links:
        text += "\nDashboard: " + " oppure ".join(links)
    return text


def _dashboard_password(cfg) -> dict | None:
    if not cfg.dashboard.enabled:
        return None
    from .dashboard.auth import AuthError, get_password_record

    try:
        record = get_password_record()
    except AuthError as exc:
        log.warning("Dashboard spenta: %s", exc)
        return None
    if record is None:
        log.warning("Dashboard spenta: manca la password (avvia con doppio clic su avvia.bat per sceglierla)")
    return record


async def _start_dashboard(cfg, engine, record: dict | None):
    """Avvia la dashboard; restituisce il runner e gli indirizzi da aprire nel browser."""
    if record is None:
        return None, []
    from .dashboard.auth import Sessions
    from .dashboard.server import build_app, lan_address, serve

    d = cfg.dashboard
    try:
        runner = await serve(build_app(engine, Sessions(record, clock=engine.clock)), d.host, d.port)
    except OSError as exc:
        log.warning("Dashboard non avviata sulla porta %s: %s", d.port, exc)
        return None, []
    local = f"http://127.0.0.1:{d.port}"
    links = [f"{local} (da questo PC)"]
    ip = lan_address() if d.lan else None
    if ip:
        links.append(f"http://{ip}:{d.port} (dal telefono sul Wi-Fi di casa)")
    log.info("Dashboard pronta: %s", " oppure ".join(links))
    if d.open_browser:
        import webbrowser

        try:
            webbrowser.open(local)
        except Exception as exc:  # nessun browser: la dashboard resta raggiungibile a mano
            log.info("Browser non aperto automaticamente: %s", type(exc).__name__)
    return runner, links


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Le librerie di rete registrano ogni richiesta a livello INFO: troppo rumore.
    for noisy in ("httpx", "httpcore", "websockets", "aiogram.event", "aiohttp.access"):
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
