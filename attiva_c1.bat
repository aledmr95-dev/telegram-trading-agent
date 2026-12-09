@echo off
rem Mette il candidato 1 (C1-v1) su carta nell'agente: cambia config\config.toml una volta. Capitale solo virtuale.
setlocal
cd /d "%~dp0"
title Candidato 1 su carta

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

rem 5. C1 al 100% del budget, le altre strategie a zero (solo uscite). Copia di sicurezza della configurazione.
echo.
".venv\Scripts\python.exe" -m agent.attiva_c1 config\config.toml
set ESITO=%errorlevel%
echo.
if "%ESITO%"=="0" (
    echo Ora chiudi l'agente se e acceso e riavvialo con avvia.bat.
) else (
    echo Non e andato a buon fine (codice %ESITO%^): leggi i messaggi qui sopra.
)
pause
exit /b %ESITO%
