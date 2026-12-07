@echo off
rem Verdetto finale: apre anche gli ultimi mesi tenuti da parte. Una volta sola, dopo il report normale.
setlocal
cd /d "%~dp0"
title Verdetto finale del backtest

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

rem 5. Conferma: il periodo tenuto da parte vale come prova solo la prima volta che si apre.
echo.
echo VERDETTO FINALE. Questo apre gli ultimi mesi di dati, tenuti da parte apposta.
echo Vale come prova pulita solo la prima volta: fallo dopo aver letto il report normale
echo di backtest.bat, e senza cambiare le strategie dopo averlo visto.
echo.
set /p OK=Scrivi SI e premi Invio per continuare: 
if /i not "%OK%"=="SI" (
    echo Annullato: nessun dato aperto.
    pause
    exit /b 0
)
echo.
echo Verdetto finale in corso. Puo richiedere da mezz'ora a un'ora: lascia aperta questa finestra.
echo.
".venv\Scripts\python.exe" -m agent.backtest.run config\config.toml --verdetto-finale
echo.
echo Fatto. Il report e anche nella dashboard, alla voce Backtest.
pause
