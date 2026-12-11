#!/bin/bash
# Abre o painel. Rode na pasta currency-strength-ea:  bash mac/abrir_painel.sh [opções]
# Ex.: bash mac/abrir_painel.sh --daily-loss 50 --max-trades 10
# Se a API da Exness estiver configurada e respondendo, usa a Exness (com dados da conta).
# Senão, usa a fonte pública (OKX + Yahoo): sem conta, sem chave.
cd "$(dirname "$0")/.."
if [ ! -d .venv ]; then echo "Rode primeiro: bash mac/instalar.sh"; exit 1; fi
source .venv/bin/activate
SOURCE="public"
if [ -f "$HOME/.exness/config.sh" ] && [ -s "$HOME/.exness/exness_key.txt" ]; then
  source "$HOME/.exness/config.sh"
  if python -m scripts.exness_check; then
    SOURCE="exness"
  else
    echo
    echo "A API da Exness não respondeu (veja acima). Abrindo com a FONTE PÚBLICA (OKX + Yahoo)."
  fi
fi
# abre o navegador só quando o painel já responder (até 3 min, o Mac pode ser lento)
(for i in $(seq 1 90); do
   if curl -s -o /dev/null http://127.0.0.1:8765/api/snapshot; then open "http://127.0.0.1:8765"; exit 0; fi
   sleep 2
 done) &
echo "Painel em http://127.0.0.1:8765  (fonte: $SOURCE; para parar: Ctrl+C)"
python -m scripts.live_dashboard --source "$SOURCE" "$@"
