# Telegram Trading Agent

Agente di trading intraday su crypto spot, **solo con capitale virtuale**, controllato da
Telegram. Tre strategie lente su un portafoglio virtuale da 10.000 USDT, un Risk Manager con
veto su ogni ordine, un registro eventi a prova di manomissione.

Nessun ordine reale, nessuna chiave con permessi di trading o prelievo.

## Stato

Tappa 0: struttura, configurazione, registro eventi e Risk Manager con test.
Prossima tappa: dati live Binance e bot Telegram base. Dettagli in [SPEC.md](SPEC.md).

## Avvio dei test

```
python -m pip install -e ".[dev]"
python -m pytest
```

## Configurazione

Copiare `config/config.example.toml` in `config/config.toml` (escluso da Git).
Il token Telegram e l'ID del proprietario si passano come variabili d'ambiente
`TELEGRAM_TOKEN` e `TELEGRAM_OWNER_ID`, mai nei file del repository.
