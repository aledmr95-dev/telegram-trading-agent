@echo off
rem Verdetto finale delle strategie lente: apre i mesi tenuti da parte, UNA VOLTA SOLA, per il solo vincitore.
setlocal
cd /d "%~dp0"
title Verdetto finale delle strategie lente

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

rem 5. Verdetto finale: prova, periodo, costi e benchmark scritti in registro_prove.toml prima di aprire.
echo.
echo VERDETTO FINALE: apre i mesi tenuti da parte (dal 1/9/2026) per la prova scritta nel registro.
echo Si fa UNA VOLTA SOLA: un secondo lancio si rifiuta, anche se questo viene interrotto.
echo Se non vuoi aprirli adesso, chiudi questa finestra.
echo.
pause
".venv\Scripts\python.exe" -m agent.backtest.slow_final config\config.toml
set ESITO=%errorlevel%
echo.
if "%ESITO%"=="0" (
    echo Fatto. Il report si apre nel browser; e anche in data\backtest, file verdetto-lenti-*.html
) else if "%ESITO%"=="3" (
    echo Report scritto ma NON VALIDO: controlli di coerenza falliti, leggi il report in data\backtest.
) else (
    echo Il verdetto non e partito o non e andato a buon fine (codice %ESITO%^): leggi i messaggi qui sopra.
)
pause
exit /b %ESITO%
