"""Caricamento e validazione della configurazione (TOML, solo libreria standard)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


class ConfigError(ValueError):
    """Configurazione mancante o fuori dai limiti ammessi."""


@dataclass(frozen=True)
class RiskConfig:
    risk_per_trade: Decimal
    max_open_risk: Decimal
    daily_loss: Decimal
    weekly_loss: Decimal
    portfolio_drawdown: Decimal
    strategy_drawdown: Decimal
    min_reward_cost_ratio: Decimal


@dataclass(frozen=True)
class CostConfig:
    maker_fee: Decimal
    taker_fee: Decimal


@dataclass(frozen=True)
class AlertConfig:
    yellow_risk_multiplier: Decimal
    red_block_hours: int


@dataclass(frozen=True)
class StrategyConfig:
    name: str
    budget: Decimal
    max_positions: int
    symbols: tuple[str, ...]  # coppie nel formato neutro "BASE/QUOTE", es. "BTC/USDT"
    rotating: bool = False  # `paniere = true`: monete scelte ogni giorno dalla strategia (C3), symbols vuoto


@dataclass(frozen=True)
class DashboardConfig:
    enabled: bool = True
    port: int = 8765
    lan: bool = True  # anche dagli altri dispositivi della rete di casa (con password); False = solo questo PC
    open_browser: bool = True

    @property
    def host(self) -> str:
        return "0.0.0.0" if self.lan else "127.0.0.1"


@dataclass(frozen=True)
class Mandate:
    """Mandato di rischio delle strategie a pesi (fase a capitale virtuale).

    Le quote sono del patrimonio totale. Le strategie a stop stretti restano sotto RiskConfig
    (0,75% per operazione, 4% di rischio aperto); queste regole valgono per quelle a pesi.
    """

    total: Decimal = Decimal("0.70")            # investito in tutto al massimo
    major: Decimal = Decimal("0.35")            # per moneta, BTC o ETH
    other: Decimal = Decimal("0.175")           # per moneta, tutte le altre
    majors: tuple[str, ...] = ("BTC", "ETH")
    emergency_stop: Decimal = Decimal("0.25")   # stop 25% sotto il costo medio della posizione
    threshold: Decimal = Decimal("0.05")        # ribilancia solo se il peso cambia di piu di 5 punti
    portfolio_drawdown: Decimal = Decimal("0.25")  # pausa del portafoglio (niente aumenti)

    def coin_cap(self, symbol: str) -> Decimal:
        return self.major if symbol.split("/")[0] in self.majors else self.other


@dataclass(frozen=True)
class Config:
    exchange: str
    quote: str
    initial_equity: Decimal
    risk: RiskConfig
    costs: CostConfig
    alert: AlertConfig
    strategies: dict[str, StrategyConfig]
    dashboard: DashboardConfig = DashboardConfig()
    mandate: Mandate = Mandate()
    # Conti separati: ogni strategia e un conto a se con il suo budget. Tetti del mandato, pause per drawdown e
    # limiti di perdita si misurano sul patrimonio della strategia, cosi una non toglie spazio all'altra e
    # ciascuna gira come nel suo backtest (dove era da sola). False: tetti e pause sul patrimonio totale.
    separate_accounts: bool = False


def _parse_mandate(d: dict) -> Mandate:
    """Sezione [mandate] facoltativa: senza, valgono i valori decisi (70%, 35/17,5%, stop al 25%)."""
    out: dict = {}
    zero, one = Decimal("0"), Decimal("1")
    for key in ("total", "major", "other", "emergency_stop", "threshold", "portfolio_drawdown"):
        if key in d:
            out[key] = _dec(d, key, zero, one)
            if out[key] <= 0:
                raise ConfigError(f"mandate.{key} deve essere maggiore di zero")
            if key in ("emergency_stop", "threshold", "portfolio_drawdown") and out[key] >= one:
                raise ConfigError(f"mandate.{key} deve essere minore di 1")
    if "majors" in d:
        majors = d["majors"]
        if not isinstance(majors, list) or any(not str(b).strip().isalnum() for b in majors):
            raise ConfigError('mandate.majors e una lista di basi come ["BTC", "ETH"]')
        out["majors"] = tuple(str(b).strip().upper() for b in majors)
    m = Mandate(**out)
    if m.major > m.total or m.other > m.total:
        raise ConfigError("mandate: il tetto per moneta non puo superare il totale investito")
    return m


def _parse_dashboard(d: dict) -> DashboardConfig:
    out = {}
    for key in ("enabled", "lan", "open_browser"):
        if key in d:
            if not isinstance(d[key], bool):
                raise ConfigError(f"dashboard.{key} deve essere true o false")
            out[key] = d[key]
    if "port" in d:
        port = d["port"]
        if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535:
            raise ConfigError("dashboard.port deve essere un intero fra 1024 e 65535")
        out["port"] = port
    return DashboardConfig(**out)


def _dec(section: dict, key: str, lo: Decimal, hi: Decimal) -> Decimal:
    if key not in section:
        raise ConfigError(f"manca il parametro '{key}'")
    raw = section[key]
    if not isinstance(raw, str):
        raise ConfigError(f"'{key}' va scritto come stringa decimale, per esempio \"0.01\"")
    value = Decimal(raw)
    if not (lo <= value <= hi):
        raise ConfigError(f"'{key}' = {value} fuori dall'intervallo [{lo}, {hi}]")
    return value


def parse_config(data: dict) -> Config:
    try:
        e = data["exchange"]
        p, r, c, a = data["portfolio"], data["risk"], data["costs"], data["alert"]
        strategies_raw = data["strategies"]
    except KeyError as exc:
        raise ConfigError(f"manca la sezione {exc}") from exc

    exchange = str(e.get("name", "")).strip().lower()
    quote = str(e.get("quote", "")).strip().upper()
    if not exchange or not quote.isalnum():
        raise ConfigError("sezione [exchange]: servono 'name' e 'quote' (es. binance, USDT)")

    zero, one = Decimal("0"), Decimal("1")
    risk = RiskConfig(
        risk_per_trade=_dec(r, "risk_per_trade", zero, Decimal("0.05")),
        max_open_risk=_dec(r, "max_open_risk", zero, Decimal("0.25")),
        daily_loss=_dec(r, "daily_loss", zero, one),
        weekly_loss=_dec(r, "weekly_loss", zero, one),
        portfolio_drawdown=_dec(r, "portfolio_drawdown", zero, one),
        strategy_drawdown=_dec(r, "strategy_drawdown", zero, one),
        min_reward_cost_ratio=_dec(r, "min_reward_cost_ratio", zero, Decimal("100")),
    )
    if risk.risk_per_trade > risk.max_open_risk:
        raise ConfigError("risk_per_trade non puo superare max_open_risk")

    strategies: dict[str, StrategyConfig] = {}
    for name, s in strategies_raw.items():
        max_pos = s.get("max_positions")
        if not isinstance(max_pos, int) or max_pos < 1:
            raise ConfigError(f"strategia '{name}': max_positions deve essere un intero >= 1")
        bases = [str(b).strip().upper() for b in s.get("symbols", ())]
        if any(not b.isalnum() for b in bases):
            raise ConfigError(f"strategia '{name}': i simboli sono basi come \"BTC\", senza valuta")
        symbols = tuple(f"{b}/{quote}" for b in bases)
        rotating = _bool(s, "paniere")
        if rotating and symbols:
            raise ConfigError(f"strategia '{name}': con paniere = true le monete le sceglie la strategia, "
                              "symbols deve restare vuoto")
        if not symbols and not rotating:
            raise ConfigError(f"strategia '{name}': nessun simbolo")
        strategies[name] = StrategyConfig(
            name=name,
            budget=_dec(s, "budget", zero, one),
            max_positions=max_pos,
            symbols=symbols,
            rotating=rotating,
        )
    total_budget = sum((s.budget for s in strategies.values()), Decimal("0"))
    if total_budget > one:
        raise ConfigError(f"la somma dei budget ({total_budget}) supera il 100%")

    red_hours = a.get("red_block_hours")
    if not isinstance(red_hours, int) or red_hours < 0:
        raise ConfigError("red_block_hours deve essere un intero >= 0")

    return Config(
        exchange=exchange,
        quote=quote,
        initial_equity=_dec(p, "initial_equity", Decimal("1"), Decimal("1e9")),
        risk=risk,
        costs=CostConfig(
            maker_fee=_dec(c, "maker_fee", zero, Decimal("0.01")),
            taker_fee=_dec(c, "taker_fee", zero, Decimal("0.01")),
        ),
        alert=AlertConfig(
            yellow_risk_multiplier=_dec(a, "yellow_risk_multiplier", zero, one),
            red_block_hours=red_hours,
        ),
        strategies=strategies,
        dashboard=_parse_dashboard(data.get("dashboard", {})),
        mandate=_parse_mandate(data.get("mandate", {})),
        separate_accounts=_bool(p, "separate_accounts"),
    )


def _bool(d: dict, key: str) -> bool:
    v = d.get(key, False)
    if not isinstance(v, bool):
        raise ConfigError(f"'{key}' deve essere true o false")
    return v


def load_config(path: str | Path) -> Config:
    with open(path, "rb") as fh:
        return parse_config(tomllib.load(fh))
