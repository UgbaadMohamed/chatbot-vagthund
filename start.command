#!/bin/bash
# Nordrist + Vagthund: dobbeltklik for at starte (Mac).
# Første gang installeres pakkerne automatisk (kræver internet), derefter går det hurtigt.
cd "$(dirname "$0")" || exit 1

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 mangler. Hent det på https://www.python.org/downloads/ og prøv igen."
  read -r -p "Tryk Enter for at lukke..."; exit 1
fi
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "Du skal bruge Python 3.10 eller nyere. Du har: $(python3 --version)"
  read -r -p "Tryk Enter for at lukke..."; exit 1
fi

if [ ! -x .venv/bin/python ]; then
  echo "Laver et virtuelt miljø (.venv) ..."
  python3 -m venv .venv || { read -r -p "Kunne ikke lave .venv. Tryk Enter..."; exit 1; }
fi
if [ ! -f .venv/.installeret ] || [ requirements.txt -nt .venv/.installeret ]; then
  echo "Installerer pakker (flask, anthropic, python-dotenv) ..."
  .venv/bin/python -m pip install --quiet --upgrade pip
  .venv/bin/python -m pip install --quiet -r requirements.txt && touch .venv/.installeret \
    || { read -r -p "Installationen fejlede. Tjek internetforbindelsen. Tryk Enter..."; exit 1; }
fi

.venv/bin/python -m web.server "$@"
