#!/bin/bash
# Instalação única do painel no Mac. Rode na pasta currency-strength-ea:  bash mac/instalar.sh
# Não pede nem lê a chave privada da Exness: ela fica num arquivo que só você edita.
set -e
cd "$(dirname "$0")/.."

PY=""
for c in python3.13 python3.12 python3.11 python3.10; do
  if command -v "$c" >/dev/null 2>&1; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "Não achei Python 3.10 ou mais novo."
  echo "Instale o Python 3.12 de https://www.python.org/downloads/macos/ e rode este script de novo."
  exit 1
fi
echo "Usando $($PY --version)"

echo "1/4 Criando o ambiente do projeto (.venv)..."
[ -d .venv ] || "$PY" -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip -q
echo "2/4 Instalando pacotes (pode levar alguns minutos)..."
pip install -q -r requirements.txt

echo "3/4 Preparando a pasta da chave da Exness (~/.exness)..."
mkdir -p "$HOME/.exness" && chmod 700 "$HOME/.exness"
KEY="$HOME/.exness/exness_key.txt"
[ -f "$KEY" ] || : > "$KEY"
chmod 600 "$KEY"

echo "4/4 API da Exness (opcional). Sem ela o painel usa a fonte pública (OKX + Yahoo)."
read -r -p "  Identificador da API key (Enter para pular): " APIKEY
if [ -z "$APIKEY" ]; then
  echo
  echo "Pronto, sem a Exness. Para abrir o painel:  bash mac/abrir_painel.sh"
  exit 0
fi
read -r -p "  Endereço do widget DNS (Gateway): " GATEWAY
read -r -p "  Número da conta de trading: " ACCOUNT
CONF="$HOME/.exness/config.sh"
cat > "$CONF" <<FIM
export EXNESS_API_KEY="$APIKEY"
export EXNESS_PRIVATE_KEY_FILE="$KEY"
export EXNESS_GATEWAY="$GATEWAY"
export EXNESS_ACCOUNT_ID="$ACCOUNT"
FIM
chmod 600 "$CONF"

echo
echo "Pronto. Falta só colar a chave privada (os 128 caracteres) no arquivo que vai abrir agora."
echo "Cole, salve (Cmd+S) e feche. Depois rode:  bash mac/abrir_painel.sh"
open -e "$KEY"
