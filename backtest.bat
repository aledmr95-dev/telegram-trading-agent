@echo off
rem Backtest delle strategie con doppio clic. Capitale solo virtuale, dati pubblici.
setlocal
cd /d "%~dp0"
title Backtest delle strategie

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

rem 5. Backtest: la prima volta scarica i dati storici pubblici (qualche centinaio di MB).
echo.
echo Backtest in corso. Puo richiedere da mezz'ora a un'ora: lascia aperta questa finestra.
echo L'agente puo restare acceso: il backtest usa un registro separato.
echo.
".venv\Scripts\python.exe" -m agent.backtest.run config\config.toml
echo.
echo Fatto. Il report e anche nella dashboard, alla voce Backtest.
pause
