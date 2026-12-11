"""Validação ao vivo da coluna "Acerto hist. 1:1".

A cada candle M5 fechado, o painel anota o que a coluna dizia (lado, taxa, veredito) e
o preço/ATR daquele momento. Uma hora depois confere no próprio M5 se o trade 1:1
(alvo = stop = 1 ATR M5) teria dado certo. Com as semanas, isso responde a pergunta que
importa: quando o painel diz "favorável", acerta mesmo? (teste fora da amostra).
"""
from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from src.live_study import HORIZON_BARS


def outcome(m5: pd.DataFrame, ts: datetime, side: str, entry: float, atr: float) -> float | None:
    """1 = alvo antes do stop, 0 = stop antes (ou os dois no mesmo candle), None = nenhum em 1 h."""
    after = m5[m5.index > pd.Timestamp(ts)].head(HORIZON_BARS)
    if not atr or atr <= 0:
        return None
    up_lvl, dn_lvl = entry + atr, entry - atr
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
    """Confere os registros que já têm 1 h de candles depois."""
    n = 0
    for p in store.pending_hits(asset):
        if p["ts"] + timedelta(minutes=5 * HORIZON_BARS + 5) > now:
            continue
        closed = m5[m5.index + pd.Timedelta(minutes=5) <= pd.Timestamp(now)]
        store.resolve_hit(asset, p["ts"], outcome(closed, p["ts"], p["side"], p["entry"], p["atr"]))
        n += 1
    return n


def summary(rows: list[dict]) -> dict:
    """Por veredito: quantos, quantos com resultado, acerto real vs o que o histórico dizia."""
    out = {}
    for verdict in ("favorável", "inconclusivo", "desfavorável"):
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
