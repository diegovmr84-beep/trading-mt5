#!/bin/bash
# Abre o painel. Rode na pasta currency-strength-ea:  bash mac/abrir_painel.sh [opções]
# Ex.: bash mac/abrir_painel.sh --daily-loss 50 --max-trades 10
cd "$(dirname "$0")/.."
if [ ! -d .venv ]; then echo "Rode primeiro: bash mac/instalar.sh"; exit 1; fi
source .venv/bin/activate
[ -f "$HOME/.exness/config.sh" ] && source "$HOME/.exness/config.sh"
if [ ! -s "$HOME/.exness/exness_key.txt" ]; then
  echo "O arquivo ~/.exness/exness_key.txt está vazio: cole a chave privada nele e salve."
  open -e "$HOME/.exness/exness_key.txt"; exit 1
fi
python -m scripts.exness_check || { echo "Conexão falhou: veja a mensagem acima."; exit 1; }
(sleep 6; open "http://127.0.0.1:8765") &
echo "Painel em http://127.0.0.1:8765  (para parar: Ctrl+C)"
python -m scripts.live_dashboard "$@"
