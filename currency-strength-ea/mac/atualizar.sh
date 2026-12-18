#!/bin/bash
# Baixa a versão mais nova do painel e substitui os arquivos do projeto.
# Mantém o ambiente (.venv), o diário (data/) e a sua chave (~/.exness, fora do projeto).
# Rode na pasta currency-strength-ea:  bash mac/atualizar.sh
set -e
cd "$(dirname "$0")/.."
BRANCH="claude/wonderful-mayer-t0ed3u"
URL="https://github.com/diegovmr84-beep/trading-mt5/archive/refs/heads/$BRANCH.zip"
TMP="$(mktemp -d)"
echo "Baixando a versão nova..."
curl -fsSL -o "$TMP/painel.zip" "$URL"
unzip -q "$TMP/painel.zip" -d "$TMP"
NEW="$(find "$TMP" -maxdepth 2 -type d -name currency-strength-ea | head -1)"
if [ -z "$NEW" ]; then echo "Não achei a pasta no arquivo baixado."; exit 1; fi
(cd "$NEW" && tar cf - --exclude "./.venv" --exclude "./data" .) | tar xf -
rm -rf "$TMP"
if [ -d .venv ]; then
  source .venv/bin/activate
  pip install -q -r requirements.txt
fi
echo "Atualizado. Para abrir:  bash mac/abrir_painel.sh"
