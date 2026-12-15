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

I limiti di perdita giornaliera e settimanale, una volta toccati, restano accesi fino a mezzanotte UTC o
a lunedi anche se il patrimonio risale (`day_locked`, `week_locked`): il motore registra `loss_limit`
con il giorno e la settimana in cui e scattato e cancella gli ingressi in attesa; la ripresa li riaccende
se quel giorno o quella settimana sono ancora quelli correnti. Giorno, settimana e limiti si aggiornano a
ogni evento di mercato (book, scambio, candela chiusa alla sua chiusura; le candele ancora aperte no)
prima delle decisioni, e il tempo non torna indietro. Anche la pausa (generale o di una strategia) cancella gli ingressi in attesa
interessati; stop, target e uscite restano.

Dimensione: `quantità = patrimonio × rischio_per_trade × moltiplicatore_allerta / perdita_per_unità`,
ridotta se serve dal capitale libero della strategia (budget piu realizzato meno le fee d'ingresso delle
posizioni aperte, meno quanto e impegnato: i guadagni non realizzati non contano) e dalla cassa;
dove la perdita per unità include fee d'ingresso (maker se limit) e fee d'uscita allo stop
(taker). Poi limite al capitale libero della strategia e alla cassa, arrotondamento per difetto
al passo del simbolo.

Criteri (tutti in `tests/test_risk.py`): rischio allo stop mai sopra lo 0,75%; allerta gialla
dimezza, rossa blocca; ogni limite blocca al valore configurato; decisione identica a parità
di ingressi.

## Strategie a pesi e mandato del 70% (`weights.py`, `engine.py`)

Una strategia a pesi ha `interval = "1d"` e un metodo `targets(giorno, pesi_attuali)` che restituisce
`Target(strategia, moneta, peso)`: la quota del SUO capitale che vuole su ogni moneta (0 = niente;
una moneta non nominata resta com'e). Il motore:

- decide una volta al giorno dalle 00:05 UTC, con tutte le strategie a pesi insieme, quando tutte le
  monete coinvolte hanno un prezzo fresco (al massimo si aspettano 15 minuti, poi si decide con quello che
  c'e); se il PC era spento decide al primo momento utile del giorno e lo segna "in ritardo". Nessuna
  decisione durante il ripasso del periodo a PC spento (li valgono solo gli stop). La decisione e nel
  registro (`decision`) prima di qualsiasi ordine, con le unita da tenere per ogni vendita e il
  controvalore voluto per ogni acquisto; un riavvio non ripete la decisione e porta a termine le vendite
  non concluse guardando la posizione (gli acquisti non eseguiti non si riprendono);
- se i pesi di una strategia sommano oltre 1 (piu del suo capitale), scendono in proporzione;
- traduce i pesi in quote del patrimonio e applica i tetti di `[mandate]`: per moneta (35% BTC o ETH,
  17,5% le altre, sommando le strategie e contando posizioni e ingressi in attesa delle strategie a stop
  stretti), poi il totale (70%), sempre riducendo in proporzione;
- agisce solo se il peso cambia di piu di 5 punti (uguale non basta); esenti apertura da zero,
  chiusura a zero e riduzioni imposte dai tetti. Una riduzione saltata per la soglia resta investita:
  gli acquisti stanno nello spazio dei tetti lasciato da cio che resta, quindi il 70% non si supera;
- vende prima (a mercato, `reduce` o `exit`). Lo stop copre solo le unita non gia in vendita (vendite in
  corso e fill non ancora applicati), cosi stop e vendita non vendono mai le stesse unita;
- compra solo quando nessuna vendita della decisione e piu in attesa, con un limit al bid fresco (visto
  da al massimo 2 minuti), inseguito ogni 5 minuti, che scade un'ora dopo la decisione. La quantita si
  calcola all'invio e a ogni inseguimento: controvalore voluto meno posseduto e in attesa, nei tetti del
  mandato (con tutti gli ingressi in attesa), nel capitale libero della strategia e nella cassa libera,
  fee comprese; per difetto al passo dell'exchange, niente sotto il controvalore minimo al bid. A un bid
  piu alto si comprano meno unita. I blocchi si ricontrollano all'invio, dopo l'ultima attesa;
- mette lo stop d'emergenza 25% sotto il costo medio (fee comprese) e lo ricalcola dopo ogni acquisto,
  anche nella ripresa dal registro;
- blocca solo aperture e aumenti con: pausa, stop d'emergenza, perdita giornaliera o settimanale,
  allerta rossa, dati della coppia fermi (l'acquisto in attesa si cancella), strategia in pausa, periodo
  a PC spento non ancora ricostruito. Riduzioni e chiusure si fanno sempre (nel ripasso le riduzioni
  decise dal vivo non si eseguono sui prezzi storici); un resto sotto il minimo dell'exchange non si vende.

**Drawdown con le strategie a pesi.** I drawdown si controllano a ogni evento di mercato, per tutte le
strategie, non solo quando una strategia vuole comprare:

- strategia: oltre il 10% sotto il suo massimo (`risk.strategy_drawdown`) va in pausa, anche se e a
  pesi: niente acquisti, vendite e stop restano. Serve /riprendi (nel backtest ripresa automatica il lunedi);
- portafoglio: con almeno una strategia a pesi attiva vale una sola soglia, quella del mandato
  (`mandate.portfolio_drawdown`, 25%), per tutte le strategie; il 15% di `risk.portfolio_drawdown` vale
  solo senza strategie a pesi. Oltre la soglia l'agente va in pausa (serve /riprendi).

Con una strategia a pesi attiva anche gli ingressi delle strategie a stop stretti stanno nei tetti del
mandato (si riducono allo spazio rimasto). Le strategie a pesi non rientrano nella regola dello 0,75% per
operazione ne nel 4% di rischio aperto, che restano per le strategie a stop stretti, e non hanno gemello
(si giudicano contro il benchmark passivo del backtest lento). Test: `tests/test_pesi.py`.

Secondo giro Codex (PR 21):
- I fill di un gruppo di eventi del broker si applicano tutti insieme, senza attese in mezzo; i messaggi
  Telegram partono dopo. Un /stop non entra piu fra due acquisti gia eseguiti dal broker, e un ordine
  cancellato con un fill gia ricevuto ma non applicato tiene i suoi dati (stop compreso).
- Con un ripasso a PC spento da rifare, la decisione del giorno aspetta del tutto (vendite comprese):
  il ripasso vede posizioni e stop com'erano, e nessuna vendita dal vivo va a un prezzo passato.
- Dopo le vendite e prima degli acquisti si ricontrollano limiti di perdita e drawdown sul patrimonio
  che ne risulta.
- Un tetto gia superato (es. BTC al 37% con tetto 35%) si riduce sempre, anche se il peso voluto e
  uguale al tetto e la differenza e sotto i 5 punti.
- Gli acquisti si dimensionano sui tetti al prezzo medio piu la fee pagata (book 100/102: dopo il fill
  BTC non supera il 35%); gli ingressi in attesa si contano al prezzo medio se e piu alto del limit.
- Le vendite non finite si riprendono anche dopo la mezzanotte (decisione di ieri, finche quella nuova
  non le sostituisce). Una nuova decisione di una strategia non cancella le vendite riprese delle altre.
  Le decisioni hanno `format = 2`; una vendita di un registro vecchio senza `keep` non si riprende.
- Ogni acquisto di una strategia a pesi registra lo stop d'emergenza applicato (`emergency_stop`): la
  ripresa usa quello, non il mandato del giorno del riavvio.
- I 15 minuti di attesa per una moneta mai vista partono dal primo prezzo dal vivo, non dall'avvio.
- Ordini all'ora vera (revisione PR 21, M2): il motore invia al broker con `max(ora dell'evento, orologio)`
  (dal vivo l'orologio vero, nel backtest quello simulato; nel ripasso del periodo a PC spento l'ora degli
  eventi ripassati). Con il motore indietro sulla coda, un market non si esegue su un book rimasto in coda
  da prima dell'invio: aspetta il primo book piu nuovo dell'ordine.
- Da fare prima di qualsiasi uso con soldi veri (non serve su carta): le uscite complete vendono la
  quantita intera senza arrotondare al passo dell'exchange, e le regole dell'exchange sono generiche per
  tutte le monete (M3); per una moneta gia in portafoglio con uno storico corto ma senza buchi all'avvio
  la strategia calcola le medie lunghe come assenti (con limit=1000 di Binance e poco probabile: la
  correzione tocca i file congelati dei candidati, quindi va fatta con una revisione del registro);
  `RiskManager(cfg)` usato da solo, fuori dal motore, non sa quali strategie sono a pesi (M4).

## Candidati a pesi e registro prove (`strategies/trend_cash.py`, `strategies/trend_basket_v2.py`, `registro_prove.toml`)

- `trend_cassa` (C1-v1): BTC ed ETH, peso 35% x s x f (s = medie 50/100/200 superate / 3,
  f = min(1, 50% / sigma_30)).
- `trend_basket_v2` (A-v2): BTC, ETH, SOL, BNB, XRP, LINK su candele giornaliere; ingresso sopra
  EMA30 in salita con rendimento a 7 giorni positivo e BTC sopra la SMA200; uscita sotto EMA30 x 0,98;
  peso min(17,5%, 17,5% x 60% / sigma_30); massimo 4 posizioni, mai sostituite.
- Regole comuni in `strategies/daily.py` (SMA con C_t, EMA avviata dalla SMA, sigma campionaria dei
  rendimenti logaritmici x radice di 365; candela di un giorno gia visto ignorata). Entrano solo candele
  giornaliere chiuse e complete: una giornata con minuti mancanti non e una chiusura e non segna il giorno
  come visto. Un giorno mancante e un buco: se cade nella finestra che serve (200 giorni per C1, 35 per
  A-v2, 200 di BTC per il filtro) la moneta resta com'e e A-v2 non apre. Prima di decidere il motore
  rifa dallo storico dell'exchange le serie senza la chiusura di ieri o con un buco (`daily_refresh`).
- Universo fisso: ogni candidato dichiara le monete registrate (`universe`); un paniere diverso in
  `config.toml` blocca l'avvio e il backtest (e un'altra prova).
- `registro_prove.toml` elenca tutti i tentativi, anche quelli scartati, e congela i candidati prima
  del backtest: impronta dei file (strategia, serie giornaliere, indicatori, regole dei pesi) e parametri,
  controllati da `tests/test_registro_prove.py`. `agent/registry.py` calcola l'impronta di tutta la prova
  (regole, parametri, monete, periodo di sviluppo 2020-01-01 - 2026-08-31, soglie): deve coincidere con
  quella approvata in `registro_impronte.toml`, che si allunga e non si riscrive. Una prova cambiata
  prende un id nuovo.
- B e C sono spente (`main.RETIRED`): nel backtest non si costruiscono; dal vivo girano solo uscite, cosi
  una posizione gia aperta tiene stop, target e le uscite della sua strategia (scadenze, funding), anche
  nel ripasso. Ogni loro nuovo ingresso e rifiutato dal motore e dal Risk Manager; la dashboard le mostra
  "spenta: solo uscite".
- I candidati non partono dal vivo anche se `config.toml` li elenca: serve la promozione in
  `main.PROMOTED` (nome e versione) dopo sviluppo e mesi tenuti da parte. Il backtest a trade
  (`backtest.bat`) rifiuta le strategie a pesi: si provano solo con `backtest_lenti.bat`, con i criteri
  del registro. Dati e controlli del backtest a trade valgono solo per le strategie che girano.

## Backtest delle strategie lente (`backtest/slow.py`, `backtest/slow_source.py`, `backtest_lenti.bat`)

- Candidati: quelli congelati in `registro_prove.toml`, solo se la loro impronta coincide con quella
  approvata (`registro_impronte.toml`); l'impronta va nel registro dei lanci e nel report. Periodo di
  sviluppo dal registro (dal 1/1/2020 al 1/9/2026 escluso). Il periodo tenuto da parte non si apre mai
  qui: `check_period` (inizio < fine <= 1/9/2026) blocca `main`, `prepare` e `run_one` prima di
  pianificare file, creare registri o scrivere lanci, e un file con giorni dal 1/9/2026 fra quelli da
  leggere ferma la corsa. Storico iniziale: 250 giorni; in piu un anno di file solo per la quotazione.
- Stesso motore del live. `SlowSource` emette solo cio che puo cambiare ordini, limiti o massimi: la
  candela giornaliera chiusa alle 00:00, il book delle 00:04 e il percorso completo delle 00:05, il
  percorso completo, per tutte le monete del minuto, quando su una moneta c'e un ordine non di stop o
  uno stop raggiunto dal bid al minimo (minimo x (1 - meta spread), come nel broker) oppure quando i
  prezzi del minuto (minimi e massimi di tutte le monete insieme, con la chiusura del minuto prima) fanno
  un nuovo massimo o toccano un limite di perdita o di drawdown, e il book di fine ora. Prima di ogni
  evento il motore riceve in silenzio la chiusura dell'ultimo minuto letto delle monete saltate: mai
  prezzi vecchi di ore nel patrimonio, nelle quantita, nei massimi o nell'inizio del giorno (revisione
  indipendente della PR 23). Il test confronta una corsa cosi con una che manda ogni minuto
  (`full=True`): stessi limiti, pause, decisioni, fill, massimo e NAV, anche con prezzi molto volatili,
  pesi che cambiano ogni giorno e un crollo (tests/test_revisore_veloce_completa.py).
- Giornate incomplete: non sono una chiusura ne per le strategie (la moneta resta com'e) ne per il
  benchmark; si contano nel report.
- Corse: 10 e 25 bp per lato (maker = taker), piu una a 10 bp per ogni moneta tolta (identita propria:
  "A-v2 senza LINK").
- NAV alle 00:00 UTC, prima della decisione delle 00:05; benchmark passivo: stesse monete, pesi uguali,
  quota investita pari all'investito medio della strategia, ribilanciato il primo giorno di ogni mese.
  Valore e ribilancio di un giorno usano la chiusura di ieri (mai quella del giorno stesso); parte dallo
  stesso capitale della strategia, valore prima degli scambi; gli scambi pagano mezzo spread e il costo
  per lato sulle quantita davvero scambiate.
- Soglie di sviluppo dal registro prove; "togli una moneta": nessuna versione sotto zero (zero va
  bene); "teoria": investito con BTC sotto la SMA200 minore che sopra, misurato alle 02:00, dopo la
  decisione. Nel report, informativi, anche 2020-2024 e 2025-2026 separati.
- Walk-forward (soglia aggiunta l'8/12/2026, prima di qualsiasi corsa sul periodo intero): la stessa corsa a
  10 bp tagliata per anno solare (2020-2025 e 2026 fino al 31/8, 7 finestre), parametri congelati, nessuna
  ottimizzazione per finestra; una finestra va dal NAV del 1 gennaio a quello del 1 gennaio dopo (o della
  fine). Passa con rendimento sopra il benchmark (stessi giorni) in almeno 4 finestre su 7 e, tolta la
  finestra con la differenza piu grande, la strategia composta resta davanti al benchmark composto.
  Tabella anno per anno nel report. Il benchmark delle finestre non usa l'investito medio di tutto il
  periodo (conterrebbe gli anni dopo): a ogni ribilancio mensile la quota e l'investito medio della
  strategia nel mese prima; il primo mese, quello del primo giorno dopo la prima decisione.
- Ogni corsa scrive come primo evento la prova con la revisione (`C1-v1@r2`) e l'impronta; file e
  risultati usano l'id con la revisione, e il report si rifiuta se le impronte dei risultati non
  coincidono con quelle del lancio.
- Giudizio solo sul periodo di sviluppo intero: con `--da`/`--a` diversi il report dice "periodo parziale:
  solo controllo tecnico, nessun giudizio".
- Impronte: la soglia nuova cambia l'impronta di C1-v1 e A-v2 (regole, parametri e file invariati); le
  righe vecchie restano e se ne aggiungono di nuove, `C1-v1@r2` e `A-v2@r2` (campo `impronta = 2`).
- Coerenza (se fallisce, report non valido): una moneta richiesta senza dati; errori del motore; un giorno
  senza decisione; patrimonio finale = profitti realizzati + aperti; pesi delle decisioni entro i tetti;
  acquisti solo nell'ora dopo la decisione registrata; minuti presenti almeno al 99% da quando la moneta e
  quotata (se c'erano file gia un anno prima dello storico iniziale, quotata "almeno da" allora).
- Semplificazione dichiarata nel report: regole dell'exchange generiche (passo 0,00001, minimo 5 USDT) per
  tutte le monete.
- Secondo giro Codex (PR 23): il giudizio si da solo sul periodo esatto del registro (2020-01-01 ->
  2026-08-31); con `--da`/`--a` diversi il report dice "periodo parziale: solo diagnostica". Nel minuto
  il rischio si conta con tutte le monete insieme e con il caso peggiore (prima il massimo, poi il minimo
  confrontato con il massimo nuovo). Se mancano i minuti delle 00:04 e 00:05 si manda il primo minuto
  che arriva finche la decisione (o un suo acquisto) aspetta. Il test confronta la corsa veloce con quella
  completa anche negli istanti di limiti, pause, decisioni e fill. Un file d'archivio il cui nome locale
  non dice gli stessi giorni dell'indirizzo non si apre. Una decisione per ogni giorno, sempre controllato
  (anche con zero decisioni); acquisti prima della scadenza esclusa. Mandato, rischio, capitale e valuta
  usati vanno nel registro dei lanci e nel report, e devono coincidere con quelli decisi, scritti in
  `[impostazioni]` del registro prove (confronto come numeri): altrimenti niente corsa ufficiale.
  `[impostazioni]` non entra nell'impronta delle prove: la protegge un test con i valori scritti a mano
  (tests/test_registro_prove.py), che li confronta anche con config/config.example.toml.
- `backtest_lenti.bat` riporta l'esito: 0 fatto, 3 report non valido, 2 periodo o candidato non ammesso.

## Verdetto finale delle strategie lente (`backtest/slow_final.py`, `verdetto_finale_lenti.bat`)

- Apre i mesi tenuti da parte una volta sola, per la prova scritta in `[verdetto_finale_lenti]` del registro
  prove (fuori dall'impronta), con periodo, costi e benchmark scritti li prima di aprire. Per C1-v1 (scelta di
  Alessandro, 8/12/2026): dal 1/9/2026 al 30/11/2026, giudizio a 10 bp per lato, benchmark con la quota pari
  all'investito medio della strategia nel periodo (la definizione delle soglie di sviluppo, non quella anno per
  anno con la quota del mese prima).
- Soglie di `[mesi_tenuti_da_parte]`: drawdown al piu 17,5%, al massimo 5 punti peggio del benchmark, nessun
  controllo di coerenza fallito.
- Prima si scaricano i dati (nessun risultato): con un file o una moneta mancante ci si ferma e i mesi restano
  chiusi. Poi l'apertura si scrive, prima di simulare, in `~/.telegram-trading-agent/verdetto-lenti.json`
  (creato in esclusiva, vale per tutte le copie del progetto sul PC) e in `data/backtest/`: un secondo lancio si
  rifiuta, anche dopo un tentativo interrotto, e anche quando `[verdetto_finale_lenti]` ha `aperto_il` (l'esito
  scritto nel registro dopo la corsa). Servono impronta approvata e `[impostazioni]` uguali a config.toml.
- Solo questa modalita (`final=True`) passa i controlli del periodo tenuto da parte di `slow.py`, e solo con
  inizio esattamente il 1/9/2026. Capitale virtuale nuovo all'inizio, storico dei 250 giorni prima.

## Candidato 5 in ombra (`strategies/support_reclaim.py`, `shadow.py`)

Idea di Alessandro, scelta "ombra subito + un backtest dopo i candidati 1 e 2, contato come tentativo in piu".

- Regole (`SupportReclaim`, versione C5-v1, candele giornaliere chiuse): S = chiusura piu bassa fra
  C(t-60) e C(t-11); deviazione = una chiusura sotto S; D = minimo piu basso durante la deviazione;
  recupero = una chiusura sopra S entro 10 giorni; ritest = entro altri 10 giorni una candela con
  minimo <= S x 1,02 e chiusura > S; ingresso il giorno dopo; stop D x 0,99; niente trade se lo stop
  e oltre il 15%; uscita a 3R o dopo 30 giorni. Una chiusura di nuovo sotto S dopo il recupero annulla
  il setup. Una candela incompleta o un buco nella serie azzerano tutto.
- Ombra (`Shadow`): ogni giorno dopo le 00:05 UTC. Paniere mensile delle 10 monete piu liquide del mese
  prima, scelto alla prima esecuzione del mese e valido per i ritest da quel giorno; se i dati non
  arrivano non si salva nulla e si riprova. Setup (`shadow_setup`), ingresso teorico all'apertura del
  giorno dopo ricontrollato a quel prezzo (`shadow_entry`: apertura sotto lo stop o stop oltre il 15% =
  niente trade, obiettivo a 3R dall'apertura, 0,75% di rischio fee comprese, mai oltre il capitale),
  uscita calcolata dai dati dell'ingresso (`shadow_closed`: prima l'apertura, poi stop prima
  dell'obiettivo, o 30 giorni; un giorno mancante = non valutabile). Un trade teorico alla volta per
  moneta. Fee piene in entrata e in uscita. Ogni evento va su Telegram (`shadow_notified`: quelli non
  segnati si rimandano). Il giorno si segna fatto (`shadow_run`) solo con tutti i dati e dopo i messaggi.
  Nessun ordine e nessun capitale: il portafoglio dell'agente non cambia. Un errore dell'ombra non ferma
  mai l'agente (ciclo che non solleva, e compito sorvegliato in `main.py`).
- Dati: le candele giornaliere e `ticker/24hr?type=MINI` (solo lettura, nella lista consentita).
- Nel registro prove dall'8/12/2026, dopo il merge della catena: id `C5-v1`, impronta propria in
  `registro_impronte.toml`, budget dei tentativi da 3 a 4, `trade_minimi = 30` (meno di 30 trade nel
  backtest = "non giudicabile": resta solo in ombra). Universo: il paniere mensile, scritto nelle regole e
  calcolato da `strategies/support_basket.py` (anch'esso nell'impronta: cambiare dimensione, soglie o
  esclusioni del paniere cambia la prova), che l'ombra importa.
- L'ombra simula l'ingresso pieno all'apertura del giorno dopo; le regole (e il backtest) entrano con un
  limit al bid che scade dopo 60 minuti. I numeri dell'ombra non sono quelli del backtest: servono a vedere
  i setup dal vivo, non a giudicare la strategia. Il backtest lento a pesi non lo prende (`frozen_candidates` tiene solo le strategie con
  `targets`): il suo backtest a trade arriva dopo i candidati 1 e 2.
- Test: `tests/test_ombra.py`.

## Sorgente dati live (`data/binance_live.py`) · tappa 1

Funding e open interest arrivano dal future perpetuo USDT di Binance anche quando lo spot
sara in EUR o USDC: sono un'informazione sul mercato, non un mercato su cui operare.

WebSocket pubblico Binance spot, stream combinati per simbolo: `bookTicker`, `aggTrade`,
`kline_1m`. Le candele 1h e 4h si costruiscono localmente dalle 1m. Funding e open interest
dei futures via REST pubblico ogni 5 minuti (sola lettura, nessuna chiave). Riconnessione
con attesa crescente; se il flusso di un simbolo tace per 60 secondi, evento `market_status`
e avviso Telegram dopo 2 minuti.

Connessione (8/12/2026): porta 443 (`wss://stream.binance.com:443`), perche su alcune reti la
9443 viene rallentata fino a far cadere la connessione ogni minuto; se una connessione cade entro
10 minuti si prova l'indirizzo di riserva `wss://data-stream.binance.vision` (stessi dati di
mercato), alternando. Ping ogni 20 s per tenere viva la connessione, senza chiuderla se il pong tarda (dal 9/12/2026: "1011 keepalive ping timeout" ripetuti su una rete di casa); Binance chiude lui dopo un minuto senza pong, e una connessione morta la riconosce il controllo delle candele qui sotto. Se a
connessione aperta da oltre 150 s la maggioranza delle coppie non riceve candele da 1 minuto chiuse da
150 s, il flusso arriva a gocce: la connessione si chiude e si riapre (una coppia sola ferma, per
esempio sospesa da Binance, resta al controllo per coppia). Il motivo di ogni caduta (tipo e
testo dell'errore, per esempio il codice di chiusura) va nel log e nell'evento `market_status`.
Book e candele ancora aperte in coda si uniscono per coppia (resta l'ultima versione) se il
motore resta indietro: la versione nuova prende il posto della prima in coda, quindi un book puo passare
davanti a trade arrivati dopo il vecchio (conta solo per i fill simulati, e solo sotto ritardo); un ritardo di oltre 5 s va nel log, al massimo una volta al minuto.
Avvisi: una riconnessione riuscita non manda messaggi (gli ingressi si fermano per coppia dopo 60 s
senza dati, come prima); messaggio se i dati mancano da oltre 3 minuti, e "ripristinata" solo dopo
quel messaggio; con 5 cadute in 10 minuti un solo messaggio "instabile", al massimo uno all'ora.
Coppie mute (dal 9/12/2026): gli ingressi della coppia si fermano subito dopo 60 s senza dati, ma il messaggio parte solo se il silenzio dura oltre 3 minuti; "dati ripresi" solo dopo quel messaggio.
Sospensione (dal 9/12/2026): su Windows, finche l'agente e acceso, `keep_awake` chiede al sistema di non sospendersi per inattivita (SetThreadExecutionState; lo schermo puo spegnersi, la richiesta decade alla chiusura). Se il controllo ogni 15 s riparte dopo oltre 90 s, il PC era sospeso o il programma fermo: la connessione si riapre subito e il motivo ("PC in sospensione ... per circa N minuti") va nel log e nel "Sono vivo". Rete di casa giu (DNS compreso): si riprova all'infinito, al massimo ogni 60 s.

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

All'avvio ogni strategia riceve lo storico pubblico necessario (1.000 candele del suo
intervallo, `WARMUP_CANDLES`, e 1.000 candele orarie per i gemelli), quindi decide subito senza
settimane di attesa. Con 1.000 candele gli indicatori coincidono con quelli calcolati su anni di
storia (test del warm-up, `tests/test_storico_iniziale.py`); con le 400 di prima la media di 30
giorni di A differiva fino a quasi l'1%.
Gli ingressi limit della strategia A si riprezzano al bid ogni 5 minuti fino alla scadenza;
B e C no (`chase_bid = False`): il loro limit resta dov'e finche scade.

Le decisioni su una candela si prendono alla sua chiusura: ordini, istanti e scadenze partono da li,
non dall'apertura del suo ultimo minuto.

Le strategie che usano funding, open interest o scambi implementano anche `on_market` (e,
se serve lo storico del funding, `warmup_market`). Un intento puo chiedere un target
parziale (`target_fraction`) e lo stop a pareggio dopo il target (`breakeven_after_target`):
il motore mette stop e target insieme all'ingresso, e dopo il target sposta lo stop della
parte restante al prezzo che copre le fee di entrata e di uscita. La quantita al target e la frazione
di tutto l'ingresso (`target_total`), meno quanto gia venduto al target: un ingresso che si completa
dopo un target parziale non la cambia. Quando il target e eseguito tutto, il resto dell'ingresso
ancora in attesa si cancella.

**B-v2 (funding_squeeze, candele 4h), scritta e congelata il 7/12/2026 prima di guardare risultati.**
Idea: sui perpetui chi e long paga di solito lo 0,01% ogni 8 ore; un funding sotto la norma della
moneta vuol dire short piu affollati del solito. Ingresso alla chiusura 4h completa se: l'ultimo
funding regolato e sotto lo 0,01% ed e fra il 20% piu basso dei regolamenti degli ultimi 30 giorni
(servono almeno 60 regolamenti); l'open interest e cresciuto di almeno il 3% rispetto a 24 ore prima
(dati con al massimo 2 ore di ritardo); la candela chiude sopra l'apertura e sopra il massimo della
candela 4h precedente. Limit al prezzo di chiusura, valido 2 ore, senza inseguimento. Stop 0,1% sotto
il minimo delle ultime 3 candele 4h, mai oltre il 4%. Meta a +2R, poi stop a pareggio. Il resto esce
alla prima chiusura 4h con funding previsto alla mediana dei 30 giorni o sopra, oppure dopo 72 ore.
All'avvio servono 30 giorni di regolamenti: il live ne chiede 200, il backtest e il ripasso a PC spento
danno gli ultimi 31 giorni (`FUNDING_DAYS`). Nota di metodo, scritta anche nel report: la regola e nata dopo
aver visto quanto spesso scattava B-v1 sui dati 2024-25, quindi per giudicarla conta soprattutto la verifica.
Frequenza stimata solo sui dati di sviluppo (luglio 2024 - giugno 2025, senza guardare i risultati):
43 segnali (SOL 20, BTC 17, ETH 6), 29 tenendone uno ogni 72 ore per moneta.

**Registro delle versioni.**
- B-v1 (due funding regolati di fila <= -0,01%, open interest +5% in 24 ore, candela verde): **scartata
  per insufficienza di segnali**. Due regolamenti di fila sotto la soglia capitano 0, 2 e 19 volte in un
  anno su BTC, ETH e SOL (luglio 2024 - giugno 2025), prima ancora degli altri filtri: non arriverebbe
  mai ai 50 trade del verdetto. Il report del primo lancio non conta: aveva il guasto dei prezzi.
- In coda, a bassa priorita: variante di A con filtro contro i mercati laterali (ATR relativo o ADX),
  sfidante in ombra senza capitale; da preregistrare prima di vedere i risultati, promossa solo se batte A-v1.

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
- Pause globali e per strategia sopravvivono al riavvio. Dopo uno stop d'emergenza si riparte in pausa (serve /riprendi).
  L'evento `stop` elenca le posizioni aperte in quel momento: se non erano ancora tutte chiuse, il motore chiude
  quelle (e non altre aperte dopo) al primo prezzo dopo il ripasso; fino ad allora /riprendi e rifiutato.
  Uno stop di un registro vecchio, senza elenco, non chiude niente.
- Una vendita parziale al target conta come tale: il target resta da completare, con lo stop iniziale. Un target
  completo passa sempre da `complete_target`, dal vivo e nella ripresa: se il PC si e spento fra l'ultimo fill del
  target e lo spostamento dello stop, il pareggio si rimette alla ripresa.
- I massimi nuovi finiscono nel registro (`peak`) al massimo una volta al minuto, oltre che negli eventi `equity`.
- I massimi e l'equity d'inizio giorno e settimana si rileggono dagli eventi `equity`.
- Gli ingressi in attesa non si riaprono. Stop e target delle posizioni aperte si rimettono.

Un registro incoerente, per esempio una vendita senza posizione, blocca l'avvio con un messaggio chiaro. Evento `restored` con il riassunto.

Messaggio d'avvio su Telegram: "avviato per la prima volta" se nel registro non c'e un avvio precedente,
altrimenti "riavviato", con il tempo da spento (dall'ultimo evento scritto), come si era chiusa l'ultima
sessione e patrimonio, posizioni e trade da cui riparte. Ogni sessione registra alla fine `shutdown`
(`normal` con Ctrl+C, `error` con il nome dell'errore, che arriva anche su Telegram); se manca, la
finestra e stata chiusa, il PC spento o il processo interrotto. avvia.bat non riavvia da solo e il lock
impedisce due agenti insieme: ogni messaggio d'avvio e un avvio a mano.

## Periodo a PC spento (`catchup.py`) · tappa 3

Stop e target sono simulati nel programma: a PC spento nessuno li esegue. All'avvio, dopo il
warm-up e prima dei dati dal vivo, il motore ripercorre le posizioni aperte sul periodo perso,
dall'ultimo evento registrato fino ad adesso, con le candele 1m pubbliche dell'exchange:
- apertura del minuto sotto lo stop: uscita all'apertura; minimo allo stop o sotto: uscita allo stop;
- massimo strettamente sopra il target: vendita al target; stop e target nello stesso minuto: conta lo stop;
- uscite di regola e a tempo: copie delle strategie, scaldate fino allo spegnimento, ricevono le candele
  1h e 4h del periodo (B riceve i funding regolati, il previsto non ha storico); l'uscita si esegue
  alla chiusura della candela che la decide;
- gli ingressi persi non si inventano, e un ingresso in attesa resta nascosto al ripasso (si esegue
  solo dal vivo); i rischi di giornata non si applicano al periodo ricostruito;
- servono tutti i minuti del periodo: minuti mancanti o una risposta vuota non sono una ricostruzione
  (`IncompleteData`), si ritenta. Si accetta un buco solo se sono gli stessi minuti (moneta e minuto) per
  3 tentativi di fila senza errori in mezzo, e se per ogni moneta valgono al massimo l'1% dei suoi minuti a
  PC spento: e un vuoto nei dati dell'exchange. Il conteggio sta nel registro (`catch_up_failed` con `gap`),
  il riassunto dichiara i minuti mancanti e Telegram avvisa con le posizioni coinvolte;
- gli ultimi 2 minuti possono non essere ancora pubblicati: il ripasso arriva fin dove i minuti ci sono
  senza interruzioni (`covered_until`), registra il resto come da ricontrollare e lo ritenta dopo 2
  minuti, in silenzio (se mancano ancora diventa un ripasso fallito come gli altri);
- si ripercorre solo il tratto verificato (fino a `covered_until`), e un riavvio riparte da li; dopo il
  ripasso tornano book, orologio e prezzi di valutazione dal vivo;
- gli ingressi in attesa e gli ordini delle posizioni aperte dopo restano fuori anche dal book delle
  uscite di regola; dopo si rimettono solo gli ordini non cancellati nel frattempo.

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

Nel backtest il gemello e un altro (`backtest/twins.py`, cambiato dopo il primo risultato e dichiarato
nel report): si calcola a fine lancio, entra in un minuto a caso di tutto il periodo (seme per trade),
stessa moneta e stessa durata arrotondata al minuto, maker all'entrata e taker all'uscita. I trade aperti
prima del periodo tenuto da parte pescano solo da prima, gli altri solo da dopo, con entrata e uscita su
minuti presenti nei dati e dentro la loro parte. Ogni gemello finisce nel registro del lancio
(`twin_minute`: seme, istanti, prezzi, rendimento, versione del metro). I minimi di trade dei verdetti
contano solo i trade con gemello.

Taratura del p (`twins.calibrate`): 200 strategie finte con gli stessi trade della vera spostati tutti
insieme di un tempo a caso (stessi ammassi, nessuna scelta di tempo), ognuna con i suoi gemelli. Il report
dice quante danno p sotto il 10%; la soglia usata e il 10° percentile dei loro p, al massimo 0,10.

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
- Periodo dal 1/7/2024 al 31/8/2026, con 170 giorni di storico prima (le 1.000 candele 4h del warm-up).
  Sviluppo fino al 30/6/2025, verifica dopo; risultati anche per semestre.
- **Periodo tenuto da parte:** dal 1/9/2026 (fissato il 7/12/2026, prima di leggere qualsiasi report
  valido) i dati restano chiusi. Il lancio normale si ferma prima; `verdetto_finale.bat`
  (`--verdetto-finale`) li apre, una volta, dopo il report normale. I numeri principali sono esattamente
  quelli del lancio normale: trade chiusi prima del 1/9/2026, patrimonio, drawdown, pause e segnali fino a
  li. Nel periodo nuovo contano i trade aperti dal 1/9; quelli a cavallo non contano in nessuno dei due e
  il report li dichiara. Il periodo nuovo ha la sua riga e puo solo confermare il live (vantaggio sui gemelli con almeno
  5 trade) o toglierlo. Il verdetto finale parte dal verdetto del report normale salvato (valido, stesse
  versioni, stesso paniere, fermo al 1/9/2026): senza, non parte; se i numeri rifatti non coincidono lo
  dichiara. Durante il lancio non stampa il patrimonio dei mesi tenuti da parte. `lanci.json` registra
  ogni lancio prima di scaricare e simulare (anche quelli interrotti restano, "iniziato") e conta le
  aperture: dalla seconda il report avverte che non e piu una prova pulita.
- **Paniere di luglio 2024** (`universe.py`): le monete di ogni strategia sono le prime N per volume in
  USDT a giugno 2024 fra tutte le coppie dell'archivio (anche quelle tolte dopo), escluse le monete
  agganciate a una valuta o a un bene (meno del 5% fra minimo e massimo a giugno), le copie (WBTC,
  WBETH, BETH), l'oro (PAXG), i token a leva e le monete non quotate per tutto dicembre 2023; N e il
  numero di monete in configurazione; per B solo monete con il perpetuo. Risultato in
  `data/backtest/paniere-2024-07.json` e nel report, accanto alle monete di oggi. Per A: BTC, ETH, SOL,
  PEPE, BNB, PEOPLE (oggi in configurazione: BTC, ETH, SOL, BNB, XRP, LINK).
- **Controlli di coerenza** (`coherence.py`): un report che non li passa non da verdetti ("non valido",
  con i motivi). Bloccano: meno del 95% dei minuti per una coppia, un salto oltre il 20% fra due minuti,
  un'esecuzione fuori dal minimo-massimo dell'ora della sua coppia, un trade sotto -25%, patrimonio
  finale che non torna con i trade, pausa che riscatta subito dopo la ripresa 3 volte, funding o open
  interest quasi assenti per B, errori del motore durante il lancio (eventi `error`). La riconciliazione
  conta anche quanto gia realizzato dalle posizioni ancora aperte con vendite parziali, e il patrimonio
  finale e quello del motore a fine lancio. Avvisi: minuti o dati di funding incompleti, quasi tutti i segnali
  respinti per lo stesso motivo. Il report mostra anche il comprare e tenere di ogni moneta.
- **Guasto del primo lancio:** in `HistoricalSource.events` la coppia di ogni minuto veniva letta solo
  al consumo, cioe sempre l'ultima (XRP): tutte le monete arrivavano come XRP. Da li il trade a -97%,
  le 82 pause e B e C senza dati. Corretto con `_tagged` e coperto da `tests/test_avvocato_backtest.py`.
- Se data.binance.vision non risponde, gli stessi file arrivano dalla copia ufficiale dell'archivio su
  S3 (stesso CHECKSUM).
- Stesso motore del live: `HistoricalSource` produce gli stessi eventi (book con spread per moneta,
  scambi, candele 1m, funding orario); nel minuto apertura, minimo e massimo nell'ordine peggiore
  (minimo prima se il bid al minimo tocca uno stop, altrimenti massimo prima; si decide dopo i fill
  dell'apertura), chiusura. Gli eventi di tutte
  le monete dello stesso minuto vanno in ordine di tempo: l'orologio non torna indietro. Il registro porta gli istanti storici (orologio che segue i dati), in un file a parte.
- Differenze dichiarate: dopo una pausa per drawdown riprende da solo il lunedi, con la stessa regola di
  /riprendi (il drawdown si misura di nuovo dalla ripresa);
  il funding previsto e l'ultimo regolato.
- Report HTML autonomo senza script, servito anche dalla dashboard su `/backtest` con una CSP propria;
  JSON con tutti i numeri; CSV dei segnali per la prova di Kronos; `lanci.json` conta le ripetizioni.
- Verdetto (criteri fissati prima): meno di 50 trade con gemello sospesa; non batte i gemelli scartata; p a blocchi
  settimanali sotto 0,10 e vantaggio in almeno meta dei semestri con 5+ trade: al live con aspettativa.
Seguiti Codex della PR 24:
- Registro dei lanci con un blocco del sistema operativo (liberato da solo se il processo viene ucciso) e
  scrittura atomica (file temporaneo poi sostituito). Il nome del lancio si sceglie sotto blocco, contro i
  file e contro i lanci gia registrati: due lanci nello stesso secondo non lo condividono.
- Fine di un lancio normale: nel registro il nome del report e la sua impronta sha256. Il verdetto finale
  prende il primo report valido nell'ordine dei lanci, solo se ha ancora quell'impronta.
- Impronta della configurazione: anche l'ordine delle strategie (il motore lo usa) e la versione del motore.
- Broker: un ordine a mercato non si esegue su un book piu vecchio dell'ordine (in coda da prima dello stop
  d'emergenza), e un book "dal futuro" non conta come fresco.

## Controlli della catena di misura (`checks.py`, `tests/test_controlli.py`) · fase 1

- **Warm-up:** `warmup_check` confronta la stessa finestra di candele dopo storici di lunghezza diversa;
  indicatori entro lo 0,01% e segnali identici fra 1.000 e 3.000 candele per A, B e C. Con 400 il
  controllo fallisce sulla media di A (prova che il controllo funziona).

- **Anti-dati-futuri:** per A, B, C e per l'aggregatore di candele, le decisioni fino a un taglio t
  restano identiche se il futuro dopo t sparisce o viene alterato (prezzi, flussi, funding, OI),
  con e senza posizione aperta. Una strategia truccata che guarda la candela successiva viene scoperta.
- **Controllo positivo:** mercato costruito con un rialzo del 3% dopo ogni 00:00 e 12:00 UTC; la catena
  intera (motore, rischio, broker paper, portafoglio, gemelli, metriche) deve misurare un vantaggio
  netto sopra l'1,5% per trade contro i gemelli, con p per trade sotto 0,001.
- **Controllo negativo:** passeggiata casuale con ingressi ogni 4 ore e uscita dopo 2: ogni trade deve
  rendere esattamente il movimento del prezzo medio meno commissioni e spread, e non battere i gemelli.
- **Mutazioni:** commissioni a zero e gemelli presi nell'ora del trade devono far fallire i controlli.

## Messaggio quotidiano "sono vivo" (`daily.py`)

Ogni mattina dalle 8 (ora del PC), al primo prezzo, l'agente manda su Telegram: stato (attivo, in pausa,
strategie in pausa), patrimonio e variazione delle ultime 24 ore, posizioni aperte, trade chiusi nelle
ultime 24 ore con il netto, monete con i dati fermi, conteggio degli eventi notevoli (pause, riprese,
errori, ricostruzioni fallite). Parte con i prezzi: se i dati si fermano, si ferma anche lui, e il
silenzio e il segnale. Ogni invio entra nel registro (`daily_summary`): dopo un riavvio non si ripete.
All'avvio aspetta il primo prezzo di tutte le monete, al massimo 10 minuti. Acceso solo dal vivo.

## /riprendi

Toglie la pausa dell'agente e quelle delle singole strategie (prima quelle delle strategie restavano), e
azzera i massimi: il drawdown si misura di nuovo dalla ripresa, altrimenti la regola che ha messo in pausa
scatterebbe subito. I nuovi massimi sono nell'evento `resume`, e la ripresa dopo un riavvio ne tiene conto.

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

## Backtest di sviluppo del candidato 5 (`backtest/c5.py`, `backtest_c5.bat`)

- Regole del backtest scritte in `[backtest_c5]` del registro prove prima di qualsiasi corsa (fuori dall'impronta):
  candele giornaliere dell'archivio Binance (file mensili 1d) dal 1/7/2019, sviluppo 2020-01-01 -> 2026-09-01; tutte
  le coppie in USDT presenti allora, comprese quelle tolte (elenco dall'archivio, mesi presenti per coppia in
  `data/storico/c5-mesi.json`); il paniere del mese con `choose_basket` e i setup con `SupportReclaim`, i file
  dell'impronta di C5-v1.
- Trade come l'ombra (ingresso all'apertura del giorno dopo il ritest, ricontrollato; poi apertura, stop prima
  dell'obiettivo, 30 giorni); fee 10 e 25 bp e mezzo spread; Risk Manager (0,75%, cassa, rischio aperto 4%,
  obiettivo 6 volte i costi, pause con ripresa il lunedi, limite settimanale). Un giorno mancante con un trade
  aperto chiude allo stop; dopo un'uscita la moneta non rientra lo stesso giorno. Un file dell'archivio non
  scaricato (dopo un secondo tentativo) ferma la corsa. Registro dei lanci e report con le impronte di C5-v1, di
  `c5.py` e di `[backtest_c5]`.
- Soglie: almeno 30 trade (altrimenti "non giudicabile"), profitto a 10 bp, al massimo -3% l'anno a 25 bp, Sharpe e
  drawdown contro il paniere del mese tenuto con la quota media della strategia, ogni moneta con trade tolta una
  alla volta senza versioni negative, R medio positivo, anno per anno 4 su 7. Mai file dei mesi tenuti da parte.

## Seguiti Codex su C1 dal vivo (9/12/2026, motore "2026-12-09-seguiti-codex")

- Un LIMIT d'ingresso non si esegue con uno scambio precedente al suo invio (gli obiettivi rimessi dopo un
  riavvio restano eseguibili nel ripasso). Senza la chiusura completa di ieri una strategia a pesi non segna il
  giorno come deciso: storico ogni 5 minuti fino alle 06:05 UTC, poi si decide con quello che c'e. Un book nuovo
  sblocca la coppia ferma per dati; gli status non si scartano mai a coda piena; il watchdog non si spegne per un
  errore di chiusura.
- Sviluppo e mesi tenuti da parte di C1 sono stati provati con il motore "2026-12-08-pesi"; la carta dal vivo
  gira con questa versione (cambia solo l'esecuzione degli ingressi nel minuto e i giorni senza storico).
- Non corretti, dichiarati: riduzione del mandato calcolata sul patrimonio prima del fill (weights.py e
  nell'impronta di C1); stop toccati durante una caduta di rete a programma acceso (corretto sotto); buco
  di storico permanente, riavvio fra le 00:05 e le 01:05, piu messaggi per un guasto.
- Dal motore "2026-12-15-residuo-ingresso": un acquisto a pesi cancellato perche la coppia e muta torna da
  inviare quando i dati riprendono, se l'ora utile della decisione non e finita. Si compra solo il residuo (la
  parte gia eseguita e posizione, con il suo stop) e il registro scrive `weight_requeued`. Dopo l'ora utile
  resta saltato, come prima.
- Dal motore "2026-12-15-ripasso-riconnessione": dopo una caduta della connessione ai dati a programma acceso
  (almeno un minuto, con posizioni aperte) i minuti persi si ripassano come il periodo a PC spento: dall'ultimo
  prezzo visto delle monete in posizione fino alla riconnessione, prima del primo evento dal vivo successivo.
  Stop e target scattano sui minuti 1m ("(ricostruito)"); gli acquisti della decisione aspettano il ripasso. Se
  lo storico non arriva si avvisa una volta e si ritenta ogni 15 minuti; registro: `live_gap`. Le monete mute da
  sole, con la connessione su, non si ripassano.

## Candidato 5 a occhio (`backtest/c5_charts.py`, `grafici_c5.bat`)

- Controllo visivo, senza rete: legge l'ultimo `data/backtest/c5-<data>-trade.json` e le candele gia in
  `data/storico`, sceglie 10 trade chiusi (meta vincenti e meta perdenti, seme = nome del file) e li disegna su
  grafico giornaliero con i livelli della strategia: finestra del supporto e giorno che fissa S, linea S,
  rottura, D, riconquista, ritest, ingresso, stop, obiettivo e uscita.
- La strategia si rifa con una sottoclasse che si ricorda solo le date del setup: il file congelato di C5-v1
  non cambia, e un test controlla che i ritest siano gli stessi. Non cambia regole, registro o risultati.

## C1 su carta (`attiva_c1.bat`, `src/agent/attiva_c1.py`)

- C1-v1 promosso dal 9/12/2026 (soglie di sviluppo e mesi tenuti da parte superati); A-v1, B e C spente (solo
  uscite). C1 gira da solo con tutto il budget, come nel backtest.
- `attiva_c1.bat` (scelta di Alessandro: partenza pulita): ad agente spento (lock dell'istanza) e senza posizioni
  aperte (controllate su una copia del registro), sposta data/events.sqlite3 e i suoi file in
  data/prima-di-c1-<data>/, copia config.toml e cambia solo le righe budget (C1 a 1, le altre a 0), aggiungendo
  [strategies.trend_cassa] se manca. Prima di scrivere controlla che dal vivo apra posizioni solo C1, con budget 1
  e 2 posizioni. Altrimenti non cambia nulla.
- Strategie spente o a budget zero: niente pausa per drawdown (non aprono nulla), pannello Telegram senza
  divisione per zero.

## Candidato 3 · paniere a rottura dei massimi (`backtest_c3.bat`, tentativo 3, 15/12/2026)

- Scelta di Alessandro del 15/12/2026: i 2 tentativi rimasti vanno al candidato 3 e poi al candidato 6. Budget del
  registro da 4 a 5 (C1, A-v2, C5, C3 e C6).
- Prova C3-v1 congelata prima di qualsiasi corsa: `strategies/breakout_basket.py` (sotto-sistemi a 20, 60 e 120
  giorni, stop a meta del canale che non scende mai, peso = attivi/3 x 17,5% x min(1, 60%/sigma_60)) e
  `strategies/rotating_basket.py` (le 10 monete con il volume mediano a 30 giorni piu alto, come erano a quella
  data). Mandato al 70% con `weights.plan`, come C1.
- Backtest di sviluppo (`backtest/c3.py`, regole in [backtest_c3] del registro): candele giornaliere
  dell'archivio di Binance dal 1/1/2019, tutte le coppie in USDT comprese quelle tolte dopo; esecuzione
  all'apertura del giorno dopo la decisione, stop d'emergenza sui minimi del giorno; soglie di sviluppo comuni,
  anno per anno come C1, togliendo una moneta alla volta dal paniere di ogni giorno. Teoria: investe meno con
  BTC sotto la SMA200 che sopra. Meno di 30 aperture: non giudicabile.
- Esame dopo lo sviluppo: carta dal vivo di almeno 3 mesi con la regola di passaggio scritta prima. Il motore
  dal vivo non segue ancora un paniere a rotazione (oggi le monete sono fisse in config.toml): si aggiunge solo
  se C3-v1 supera lo sviluppo.

## Candidato 6 · trend al ribasso con short sui perpetui (`backtest_c6.bat`, tentativo 4, 15/12/2026)

- Scelta di Alessandro del 15/12/2026: il progetto passa da solo spot a spot piu futures, solo per questa prova.
  Prima di denaro vero va verificato l'accesso ai futures dall'Italia.
- Prova C6-v1 congelata prima di qualsiasi corsa: `strategies/trend_short.py`, C1 rovesciato. Peso short = 35% x
  (1 - s) x f, con s e f come C1, sul perpetuo in USDT di BTC ed ETH. Leva al massimo 1, stop d'emergenza 25% sopra
  il prezzo medio di vendita, funding come flusso di cassa vero. Tetti e soglia con `weights.plan` sulla grandezza
  dell'esposizione. Con lei il budget di 5 prove e pieno.
- Backtest di sviluppo (`backtest/c6.py`, regole in [backtest_c6]): segnale sulle candele spot, esecuzione e valore
  sulle candele giornaliere dei perpetui, funding dall'archivio. Soglie comuni, anno per anno, una corsa con
  solo BTC e una con solo ETH. Benchmark: lo short passivo alla stessa quota media (debole negli anni di rialzo,
  dichiarato). Teoria: piu short con BTC sotto la SMA200 che sopra.
- Il motore dal vivo non sa ancora vendere short (dati dei perpetui, margine, funding): si aggiunge solo se C6-v1
  supera lo sviluppo, prima dell'esame su carta di almeno 3 mesi.
