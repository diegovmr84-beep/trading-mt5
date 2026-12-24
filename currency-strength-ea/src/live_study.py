"""Estudos sobre o histórico recente de cada ativo, recalculados a cada minuto.

1. Taxa de acerto HISTÓRICA de um trade 1:1 (alvo = stop = 1 ATR do M5) em
   situações parecidas com a de agora. A situação é descrita por três coisas
   que o painel já mostra:
   - lado do preço frente ao VWAP do dia (acima/abaixo);
   - momento dos últimos 15 min (subindo/caindo);
   - período do dia (Ásia, Europa, Europa+NY, NY, fim de NY).
   Para cada candle M5 do histórico na mesma situação, simula uma compra e uma
   venda no fechamento e vê o que veio primeiro em até 1 hora: o alvo ou o
   stop. Se os dois cabem no mesmo candle, conta como PERDA (conservador).

   Isto NÃO é previsão. É a frequência com que essa situação funcionou nas
   últimas semanas deste ativo. Trades de candles vizinhos se sobrepõem e não
   são independentes, então o tamanho efetivo da amostra é dividido pela
   duração média do trade, e o intervalo de confiança (90%, Wilson) usa esse
   tamanho efetivo. Só é "favorável" quando até o limite INFERIOR do intervalo
   supera o acerto necessário para pagar o spread. O número mostrado é uma
   estimativa ajustada pelo tamanho da amostra (ver `PRIOR_WEIGHT`), não a taxa
   bruta: assim número e cor contam a mesma história.

2. Força do dia: quanto o ativo andou desde a abertura do dia e quanto da sua
   amplitude diária típica (mediana dos últimos 20 dias) já usou.

3. Correlações: correlação dos retornos de 15 min nos últimos 10 dias entre
   os ativos da lista (quais andam juntos e quais andam ao contrário).
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from src import live_clock as clock

BUCKETS = [(0, 7, "Ásia"), (7, 12, "Europa"), (12, 16, "Europa+NY"), (16, 21, "NY"), (21, 24, "fim de NY")]
HORIZON_BARS = 12          # até 1 hora em M5 (stop de 1 ATR)
# Stop (= alvo) de k ATRs do M5. Um movimento k vezes maior leva bem mais que k vezes o
# tempo (o preço anda ~ raiz do tempo), então o prazo cresce mais que k.
STOP_KS = (1, 2, 3)
HORIZONS = {1: 12, 2: 36, 3: 72}   # 1 h, 3 h, 6 h em M5
MOM_BARS = 3               # momento = variação dos últimos 15 min
Z90 = 1.645
# O veredito usa 95% (e não 90%) e exige um mínimo de casos independentes: são
# 11 ativos × 2 lados × muitas situações, então algum "favorável" aparece por
# sorte se o critério for frouxo.
Z_VERDICT = 1.96
MIN_NEFF_VERDICT = 40


def bucket_of(hour_utc: int) -> int:
    for i, (a, b, _) in enumerate(BUCKETS):
        if a <= hour_utc < b:
            return i
    return len(BUCKETS) - 1


def day_keys(index: pd.DatetimeIndex, anchor) -> np.ndarray:
    """Chave do "dia do ativo" de cada candle: hora local da praça menos a hora
    de abertura do dia (ex. 18:00 de NY), truncada para a data."""
    tz, (h, m), _ = anchor
    if len(index) == 0:
        return np.array([], dtype="datetime64[D]")
    days = index.normalize()
    uniq = pd.unique(days)
    off = {d: clock.utc_offset_hours(tz, (pd.Timestamp(d) + pd.Timedelta(hours=12)).to_pydatetime()) for d in uniq}
    offs = np.array([off[d] for d in days], dtype="int64")
    local = index.tz_convert(None).to_numpy() + (offs * 3600).astype("timedelta64[s]")
    shifted = local - np.timedelta64(h * 60 + m, "m")
    return shifted.astype("datetime64[D]")


def _atr_series(df: pd.DataFrame, n: int = 14) -> pd.Series:
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()


def build_base(m5: pd.DataFrame, anchor, horizon: int | None = None, k: float = 1.0) -> pd.DataFrame:
    """Uma linha por candle M5 fechado: situação (side, mom, bucket) e o
    resultado da compra e da venda 1:1 (alvo = stop = k ATRs do M5) a partir do fechamento."""
    horizon = horizon or HORIZONS.get(int(k), HORIZON_BARS)
    cols = ["side", "mom", "bucket", "long", "short", "bars_long", "bars_short"]
    if m5 is None or len(m5) < 60:
        return pd.DataFrame(columns=cols)
    df = m5[["open", "high", "low", "close", "tick_volume"]].astype(float)
    keys = day_keys(df.index, anchor)
    tp = (df["high"] + df["low"] + df["close"]) / 3.0
    w = df["tick_volume"].clip(lower=0)
    if w.sum() <= 0:
        w = pd.Series(1.0, index=df.index)
    g = pd.Series(keys, index=df.index)
    cum_pv = (tp * w).groupby(g).cumsum()
    cum_v = w.groupby(g).cumsum().replace(0, np.nan)
    vw = cum_pv / cum_v
    c, hi, lo = df["close"].to_numpy(), df["high"].to_numpy(), df["low"].to_numpy()
    a = _atr_series(df).to_numpy() * k
    t = df.index.as_unit("s").astype("int64").to_numpy()
    n = len(df)
    res_l = np.full(n, np.nan)
    res_s = np.full(n, np.nan)
    bars_l = np.full(n, np.nan)
    bars_s = np.full(n, np.nan)
    open_l = ~np.isnan(a)
    open_s = open_l.copy()
    for j in range(1, horizon + 1):
        if j >= n:
            break
        hk = np.concatenate([hi[j:], np.full(j, np.nan)])
        lk = np.concatenate([lo[j:], np.full(j, np.nan)])
        tk = np.concatenate([t[j:], np.full(j, -1)])
        gap_ok = (tk - t) <= j * 300 + 1800  # sem fim de semana/feriado no meio
        valid = ~np.isnan(hk) & gap_ok
        up = valid & (hk >= c + a)
        dn = valid & (lk <= c - a)
        # compra: stop (dn) tem prioridade no mesmo candle
        lose = open_l & dn
        win = open_l & up & ~dn
        res_l[lose], bars_l[lose] = 0, j
        res_l[win], bars_l[win] = 1, j
        open_l &= ~(lose | win)
        lose_s = open_s & up
        win_s = open_s & dn & ~up
        res_s[lose_s], bars_s[lose_s] = 0, j
        res_s[win_s], bars_s[win_s] = 1, j
        open_s &= ~(lose_s | win_s)
        open_l &= valid  # sem dado ou fim de semana no meio: fica sem resultado
        open_s &= valid
    mom = np.sign(df["close"] - df["close"].shift(MOM_BARS)).fillna(0).to_numpy()
    side = np.where(df["close"].to_numpy() >= vw.to_numpy(), 1, -1)
    hours = df.index.hour.to_numpy()
    bucket = np.array([bucket_of(h) for h in hours])
    out = pd.DataFrame({"side": side, "mom": mom, "bucket": bucket, "long": res_l, "short": res_s,
                        "bars_long": bars_l, "bars_short": bars_s}, index=df.index)
    return out


def wilson(p: float, n: float, z: float = Z90) -> tuple[float, float]:
    if n <= 0:
        return 0.0, 1.0
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, centre - half), min(1.0, centre + half)


# Encolhimento ("shrinkage"): com poucos casos, a taxa bruta exagera (3 acertos em 4 = 75%).
# A estimativa mostrada puxa a taxa da situação no período do dia para a taxa da mesma situação
# em qualquer horário, e esta para 50%, com o peso de PRIOR_WEIGHT casos independentes.
PRIOR_WEIGHT = 20.0


def _side_stats(sub: pd.DataFrame, col: str, bars: str) -> dict | None:
    r = sub[col].dropna()
    if len(r) == 0:
        return None
    p = float(r.mean())
    mean_bars = float(sub.loc[r.index, bars].mean()) if len(r) else 1.0
    n_eff = len(r) / max(1.0, mean_bars)
    lo, hi = wilson(p, n_eff, Z_VERDICT)
    return {"p_raw": p, "n": int(len(r)), "n_eff": n_eff, "lo": lo, "hi": hi, "mean_minutes": mean_bars * 5}


def _shrink(st: dict | None, prior: float) -> float | None:
    if not st:
        return None
    return (st["p_raw"] * st["n_eff"] + prior * PRIOR_WEIGHT) / (st["n_eff"] + PRIOR_WEIGHT)


def verdict_of(p: float, lo: float, hi: float, n_eff: float, need: float | None) -> str:
    """Cor da coluna. Verde e vermelho exigem as duas coisas: o intervalo de 95% inteiro do mesmo
    lado do acerto necessário E a estimativa ajustada (o número que aparece) do mesmo lado."""
    if need is None:
        return "inconclusivo"
    if n_eff < MIN_NEFF_VERDICT:
        return "pouca amostra"
    if lo > need and p > need:
        return "favorável"
    if hi < need and p < need:
        return "desfavorável"
    return "inconclusivo"


def hit_rate(base: pd.DataFrame, side: int | None, mom: int | None, bucket: int, need: float | None,
             min_n: int = 60) -> dict | None:
    """Acerto histórico de compra e venda 1:1 na situação atual.

    `p` = estimativa ajustada (é o número mostrado); `p_raw` = taxa bruta da amostra."""
    if base is None or base.empty or side is None or mom is None:
        return None
    m_all = base[(base["side"] == side) & (base["mom"] == mom)]
    same_time = m_all[m_all["bucket"] == bucket]
    scope = "mesmo período do dia"
    m = same_time
    if same_time["long"].notna().sum() < min_n:
        m, scope = m_all, "qualquer horário (poucos casos no mesmo período)"
    out = {}
    for nm, col, bars in (("long", "long", "bars_long"), ("short", "short", "bars_short")):
        st = _side_stats(m, col, bars)
        if st is None:
            out[nm] = None
            continue
        if m is same_time:
            prior = _shrink(_side_stats(m_all, col, bars), 0.5)
        else:
            prior = 0.5
        st["p"] = _shrink(st, prior)
        out[nm] = st
    longs, shorts = out["long"], out["short"]
    if not longs and not shorts:
        return None
    best_side, best = ("compra", longs) if (longs and (not shorts or longs["p"] >= shorts["p"])) else ("venda", shorts)
    verdict = verdict_of(best["p"], best["lo"], best["hi"], best["n_eff"], need)
    cond = " · ".join([
        "acima do VWAP" if side > 0 else "abaixo do VWAP",
        "subindo 15 min" if mom > 0 else ("caindo 15 min" if mom < 0 else "parado 15 min"),
        BUCKETS[bucket][2],
    ])
    first, last = base.index[0], base.index[-1]
    return {"side": best_side, "p": best["p"], "p_raw": best["p_raw"], "lo": best["lo"], "hi": best["hi"], "n": best["n"],
            "n_eff": best["n_eff"], "edge": None if need is None else best["p"] - need,
            "mean_minutes": best["mean_minutes"], "need": need, "verdict": verdict, "condition": cond, "scope": scope,
            "long": longs, "short": shorts, "days": max(1, round((last - first).total_seconds() / 86400))}


def current_state(price: float | None, vwap_day: float | None, price_15m_ago: float | None, now: datetime) -> tuple:
    side = None if (price is None or vwap_day is None) else (1 if price >= vwap_day else -1)
    mom = None
    if price is not None and price_15m_ago is not None:
        mom = int(np.sign(price - price_15m_ago))
    return side, mom, bucket_of(now.hour)


# --- força do dia ---------------------------------------------------------------------


def typical_daily_range(h1: pd.DataFrame, anchor, now: datetime, days: int = 20) -> float | None:
    if h1 is None or len(h1) < 48:
        return None
    keys = day_keys(h1.index, anchor)
    g = h1.groupby(keys).agg(high=("high", "max"), low=("low", "min"), n=("close", "size"))
    g = g[g["n"] >= 6]  # descarta dias quase vazios (feriado, domingo à noite)
    cur = day_keys(pd.DatetimeIndex([pd.Timestamp(now)]), anchor)[0]
    g = g[g.index < cur].tail(days)
    if len(g) < 5:
        return None
    return float((g["high"] - g["low"]).median())


def day_strength(price: float | None, day_open: float | None, day_high: float | None, day_low: float | None,
                 typical_range: float | None) -> dict:
    if None in (price, day_open, typical_range) or not typical_range:
        return {"move_x": None, "range_used": None}
    rng = None if day_high is None or day_low is None else (day_high - day_low) / typical_range
    return {"move_x": (price - day_open) / typical_range, "range_used": rng}


# --- correlações ------------------------------------------------------------------------


def correlations(closes: dict[str, pd.Series], now: datetime, days: int = 10, rule: str = "15min", min_obs: int = 80) -> dict:
    keys = [k for k, s in closes.items() if s is not None and len(s)]
    if len(keys) < 2:
        return {"keys": keys, "matrix": [], "days": days}
    start = pd.Timestamp(now) - pd.Timedelta(days=days)
    rets = {}
    for k in keys:
        s = closes[k]
        s = s[s.index >= start]
        r = s.resample(rule).last().pct_change(fill_method=None)
        rets[k] = r
    df = pd.DataFrame(rets)
    mat = []
    for a in keys:
        row = []
        for b in keys:
            if a == b:
                row.append(1.0)
                continue
            pair = df[[a, b]].dropna()
            pair = pair[(pair[a] != 0) | (pair[b] != 0)]
            row.append(None if len(pair) < min_obs else float(pair[a].corr(pair[b])))
        mat.append(row)
    return {"keys": keys, "matrix": mat, "days": days, "rule": rule}


def top_relations(corr: dict, threshold: float = 0.6, limit: int = 8) -> list[dict]:
    keys, mat = corr.get("keys", []), corr.get("matrix", [])
    out = []
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            v = mat[i][j] if i < len(mat) and j < len(mat[i]) else None
            if v is not None and abs(v) >= threshold:
                out.append({"a": keys[i], "b": keys[j], "corr": v})
    out.sort(key=lambda x: -abs(x["corr"]))
    return out[:limit]
