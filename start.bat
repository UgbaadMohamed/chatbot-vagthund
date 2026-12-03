@echo off
rem Nordrist + Vagthund: dobbeltklik for at starte (Windows).
rem Foerste gang installeres pakkerne automatisk (kraever internet).
cd /d "%~dp0"
chcp 65001 >nul

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo Python mangler. Hent det paa https://www.python.org/downloads/ og saet flueben i "Add python.exe to PATH".
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Laver et virtuelt miljoe ^(.venv^) ...
  %PY% -m venv .venv
  if errorlevel 1 (
    echo Kunne ikke lave .venv. Du skal bruge Python 3.10 eller nyere.
    pause
    exit /b 1
  )
)
if not exist ".venv\.installeret" (
  echo Installerer pakker ^(flask, anthropic, python-dotenv^) ...
  ".venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
  ".venv\Scripts\python.exe" -m pip install --quiet -r requirements.txt
  if errorlevel 1 (
    echo Installationen fejlede. Tjek internetforbindelsen.
    pause
    exit /b 1
  )
  echo ok> ".venv\.installeret"
)

".venv\Scripts\python.exe" -m web.server %*
pause
