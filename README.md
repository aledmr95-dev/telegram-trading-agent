# Telegram Trading Agent

Agente di trading intraday su crypto spot, **solo con capitale virtuale**, controllato da
Telegram. Tre strategie lente su un portafoglio virtuale, un Risk Manager con veto su ogni
ordine, un registro eventi a prova di manomissione.

Nessun ordine reale, nessuna chiave con permessi di trading o prelievo. Binance e USDT servono
per validare strategie e motore; exchange e valuta si cambiano in `config/config.toml`.

## Stato

- Tappa 0: configurazione, registro eventi, Risk Manager.
- Tappa 1: dati live Binance, candele 1h/4h, motore, bot Telegram con menu, pausa e stop.
- Tappa 2: broker paper sul book reale, portafoglio, strategia A (trend a paniere), gemelli
  casuali e metriche; su Telegram Posizioni, Rendimento, Storico e notifiche dei trade.
- Prossima: strategie B e C, report e grafici. Dettagli in [SPEC.md](SPEC.md).

## Avvio su Windows

1. Python 3.12 o successivo installato.
2. Nella cartella del progetto:
   ```
   python -m venv .venv
   .venv\Scripts\activate
   pip install -e .
   copy config\config.example.toml config\config.toml
   ```
3. Crea il bot con @BotFather su Telegram e copia il token. Il tuo ID utente numerico si
   ottiene scrivendo a @userinfobot.
4. Imposta le variabili solo per la sessione corrente (non finiscono in nessun file):
   ```
   $env:TELEGRAM_TOKEN = "il-tuo-token"
   $env:TELEGRAM_OWNER_ID = "il-tuo-id"
   ```
5. Avvia: `python -m agent.main`. Il bot ti scrive "Agente avviato"; manda /start per il menu.

Il registro eventi si trova in `data/events.sqlite3` (escluso da Git).

## Test

```
pip install -e ".[dev]"
python -m pytest
```
