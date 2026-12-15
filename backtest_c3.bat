@echo off
rem Backtest di sviluppo del candidato 3 (paniere a rottura dei massimi). Capitale solo virtuale, dati pubblici.
setlocal
cd /d "%~dp0"
title Backtest del candidato 3

rem 1. Python
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
    where python >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo Python non trovato. Installalo da https://www.python.org/downloads/
    echo e durante l'installazione spunta "Add python.exe to PATH".
    pause
    exit /b 1
)

rem 2. Ambiente virtuale, creato solo la prima volta
if not exist ".venv\Scripts\python.exe" (
    echo Preparo l'ambiente Python, solo al primo avvio...
    %PY% -m venv .venv
    if errorlevel 1 (
        echo Creazione dell'ambiente non riuscita.
        pause
        exit /b 1
    )
)

rem 3. Dipendenze: installa o aggiorna, in silenzio se gia a posto
echo Controllo le dipendenze...
".venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -e .
if errorlevel 1 (
    echo Installazione delle dipendenze non riuscita. Controlla la connessione.
    pause
    exit /b 1
)

rem 4. Configurazione: copia l'esempio se manca
if not exist "config\config.toml" (
    copy /y "config\config.example.toml" "config\config.toml" >nul
    echo Creata config\config.toml con i valori predefiniti.
)

rem 5. Backtest del candidato 3: scarica le candele giornaliere mancanti di tutte le coppie in USDT dal 2019.
echo.
echo Backtest del candidato 3 dal 2020 al 31/8/2026, a 10 e 25 bp e togliendo una moneta alla volta.
echo Controlla l'archivio e scarica le candele giornaliere che mancano (quelle del candidato 5 restano buone,
echo in piu solo il primo semestre 2019). La simulazione richiede circa mezz'ora: lascia la finestra aperta.
echo L'agente puo restare acceso: il backtest usa file separati. I mesi dal 1/9/2026 restano chiusi.
echo.
".venv\Scripts\python.exe" -m agent.backtest.c3 config\config.toml
set ESITO=%errorlevel%
echo.
if "%ESITO%"=="0" (
    echo Fatto. Il report si apre nel browser; e anche in data\backtest, file c3-*.html
) else if "%ESITO%"=="3" (
    echo Report scritto ma NON VALIDO: controlli di coerenza falliti, leggi il report in data\backtest.
) else (
    echo Il backtest non e andato a buon fine (codice %ESITO%^): leggi i messaggi qui sopra.
)
pause
exit /b %ESITO%
