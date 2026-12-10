"""Teste rápido da conexão com a Trader API da Exness (só leitura).

    python -m scripts.exness_check

Lê as variáveis EXNESS_API_KEY, EXNESS_PRIVATE_KEY_FILE, EXNESS_GATEWAY e
EXNESS_ACCOUNT_ID, descobre o Access Point da conta e mostra: saldo, limites,
e quais ativos do painel existem na conta (com o nome exato na corretora).
Não imprime a chave nem nada que a derive.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from src.exness_api import ExnessClient  # noqa: E402
from src.live_assets import DEFAULT_WATCHLIST, resolve_symbol  # noqa: E402


def main() -> int:
    try:
        client = ExnessClient.from_env(cache_dir=os.path.dirname(config.DB_PATH))
    except Exception as exc:
        print(f"[1/4] Configuração: FALHOU — {exc}")
        return 1
    print("[1/4] Configuração: ok (chave carregada do arquivo)")
    try:
        print(f"[2/4] Access Point: {client.access_point()}")
    except Exception as exc:
        print(f"[2/4] Access Point: FALHOU — {exc}\n      Confira EXNESS_GATEWAY (widget DNS do Key Management) e EXNESS_ACCOUNT_ID.")
        return 1
    try:
        acc = client.account()
        keep = {k: acc.get(k) for k in ("currency", "balance", "equity", "margin", "leverage") if k in acc}
        print(f"[3/4] Conta: {keep or acc}")
    except Exception as exc:
        print(f"[3/4] Conta: FALHOU — {exc}\n      401/403 = chave errada, expirada, sem escopo Trading ou sem esta conta marcada.")
        return 1
    try:
        avail = client.instruments()
        names = [i if isinstance(i, str) else (i.get("instrument") or i.get("name") or "") for i in avail]
        print(f"[4/4] Ativos da conta: {len(names)}")
        for key in DEFAULT_WATCHLIST:
            hit = resolve_symbol(key, names, os.environ.get("MT5_SYMBOL_SUFFIX", ""))
            print(f"      {key:7} -> {hit or 'NÃO ENCONTRADO'}")
    except Exception as exc:
        print(f"[4/4] Ativos: FALHOU — {exc}")
        return 1
    print("Tudo certo. Rode: python -m scripts.live_dashboard")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
