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
- Dashboard nel browser, dal PC e dal telefono sul Wi-Fi di casa.
- Prossima: replay su storico lungo e sentinella AI. Dettagli in [SPEC.md](SPEC.md).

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

Dagli avvii successivi basta il doppio clic: niente domande. L'agente si accende una volta
sola: se e gia aperto in un'altra finestra, la nuova lo dice e si ferma. Per fermare l'agente chiudi la
finestra nera. Per aggiornare il programma riscarica lo ZIP nella stessa cartella e riavvia.

**Dove finiscono token e ID.** In `secrets\telegram.bin`, cifrati con la protezione di
Windows (DPAPI): solo il tuo utente su questo PC li puo leggere. La cartella `secrets` e
esclusa da Git. Per cambiarli cancella quel file e riavvia.

In alternativa, per chi usa il terminale, valgono le variabili d'ambiente
`TELEGRAM_TOKEN` e `TELEGRAM_OWNER_ID`, che hanno la precedenza sul file.

Il registro eventi si trova in `data/events.sqlite3` (escluso da Git). E la memoria
dell'agente: a ogni riavvio riprende da li patrimonio, posizioni, stop e pause. Se nel
frattempo il PC era spento, ripercorre i minuti persi e chiude le posizioni che avrebbero
toccato stop, target o uscite a tempo, segnandole come "ricostruite". Se l'exchange non restituisce tutti i minuti, non fa finta di averli ricostruiti: riprova ogni 15 minuti. Dopo uno stop d'emergenza l'agente riparte in pausa (serve /riprendi), e se lo stop non aveva finito di chiudere le posizioni lo porta a termine. Non cancellarlo, e quando aggiorni con lo ZIP estrai nella stessa cartella cosi resta al suo posto.

## Dashboard nel browser

Al primo avvio, dopo token e ID, l'agente chiede una **password per la dashboard** (almeno 8
caratteri, da ripetere due volte). Poi la pagina si apre da sola nel browser a
`http://127.0.0.1:8765`. All'avvio, Telegram ti manda anche l'indirizzo da usare dal
telefono, per esempio `http://192.168.1.20:8765`: funziona con il telefono collegato al
Wi-Fi di casa.

- La prima volta Windows chiede se consentire a Python l'accesso alla rete: scegli
  **Consenti** solo per le **reti private**.
- In alto c'e il **Registro dei trade e risultati**: ogni trade chiuso con apertura, chiusura,
  durata, strategia, coppia, prezzi, netto, commissioni, gemello casuale e motivo d'uscita, i
  totali (vinti, risultato netto, commissioni, media) e il grafico del risultato cumulato. Il
  pulsante **Scarica per Excel** salva tutto il registro in un file CSV. Subito sotto,
  **Decisioni di non entrare** elenca i segnali respinti dal rischio o scaduti, con il perche.
- La pagina mostra anche, in sola lettura, patrimonio e andamento, ogni strategia rispetto al suo
  budget e ai gemelli casuali, l'uso dei limiti di rischio, le posizioni, gli ingressi in
  attesa, lo storico dei trade, i mercati con la salute dei dati e il diario degli ultimi fatti.
  Si aggiorna da sola ogni 10 secondi. Pausa, ripresa e stop restano su Telegram.
- Risponde solo al PC stesso e agli indirizzi della rete di casa. Dopo 5 password sbagliate
  di fila, quell'indirizzo resta bloccato per 5 minuti. L'accesso dura 30 giorni, oppure
  fino al prossimo riavvio dell'agente.
- La password e salvata solo come hash in `secrets\dashboard.json`. Per cambiarla cancella
  il file e riavvia. Per usare la pagina solo da questo PC metti `lan = false` nella
  sezione `[dashboard]` di `config\config.toml`.

## Test

```
pip install -e ".[dev]"
python -m pytest
```

## Backtest sui dati storici

Doppio clic su `backtest.bat`. La prima volta scarica dall'archivio pubblico di Binance
(senza chiavi) le candele da 1 minuto, il funding e l'open interest da luglio 2024, e li
tiene in `data\storico\`; poi simula tutto con lo stesso motore del live (strategie,
Risk Manager, broker paper, gemelli casuali) e apre il report, che resta anche nella
dashboard alla voce **Backtest**. Ci vuole da mezz'ora a un'ora; l'agente puo restare acceso,
perche il backtest usa un registro separato in `data\backtest\`.

Il report da un verdetto per strategia con criteri fissati prima (parametri congelati, metro
= gemelli casuali, ogni semestre per conto suo, costi pieni e doppi). Il backtest puo
scartare una strategia, non promuoverla: per il denaro reale contano le 12 settimane di live.
Nella stessa cartella c'e anche `segnali-*.csv`, con ogni segnale e il suo esito.

Tre protezioni contro i risultati troppo belli:
- **Monete di luglio 2024:** il backtest usa le monete piu scambiate a giugno 2024, non quelle
  che conosciamo oggi. Il report le mostra accanto a quelle della configurazione.
- **Ultimi mesi chiusi:** i dati dal 1 settembre 2026 non entrano nel backtest normale. Si
  aprono una volta sola, dopo aver letto il report, con doppio clic su `verdetto_finale.bat`.
- **Controlli di coerenza:** se qualcosa nei numeri non torna (prezzi di una moneta finiti su
  un'altra, trade impossibili, pause a ripetizione, dati mancanti) il report dice "non valido"
  e non da verdetti.

## Messaggio "sono vivo"

Ogni mattina dalle 8 l'agente manda su Telegram un riepilogo: stato, patrimonio e risultato
delle ultime 24 ore, posizioni aperte, trade chiusi, dati fermi, eventi importanti. Se un
giorno non arriva, qualcosa e fermo: PC spento, programma bloccato o dati interrotti.
