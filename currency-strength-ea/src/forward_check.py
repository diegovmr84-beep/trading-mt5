"""Validação ao vivo da coluna "Acerto hist. 1:1".

A cada candle M5 fechado, o painel anota o que a coluna dizia (lado, taxa, veredito) para
cada tamanho de stop (1, 2 e 3 ATRs do M5) e o preço/ATR daquele momento. Depois do prazo
de cada um (1 h, 3 h, 6 h) confere no próprio M5 se o trade 1:1 teria dado certo. Com as
semanas, isso responde a pergunta que importa: quando o painel diz "favorável", acerta
mesmo? (teste fora da amostra).
"""
from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from src.live_study import HORIZONS, STOP_KS


def outcome(m5: pd.DataFrame, ts: datetime, side: str, entry: float, atr: float, k: int = 1) -> float | None:
    """1 = alvo antes do stop, 0 = stop antes (ou os dois no mesmo candle), None = nenhum no prazo."""
    after = m5[m5.index > pd.Timestamp(ts)].head(HORIZONS[k])
    if not atr or atr <= 0:
        return None
    up_lvl, dn_lvl = entry + k * atr, entry - k * atr
    for _, b in after.iterrows():
        up, dn = b["high"] >= up_lvl, b["low"] <= dn_lvl
        if up and dn:
            return 0.0
        if up:
            return 1.0 if side == "compra" else 0.0
        if dn:
            return 1.0 if side == "venda" else 0.0
    return None


def resolve_pending(store, asset: str, m5: pd.DataFrame, now: datetime) -> int:
    """Confere os registros cujo prazo já passou."""
    n = 0
    closed = None
    for p in store.pending_hits(asset):
        k = int(p["k"])
        if p["ts"] + timedelta(minutes=5 * HORIZONS[k] + 5) > now:
            continue
        if closed is None:
            closed = m5[m5.index + pd.Timedelta(minutes=5) <= pd.Timestamp(now)]
        store.resolve_hit(asset, p["ts"], k, outcome(closed, p["ts"], p["side"], p["entry"], p["atr"], k))
        n += 1
    return n


def summary(rows: list[dict]) -> dict:
    """{k: resumo} para cada tamanho de stop."""
    return {k: _summary([r for r in rows if int(r.get("k") or 1) == k]) for k in STOP_KS}


def _summary(rows: list[dict]) -> dict:
    """Por veredito: quantos, quantos com resultado, acerto real vs o que o histórico dizia."""
    out = {}
    for verdict in ("favorável", "inconclusivo", "pouca amostra", "desfavorável"):
        rs = [r for r in rows if r["verdict"] == verdict and not r.get("near_news")]
        done = [r for r in rs if r["outcome"] is not None]
        out[verdict] = {
            "logged": len(rs), "resolved": len(done),
            "hit": float(np.mean([r["outcome"] for r in done])) if done else None,
            "predicted": float(np.mean([r["p"] for r in done])) if done else None,
            "need": float(np.mean([r["need"] for r in done if r["need"] is not None])) if done else None,
            "days": len({r["ts_utc"][:10] for r in rs}),
        }
    nn = [r for r in rows if r.get("near_news") and r["outcome"] is not None]
    out["perto_de_noticia"] = {"resolved": len(nn), "hit": float(np.mean([r["outcome"] for r in nn])) if nn else None}
    return out
