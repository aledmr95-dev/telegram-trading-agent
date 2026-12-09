@echo off
rem Trade del candidato 5 su grafico giornaliero, per controllare a occhio i supporti scelti dal codice. Niente rete.
setlocal
cd /d "%~dp0"
title Candidato 5 a occhio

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

rem 4. Grafici: usa il file dei trade dell'ultimo backtest e le candele gia scaricate in data\storico.
echo.
echo Disegno 10 trade del backtest del candidato 5 (meta vincenti, meta perdenti) con i livelli del codice.
echo.
".venv\Scripts\python.exe" -m agent.backtest.c5_charts
set ESITO=%errorlevel%
echo.
if "%ESITO%"=="0" (
    echo Fatto. La pagina si apre nel browser; e anche in data\backtest, file grafici-c5-*.html
) else (
    echo Non sono riuscito a disegnare i grafici (codice %ESITO%^): leggi i messaggi qui sopra.
)
pause
exit /b %ESITO%
