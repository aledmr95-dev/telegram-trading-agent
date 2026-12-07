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
- Tappa 3: strategie B (funding negativo e open interest in crescita) e C (divergenza fra
  prezzo e flusso degli acquisti), con target parziale e stop a pareggio.
- Prossima: dashboard nel browser, poi report e grafici. Dettagli in [SPEC.md](SPEC.md).

## Avvio su Windows (doppio clic)

Serve solo una volta: installare Python da https://www.python.org/downloads/ spuntando
"Add python.exe to PATH". Poi:

1. Su Telegram crea il bot con **@BotFather** (comando /newbot) e copia il token.
   Scrivi a **@userinfobot** per sapere il tuo ID numerico.
2. Scarica il repository (pulsante verde "Code" > "Download ZIP" su GitHub) ed estrailo
   in una cartella, per esempio `C:\Agente`.
3. Fai **doppio clic su `avvia.bat`**. Al primo avvio:
   - prepara l'ambiente Python e installa le dipendenze (qualche minuto);
   - ti chiede token e ID: incollali **con il tasto destro del mouse** (Ctrl+V nella finestra
     nera puo non funzionare) e premi Invio. Il token non si vede mentre lo incolli, e normale.
4. Su Telegram ricevi "Agente avviato": manda /start per il menu.

Dagli avvii successivi basta il doppio clic: niente domande. Per fermare l'agente chiudi la
finestra nera. Per aggiornare il programma riscarica lo ZIP nella stessa cartella e riavvia.

**Dove finiscono token e ID.** In `secrets\telegram.bin`, cifrati con la protezione di
Windows (DPAPI): solo il tuo utente su questo PC li puo leggere. La cartella `secrets` e
esclusa da Git. Per cambiarli cancella quel file e riavvia.

In alternativa, per chi usa il terminale, valgono le variabili d'ambiente
`TELEGRAM_TOKEN` e `TELEGRAM_OWNER_ID`, che hanno la precedenza sul file.

Il registro eventi si trova in `data/events.sqlite3` (escluso da Git).

## Test

```
pip install -e ".[dev]"
python -m pytest
```
