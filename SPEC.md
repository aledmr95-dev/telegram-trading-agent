# Specifica tecnica

Documento di progetto: regolamento, strategie e metriche sono nel documento condiviso
"Agente intraday Telegram – Regolamento e piano". Qui ci sono i moduli, le interfacce e i
criteri di accettazione. Un modulo è finito solo quando tutti i suoi criteri passano in test.

## Regole trasversali

- **Exchange e valuta sono configurabili.** Binance e USDT servono a validare strategie e
  motore; l'operativita futura sara su un altro exchange, probabilmente in EUR o USDC. Il
  codice usa simboli neutri "BASE/QUOTE" e ogni exchange ha il suo adattatore in `data/`
  (e, piu avanti, in `broker/`). Cambiare exchange non tocca strategie, rischio o motore.

- Python 3.12, asyncio, un solo processo. Importi e prezzi sempre `Decimal`, mai `float`.
- Tempo sempre UTC e con fuso esplicito. Le decisioni usano solo candele chiuse.
- Le strategie restituiscono intenti, mai ordini. Il Risk Manager decide se e quanto.
- Ogni fatto rilevante diventa un evento nel registro prima di produrre effetti.
- Lo stesso codice di strategie, rischio e broker gira su storico e live: cambia solo la sorgente dati.
- Dipendenze minime, versioni bloccate. Nessuna chiave con permessi di trading o prelievo.

## Moduli

| Modulo | File | Tappa | Stato |
| --- | --- | --- | --- |
| Configurazione | `config.py` | 0 | fatto |
| Tipi di dominio | `models.py` | 0 | fatto |
| Registro eventi | `events.py` | 0 | fatto |
| Risk Manager | `risk.py` | 0 | fatto |
| Candele 1h/4h da 1m | `data/candles.py` | 1 | fatto |
| Sorgente dati live Binance | `data/binance_live.py` | 1 | fatto (collaudo live sul PC) |
| Bot Telegram base | `telegram/panel.py`, `telegram/bot.py` | 1 | fatto (collaudo live sul PC) |
| Log senza segreti | `logsafe.py` | 1 | fatto |
| Motore (ciclo principale) | `engine.py`, `main.py` | 1 | fatto |
| Broker paper | `broker/paper.py` | 2 | fatto |
| Portafoglio | `portfolio.py` | 2 | fatto |
| Storico iniziale (warm-up) | `data/binance_live.py` (`history`) | 2 | fatto |
| Replay su storico lungo | `data/binance_history.py` | 3 | da fare |
| Strategia A · trend a paniere | `strategies/trend_basket.py` | 2 | fatto (versione A-v1) |
| Gemelli casuali e metriche | `metrics.py` | 2 | fatto |
| Strategia B · squeeze | `strategies/funding_squeeze.py` | 3 | fatto (versione B-v1) |
| Strategia C · divergenza di flusso | `strategies/flow_divergence.py` | 3 | fatto (versione C-v1) |
| Dashboard nel browser (PC e telefono in casa) | `dashboard/` | 3 | fatto |
| Ripresa dopo un riavvio | `recovery.py` | 3 | fatto |
| Periodo a PC spento ricostruito | `catchup.py` | 3 | fatto |
| Istanza unica | `instance_lock.py` | 3 | fatto |
| Report e grafici | `reports.py` | 3 | da fare |
| Sentinella AI e gemelli ombra | `ai/sentinel.py` | 4 | da fare, serve approvazione costo |

## Configurazione (`config.py`)

TOML letto con la libreria standard; i decimali sono stringhe. I segreti arrivano solo
dall'ambiente (`TELEGRAM_TOKEN`, `TELEGRAM_OWNER_ID`).

Criteri: il file di esempio si carica; un valore fuori intervallo, un numero scritto come
float, budget totali oltre il 100% o `max_positions < 1` producono `ConfigError` con un
messaggio in italiano.

## Registro eventi (`events.py`)

SQLite in WAL, tabella `events(seq, ts, type, payload, prev_hash, hash)`. Ogni evento ha
l'hash SHA-256 del precedente: `verify()` trova il primo evento alterato. Trigger SQL
impediscono UPDATE e DELETE.

Tipi di evento previsti: `market_status`, `signal`, `risk_decision`, `order_submitted`,
`order_cancelled`, `order_expired`, `fill`, `position_closed`, `alert_changed`,
`command`, `pause`, `resume`, `twin_opened`, `twin_closed`, `error`.

Criteri: append e lettura conservano i `Decimal`; UPDATE e DELETE falliscono; un'alterazione
fuori dai trigger è rilevata da `verify()` con il numero dell'evento.

## Risk Manager (`risk.py`)

`RiskManager.evaluate(intent, state, rules) -> Decision`, funzione pura. Ordine dei controlli:
pausa generale, drawdown del portafoglio (azione `pause_portfolio`), perdita settimanale,
perdita giornaliera, allerta rossa, strategia (sconosciuta, simbolo fuori universo, in pausa,
drawdown con azione `pause_strategy`, numero di posizioni, simbolo già aperto), coerenza dei
prezzi, rapporto target/costi, dimensione, controvalore minimo, rischio aperto totale.

Dimensione: `quantità = patrimonio × rischio_per_trade × moltiplicatore_allerta / perdita_per_unità`,
dove la perdita per unità include fee d'ingresso (maker se limit) e fee d'uscita allo stop
(taker). Poi limite al capitale libero della strategia e alla cassa, arrotondamento per difetto
al passo del simbolo.

Criteri (tutti in `tests/test_risk.py`): rischio allo stop mai sopra lo 0,75%; allerta gialla
dimezza, rossa blocca; ogni limite blocca al valore configurato; decisione identica a parità
di ingressi.

## Sorgente dati live (`data/binance_live.py`) · tappa 1

Funding e open interest arrivano dal future perpetuo USDT di Binance anche quando lo spot
sara in EUR o USDC: sono un'informazione sul mercato, non un mercato su cui operare.

WebSocket pubblico Binance spot, stream combinati per simbolo: `bookTicker`, `aggTrade`,
`kline_1m`. Le candele 1h e 4h si costruiscono localmente dalle 1m. Funding e open interest
dei futures via REST pubblico ogni 5 minuti (sola lettura, nessuna chiave). Riconnessione
con attesa crescente; se il flusso di un simbolo tace per 60 secondi, evento `market_status`
e avviso Telegram dopo 2 minuti.

Criteri: test con flusso registrato (fixture JSON) che produce le stesse candele 1h di
Binance; riconnessione simulata senza candele duplicate o perse; nessuna richiesta verso
endpoint privati (test che verifica gli URL ammessi).

## Bot Telegram (`telegram/`) · tappa 1

Libreria aiogram 3, long polling in uscita. Risponde solo a `TELEGRAM_OWNER_ID` in chat
privata; ogni altro messaggio viene ignorato e registrato. Menu a pulsanti: Stato, Portafoglio,
Posizioni, Ordini, Storico, Grafico, Contesto, Pausa, Riprendi, Chiudi, Stop. Chiudi e Stop
chiedono conferma con un secondo pulsante valido 30 secondi. Ogni comando diventa un evento.

Criteri: test con messaggi finti da un ID non autorizzato (ignorati); conferma scaduta non
esegue nulla; il token non compare mai nei log (test sul formatter dei log).

## Broker paper (`broker/paper.py`) · tappa 2

Simula gli ordini sul book reale. Market: buy al prezzo ask, sell al bid, fee taker. Limit buy:
eseguito solo quando un trade avviene a un prezzo **strettamente inferiore** al limite (non basta
toccarlo), fee maker; quantità eseguita al massimo pari alla quantità scambiata sotto il limite.
Stop: diventa market quando il bid scende allo stop o sotto; in un gap si esegue al bid
disponibile, non allo stop. Ordini con scadenza vengono cancellati con evento `order_expired`.

Criteri: test su sequenze sintetiche per ogni caso (limit toccato ma non attraversato = non
eseguito; gap sotto lo stop = fill al bid; fill parziali; scadenza); P&L di ogni sequenza
riconciliato al centesimo con un calcolo indipendente nel test.

## Strategie · tappe 2 e 3

Parametri esattamente come nel documento condiviso, fissati in una dataclass immutabile per
versione (es. `TrendBasketParams`, versione `A-v1`), dichiarata in ogni evento `signal`.
Cambiare un parametro significa creare una nuova versione.

All'avvio ogni strategia riceve lo storico pubblico necessario (400 candele del suo
intervallo, 1.000 candele orarie per i gemelli), quindi decide subito senza settimane di attesa.
Gli ingressi limit della strategia A si riprezzano al bid ogni 5 minuti fino alla scadenza;
B e C no (`chase_bid = False`): il loro limit resta dov'e finche scade.

Le strategie che usano funding, open interest o scambi implementano anche `on_market` (e,
se serve lo storico del funding, `warmup_market`). Un intento puo chiedere un target
parziale (`target_fraction`) e lo stop a pareggio dopo il target (`breakeven_after_target`):
il motore mette stop e target insieme all'ingresso, e dopo il target sposta lo stop della
parte restante al prezzo che copre le fee di entrata e di uscita.

**B-v1 (funding_squeeze, candele 4h).** Ingresso alla chiusura 4h completa se: gli ultimi 2
funding regolati del perpetuo sono entrambi <= -0,01%; l'open interest e cresciuto di almeno
il 5% rispetto a 24 ore prima (dati con al massimo 2 ore di ritardo, altrimenti niente
segnale); la candela chiude sopra l'apertura. Limit al prezzo di chiusura (o al bid se piu
basso), valido 2 ore. Stop 0,1% sotto il minimo delle ultime 3 candele 4h, ma mai oltre il 4%.
Meta a +2R, poi stop a pareggio. Il resto esce alla prima chiusura 4h con funding previsto
>= +0,01% oppure dopo 72 ore.

**C-v1 (flow_divergence, candele 1h).** CVD = somma oraria di (acquisti aggressivi - vendite
aggressive). Il setup si arma alla chiusura 1h quando il minimo e il piu basso delle ultime
48 ore e il CVD e piu alto che al minimo precedente (il minimo piu basso fra 6 e 47 ore
prima). Un buco nei dati di flusso azzera il confronto. Se entro 4 ore uno scambio stampa
sopra il massimo della candela del minimo, parte un limit proprio a quel massimo, valido
fino alla fine delle 4 ore. Un solo tentativo per setup; il setup decade se il minimo viene
rotto senza nuova divergenza. Stop 0,2% sotto il nuovo minimo, target 2,5R, uscita dopo 36 ore.

Ogni strategia ha test su serie sintetiche costruite a mano
che devono produrre (e non produrre) un segnale, incluso il caso di dati mancanti
(nessun segnale, nessuna eccezione).

## Ripresa dopo un riavvio (`recovery.py`) · tappa 3

All'avvio lo stato si ricostruisce rileggendo il registro, che resta la fonte di verita.
- I fill ricostruiscono cassa, posizioni con la loro data d'apertura e profitti realizzati per strategia.
- L'ultimo ordine di stop di ogni posizione ne da lo stop corrente, compreso il pareggio dopo un target.
- L'ordine d'ingresso registra stop, target, quota al target e regola del pareggio, cosi il piano della posizione si ricostruisce.
- Pause globali e per strategia sopravvivono al riavvio. Lo stop d'emergenza no: dopo uno stop si riparte con un riavvio.
- I massimi e l'equity d'inizio giorno e settimana si rileggono dagli eventi `equity`.
- Gli ingressi in attesa non si riaprono. Stop e target delle posizioni aperte si rimettono.

Un registro incoerente, per esempio una vendita senza posizione, blocca l'avvio con un messaggio chiaro. Evento `restored` con il riassunto.

## Periodo a PC spento (`catchup.py`) · tappa 3

Stop e target sono simulati nel programma: a PC spento nessuno li esegue. All'avvio, dopo il
warm-up e prima dei dati dal vivo, il motore ripercorre le posizioni aperte sul periodo perso,
dall'ultimo evento registrato fino ad adesso, con le candele 1m pubbliche dell'exchange:
- apertura del minuto sotto lo stop: uscita all'apertura; minimo allo stop o sotto: uscita allo stop;
- massimo strettamente sopra il target: vendita al target; stop e target nello stesso minuto: conta lo stop;
- uscite di regola e a tempo: copie delle strategie, scaldate fino allo spegnimento, ricevono le candele
  1h e 4h del periodo (B riceve i funding regolati, il previsto non ha storico); l'uscita si esegue
  alla chiusura della candela che la decide;
- gli ingressi persi non si inventano; i rischi di giornata non si applicano al periodo ricostruito.

Fill e chiusure ricostruiti portano `"reconstructed": true` e il motivo `(ricostruito)`; ogni fill
registra il suo istante (`at`), che la ripresa successiva rilegge. Assenza oltre 30 giorni o storico
non disponibile: niente ricostruzione, avviso su Telegram ed evento `catch_up` con il motivo.

## Istanza unica (`instance_lock.py`) · tappa 3

Il lock esclusivo e per utente: `%LOCALAPPDATA%\agente-trading\agente.lock`. Una seconda istanza, anche da un'altra cartella, avvisa e si ferma.

## Dashboard (`dashboard/`) · tappa 3

Server aiohttp nello stesso processo, in sola lettura. `auth.py` gestisce la password
(PBKDF2-SHA256, 600.000 iterazioni, sale casuale, solo l'hash su disco), le sessioni in memoria
(cookie HttpOnly e SameSite=Strict, 30 giorni) e il blocco di 5 minuti dopo 5 errori per
indirizzo. `server.py` accetta solo loopback e indirizzi privati o link-local, e manda una CSP
restrittiva senza script inline. Tutto in locale: nessuna risorsa esterna.
`snapshot.py` legge il motore (stato vivo) e il registro eventi in modo incrementale.
`[dashboard]` in configurazione: `enabled`, `port` (1024-65535), `lan`, `open_browser`.
Se la sezione manca valgono i predefiniti (accesa, 8765, rete di casa, apre il browser).

Criteri: senza sessione si va all'accesso e l'API risponde 401. Un tentativo sbagliato finisce
nel registro come `unauthorized`. I file statici sono serviti solo da un elenco chiuso.
La fotografia e serializzabile in JSON e non duplica gli eventi alla seconda lettura.

## Controlli della misura (`metrics.py`) · fase 1

**Test a blocchi settimanali.** Il p-value del confronto con i gemelli inverte il segno delle differenze per settimana ISO di apertura, non per singolo trade: le crypto si muovono insieme e i trade della stessa settimana non sono indipendenti. Servono coppie in almeno 2 settimane. Il test trade per trade resta calcolato, solo per confronto.

**Stress dei costi.** Dal registro dei trade, per ogni strategia: netto registrato, netto con commissioni doppie, netto con commissioni doppie e 5 bp di spread in piu per lato, costo medio pagato per lato e costo di pareggio per lato (lordo diviso controvalore scambiato). E un ricalcolo e non cambia il trading.

## Gemelli casuali e metriche (`metrics.py`) · tappa 2

Per ogni trade aperto si apre un gemello virtuale: stessa moneta, stessa dimensione e durata,
ingresso a un istante casuale (seme registrato) nei 7 giorni precedenti, valorizzato con gli
stessi costi. Metriche calcolate solo dal registro eventi: rendimento netto, Sharpe, profit
factor, drawdown, costo reale contro stimato, tasso di esecuzione dei limit, vantaggio sui
gemelli con test di permutazione (10.000 permutazioni, seme registrato).

Criteri: ricalcolando due volte dallo stesso registro si ottengono numeri identici.

## Sentinella AI (`ai/sentinel.py`) · tappa 4

Chiamata all'API Claude ogni 2 ore e dopo un movimento di BTC oltre il 3% in un'ora. Risposta
JSON validata: `{"level": "verde|giallo|rosso", "reasons": [...], "sources": [...]}`; risposta
non valida = livello invariato ed evento `error`. Il livello entra solo in `PortfolioState.alert`.
Gemelli ombra: ogni strategia gira anche in una copia che ignora l'allerta, con registro separato.

## Come eseguire i test

```
python -m pip install -e ".[dev]"
python -m pytest
```

## Backtest (`backtest/`, `backtest.bat`) · fase 1

- Dati: archivio pubblico data.binance.vision (candele spot 1m mensili e giornaliere, funding mensile,
  open interest a 5 minuti dai file "metrics"), CHECKSUM verificati, cache in `data/storico/`; il funding
  del mese in corso dal REST pubblico. Dal 2025 gli istanti spot sono in microsecondi.
- Periodo dal 1/7/2024 a ieri, con 91 giorni di storico prima per scaldare indicatori e gemelli.
  Sviluppo fino al 30/6/2025, verifica dopo; risultati anche per semestre.
- Stesso motore del live: `HistoricalSource` produce gli stessi eventi (book con spread per moneta,
  scambi, candele 1m, funding orario); nel minuto apertura, minimo e massimo nell'ordine naturale,
  chiusura. Il registro porta gli istanti storici (orologio che segue i dati), in un file a parte.
- Differenze dichiarate: dopo una pausa per drawdown riprende da solo il lunedi (dal vivo /riprendi);
  il funding previsto e l'ultimo regolato.
- Report HTML autonomo senza script, servito anche dalla dashboard su `/backtest` con una CSP propria;
  JSON con tutti i numeri; CSV dei segnali per la prova di Kronos; `lanci.json` conta le ripetizioni.
- Verdetto (criteri fissati prima): meno di 50 trade sospesa; non batte i gemelli scartata; p a blocchi
  settimanali sotto 0,10 e vantaggio in almeno meta dei semestri con 5+ trade: al live con aspettativa.
## Controlli della catena di misura (`checks.py`, `tests/test_controlli.py`) · fase 1

- **Anti-dati-futuri:** per A, B, C e per l'aggregatore di candele, le decisioni fino a un taglio t
  restano identiche se il futuro dopo t sparisce o viene alterato (prezzi, flussi, funding, OI),
  con e senza posizione aperta. Una strategia truccata che guarda la candela successiva viene scoperta.
- **Controllo positivo:** mercato costruito con un rialzo del 3% dopo ogni 00:00 e 12:00 UTC; la catena
  intera (motore, rischio, broker paper, portafoglio, gemelli, metriche) deve misurare un vantaggio
  netto sopra l'1,5% per trade contro i gemelli, con p per trade sotto 0,001.
- **Controllo negativo:** passeggiata casuale con ingressi ogni 4 ore e uscita dopo 2: ogni trade deve
  rendere esattamente il movimento del prezzo medio meno commissioni e spread, e non battere i gemelli.
- **Mutazioni:** commissioni a zero e gemelli presi nell'ora del trade devono far fallire i controlli.

## Correzioni dalla revisione indipendente (`tests/test_avvocato_diavolo.py`)

- **Ingressi in attesa nel rischio:** un limit non ancora eseguito conta come posizione potenziale per
  numero di posizioni, rischio aperto, capitale della strategia e cassa (`Engine.risk_state`).
- **Riprezzamento:** quando A sposta il limit sul bid, la quantita si ricalcola con il Risk Manager; un
  ingresso gia in parte eseguito non insegue piu.
- **Ripresa:** il periodo da ricostruire parte dall'ultimo istante con prezzi visti o ricostruiti
  (candele, equity, fill, chiusure, ripasso riuscito), non dall'ultimo evento: un avvio senza rete non lo sposta.
- **Prezzi vecchi:** un market o uno stop non si esegue su un book piu vecchio di 30 secondi; aspetta il prossimo.
- **Stop d'emergenza senza prezzi:** la risposta dice che le uscite sono in attesa del primo prezzo, e il
  motore resta in ascolto finche non sono eseguite.
- **Capitale iniziale:** scritto una volta nel registro (`capital`); se la configurazione cambia, la ripresa si blocca.
- **Uscita di A:** vale anche su una candela 4h incompleta; gli ingressi no.
- **Registro:** un file `.ancora` accanto al registro tiene ultimo numero e hash, cosi una coda mancante
  (backup vecchio) viene scoperta; un file danneggiato da un messaggio chiaro.
- **Funding nel ripasso:** il regolamento delle 00, 08 e 16 arriva dopo la chiusura della candela 4h di
  quell'ora, come dal vivo (anche nel backtest).
- Aperto: briciole da fill parziali sotto il minimo dell'exchange (test 8), da fare con le regole vere dell'exchange.
- **Ripasso fallito:** se la ricostruzione fallisce (anche solo lo storico, con i prezzi dal vivo attivi) si
  registra `catch_up_failed`; il motore ritenta ogni 15 minuti, e un riavvio riparte dal periodo piu vecchio
  non ancora ricostruito. Un errore nello scrivere l'ancora finisce nel log, non blocca l'evento gia scritto.
- **Ripasso solo dove serve:** stop, target e uscite di regola si applicano a una posizione solo per i minuti
  e le candele successivi alla sua apertura; si ripercorrono solo i periodi davvero scoperti (ogni periodo
  fallito fino alla sua fine, poi l'ultimo buco), e dopo il ripasso il broker torna agli ultimi prezzi dal vivo.
