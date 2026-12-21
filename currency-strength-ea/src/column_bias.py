"""Viés de compra/venda de cada coluna da tabela, calibrado no histórico recente do próprio ativo.

Cada coluna da tabela vira um "voto": ajuda a compra (▲), ajuda a venda (▼), pede cuidado
(custo, notícia) ou não ajuda (neutro). O sentido e o peso do voto NÃO são opinião fixa: para
cada ativo, o painel mede nos ~30 dias de M5 quantas vezes um trade 1:1 (alvo = stop = k ATRs)
no sentido do sinal deu certo. Se seguir o sinal acertou mais de 50%, o voto segue o sinal; se
acertou menos (o preço costuma voltar), o voto vai contra; perto de 50%, a coluna fica neutra.

Sinais medidos (todos olham só para o passado no instante do candle):
- vwap:       lado do VWAP do dia, com o preço desse lado há 15 min ou mais;
- vwap_fresh: cruzou o VWAP há menos de 15 min;
- day:        o dia já andou ≥ 0,8× a amplitude típica (dia de tendência);
- exh:        Δ24h maior que 90% do histórico (esticado);
- spike:      andou ≥ 1,5 ATR em 5 min (pico);
- vol_hi / vol_lo: sentido dos últimos 15 min com volume ≥ 1,5× / ≤ 0,7× o normal do horário;
- dxy:        sentido que o DXY do dia "empurra" o ativo (DXY andou ≥ 0,3× o dia típico e a
              correlação com ele é |r| ≥ 0,4).

Estudo de 30 dias feito para calibrar os valores iniciais (10 ativos, stop 1× ATR): nenhuma
coluna sozinha passou de ~2 pontos acima de 50%. Os efeitos mais estáveis: cruzamento recente do
VWAP falha (47,6%), seguir pico de 5 min perde (47%), movimento sem volume volta (47,5%), dia de
tendência continua (51%, índices mais). Por isso o painel encolhe cada taxa para 50% quando a
amostra é pequena (`PRIOR_WEIGHT`) e só dá voto quando a diferença passa de `MIN_EDGE`.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src import live_study as study

FEATURES = ("vwap", "vwap_fresh", "day", "exh", "spike", "vol_hi", "vol_lo", "dxy")
FEATURE_TXT = {
    "vwap": "lado do VWAP (há 15 min ou mais)",
    "vwap_fresh": "cruzamento recente do VWAP (< 15 min)",
    "day": "dia de tendência (≥ 0,8× o dia típico)",
    "exh": "movimento de 24h esticado (p90+)",
    "spike": "pico de 5 min (≥ 1,5 ATR)",
    "vol_hi": "movimento de 15 min com volume alto",
    "vol_lo": "movimento de 15 min sem volume",
    "dxy": "empurrão do DXY",
}
# taxa "seguir o sinal" usada antes de existir medição (estudo de 30 dias, stop 1×)
PRIOR_P = {"vwap": 0.500, "vwap_fresh": 0.476, "day": 0.512, "exh": 0.495, "spike": 0.472,
           "vol_hi": 0.500, "vol_lo": 0.475, "dxy": 0.500}
# Os sinais duram horas (o preço fica do mesmo lado do VWAP a tarde toda): candles vizinhos não
# são casos independentes nem depois de dividir pela duração do trade. Por isso o peso "virtual"
# de 50% é grande e o mínimo de vantagem fica acima do ruído de ~1 ponto.
PRIOR_WEIGHT = 400      # casos independentes "virtuais" em 50% (pool) / na média de todos (ativo)
MIN_EDGE = 0.015        # abaixo de 1,5 ponto de vantagem a coluna fica neutra
FULL_EDGE = 0.05        # 5 pontos = voto de peso cheio
REFERENCE = ("DXY",)    # termômetro, não é negociado: sem custo nem "não operar"
FRESH_BARS = 3          # 15 min
DAY_X, EXH_P, SPIKE_ATR, VOL_HI, VOL_LO, DXY_X, DXY_R = 0.8, 0.90, 1.5, 1.5, 0.7, 0.3, 0.4
COST_WARN, COST_BAD = 0.15, 0.25


def features(m5: pd.DataFrame, anchor, dxy_dir: pd.Series | None = None, dxy_corr: float | None = None) -> pd.DataFrame:
    """Sentido de cada sinal (+1 compra, −1 venda, 0 inativo) em cada candle M5 fechado."""
    if m5 is None or len(m5) < 300:
        return pd.DataFrame(columns=FEATURES)
    df = m5[["open", "high", "low", "close", "tick_volume"]].astype(float)
    c = df["close"]
    g = pd.Series(study.day_keys(df.index, anchor), index=df.index)
    tp = (df["high"] + df["low"] + c) / 3.0
    vol = df["tick_volume"].clip(lower=0)
    has_vol = vol.sum() > 0
    w = vol if has_vol else pd.Series(1.0, index=df.index)
    vw = (tp * w).groupby(g).cumsum() / w.groupby(g).cumsum().replace(0, np.nan)
    side = np.sign(c - vw).fillna(0)
    dur = side.groupby((side != side.shift()).cumsum()).cumcount()
    atr = study._atr_series(df)
    out = pd.DataFrame(index=df.index)
    out["vwap"] = side.where(dur >= FRESH_BARS, 0)
    out["vwap_fresh"] = side.where(dur < FRESH_BARS, 0)
    day_open = c.groupby(g).transform("first")
    dd = df.groupby(g).agg(h=("high", "max"), l=("low", "min"))
    typ = (dd["h"] - dd["l"]).rolling(20, min_periods=5).median().shift(1)
    trng = pd.Series(g.map(typ).to_numpy(), index=df.index)
    mx = (c - day_open) / trng
    out["day"] = np.sign(mx).where(mx.abs() >= DAY_X, 0)
    r24 = c / c.shift(288) - 1
    pct = r24.abs().expanding(min_periods=288).rank(pct=True)
    out["exh"] = np.sign(r24).where(pct >= EXH_P, 0)
    vel = (c - c.shift(1)) / atr
    out["spike"] = np.sign(vel).where(vel.abs() >= SPIKE_ATR, 0)
    mom = np.sign(c - c.shift(study.MOM_BARS))
    if has_vol:
        v3 = vol.rolling(3).sum()
        tod = df.index.hour * 60 + df.index.minute
        med = v3.groupby(tod).transform(lambda s: s.shift(1).rolling(20, min_periods=5).median())
        rv = v3 / med.replace(0, np.nan)
        out["vol_hi"] = mom.where(rv >= VOL_HI, 0)
        out["vol_lo"] = mom.where(rv <= VOL_LO, 0)
    else:
        out["vol_hi"] = 0.0
        out["vol_lo"] = 0.0
    if dxy_dir is not None and dxy_corr is not None and abs(dxy_corr) >= DXY_R:
        out["dxy"] = (dxy_dir.reindex(df.index).ffill().fillna(0) * np.sign(dxy_corr))
    else:
        out["dxy"] = 0.0
    return out.fillna(0)


def dxy_direction(dxy_m5: pd.DataFrame, anchor) -> pd.Series:
    """+1 / −1 quando o DXY do dia já andou ≥ 0,3× o dia típico para cima / para baixo."""
    if dxy_m5 is None or len(dxy_m5) < 300:
        return pd.Series(dtype=float)
    c = dxy_m5["close"].astype(float)
    g = pd.Series(study.day_keys(dxy_m5.index, anchor), index=dxy_m5.index)
    day_open = c.groupby(g).transform("first")
    dd = dxy_m5.groupby(g).agg(h=("high", "max"), l=("low", "min"))
    typ = (dd["h"] - dd["l"]).rolling(20, min_periods=5).median().shift(1)
    mx = (c - day_open) / pd.Series(g.map(typ).to_numpy(), index=c.index)
    return np.sign(mx).where(mx.abs() >= DXY_X, 0).fillna(0)


def _follow_stats(base: pd.DataFrame, feats: pd.DataFrame) -> dict[str, dict]:
    """Por sinal: acertos seguindo o sentido do sinal, casos e casos independentes."""
    if base is None or base.empty or feats is None or feats.empty:
        return {}
    j = feats.join(base[["long", "short", "bars_long", "bars_short"]], how="inner").dropna(subset=["long", "short"])
    out = {}
    for f in FEATURES:
        d = j[f]
        m = d != 0
        if not m.any():
            out[f] = {"hits": 0.0, "n": 0, "n_eff": 0.0}
            continue
        x = j[m]
        hit = np.where(x[f] > 0, x["long"], x["short"]).astype(float)
        bars = np.where(x[f] > 0, x["bars_long"], x["bars_short"]).astype(float)
        mean_bars = float(np.nanmean(bars)) if np.isfinite(bars).any() else 1.0
        n = int(len(x))
        out[f] = {"hits": float(hit.sum()), "n": n, "n_eff": n / max(1.0, mean_bars)}
    return out


def calibrate(per_asset: dict[str, dict]) -> dict:
    """per_asset = {ativo: _follow_stats}. Devolve {ativo: {sinal: {p, p_raw, n_eff, edge}}} com
    a taxa de cada ativo encolhida para a média de todos, e a média encolhida para 50%."""
    pool = {}
    for f in FEATURES:
        hits = sum(st.get(f, {}).get("hits", 0.0) for st in per_asset.values())
        n = sum(st.get(f, {}).get("n", 0) for st in per_asset.values())
        ne = sum(st.get(f, {}).get("n_eff", 0.0) for st in per_asset.values())
        p_raw = hits / n if n else PRIOR_P[f]
        pool[f] = {"p_raw": p_raw, "n_eff": ne, "p": 0.5 + (p_raw - 0.5) * ne / (ne + PRIOR_WEIGHT)}
    out = {"_pool": pool}
    for a, st in per_asset.items():
        out[a] = {}
        for f in FEATURES:
            s = st.get(f) or {"hits": 0.0, "n": 0, "n_eff": 0.0}
            p_raw = s["hits"] / s["n"] if s["n"] else None
            ne = s["n_eff"]
            p = pool[f]["p"] if p_raw is None else pool[f]["p"] + (p_raw - pool[f]["p"]) * ne / (ne + PRIOR_WEIGHT)
            out[a][f] = {"p": p, "p_raw": p_raw, "n_eff": ne, "edge": p - 0.5}
    return out


def prior_calibration() -> dict:
    return {f: {"p": PRIOR_P[f], "p_raw": None, "n_eff": 0.0, "edge": PRIOR_P[f] - 0.5} for f in FEATURES}


def _pc(v: float) -> str:
    return f"{v * 100:.0f}%"


def _vote(feat: str, direction: int, cal: dict, key: str, what: str) -> dict:
    """Converte "o sinal aponta `direction`" em voto calibrado."""
    if not direction:
        return {"dir": 0, "w": 0.0, "tone": "none", "why": what}
    c = cal.get(feat) or prior_calibration()[feat]
    e = c["edge"]
    base = f"seguir isso acertou {_pc(c['p'])}" + (f" ({_pc(c['p_raw'])} bruto, ≈{c['n_eff']:.0f} casos)" if c.get("p_raw") is not None else " (estimativa inicial)")
    if abs(e) < MIN_EDGE:
        return {"dir": 0, "w": 0.0, "tone": "none", "why": f"{what}: {base} em {key}, perto de 50%. Não ajuda a decidir."}
    d = direction if e > 0 else -direction
    w = round(min(1.0, abs(e) / FULL_EDGE), 2)
    lado = "compra" if d > 0 else "venda"
    if e > 0:
        why = f"{what}: ajuda a {lado.upper()}. Em {key}, {base}."
    else:
        why = f"{what}: costuma VOLTAR, ajuda a {lado.upper()} (contra o movimento). Em {key}, {base}."
    return {"dir": d, "w": w, "tone": "buy" if d > 0 else "sell", "why": why}


def row_bias(row: dict, cal: dict | None, dxy_ctx: dict | None = None) -> dict:
    """Voto de cada coluna da linha e o resumo (coluna "Viés")."""
    key = row.get("key", "")
    cal = cal or prior_calibration()
    cols: dict[str, dict] = {}
    none = lambda why: {"dir": 0, "w": 0.0, "tone": "none", "why": why}   # noqa: E731

    # Δ dia: dia de tendência
    mx = row.get("move_x")
    if mx is not None and abs(mx) >= DAY_X:
        cols["change_day"] = _vote("day", 1 if mx > 0 else -1, cal, key, f"dia de {'alta' if mx > 0 else 'baixa'} forte ({abs(mx):.1f}× o dia típico)")
    else:
        cols["change_day"] = none(f"o dia andou {abs(mx or 0):.1f}× o típico: abaixo de {DAY_X}×, não conta como dia de tendência")
    # exaustão
    ex, ch = row.get("exhaustion_pct"), row.get("change_24h")
    if ex is not None and ch is not None and ex >= EXH_P * 100:
        cols["exhaustion_pct"] = _vote("exh", 1 if ch > 0 else -1, cal, key, f"24h esticado (p{ex:.0f}, {'alta' if ch > 0 else 'baixa'})")
        if cols["exhaustion_pct"]["dir"] == 0:
            cols["exhaustion_pct"]["tone"] = "warn"
            cols["exhaustion_pct"]["why"] += " Movimento esticado: não persiga."
    else:
        cols["exhaustion_pct"] = none("24h dentro do normal (abaixo do p90)")
    # VWAP
    side, fm = row.get("vwap_side"), row.get("vwap_flip_min")
    if side:
        fresh = fm is not None and fm < FRESH_BARS * 5
        lado = "acima" if side > 0 else "abaixo"
        cols["vwap_flip_min"] = (_vote("vwap_fresh", side, cal, key, f"cruzou para {lado} do VWAP há {fm:.0f} min") if fresh
                                 else _vote("vwap", side, cal, key, f"{lado} do VWAP " + ("o dia todo" if fm is None else f"há {fm:.0f} min")))
    else:
        cols["vwap_flip_min"] = none("sem VWAP")
    # níveis: informação de espaço até o alvo, sem voto
    k = row.get("stop_k") or 1
    a, b = row.get("level_above"), row.get("level_below")
    room = []
    if a and a.get("dist_atr") is not None and a["dist_atr"] < k:
        room.append(f"compra tem só {a['dist_atr']:.1f} ATR até {a['name']} (alvo = {k} ATR)")
    if b and b.get("dist_atr") is not None and b["dist_atr"] < k:
        room.append(f"venda tem só {b['dist_atr']:.1f} ATR até {b['name']}")
    cols["near_atr"] = {"dir": 0, "w": 0.0, "tone": "warn" if room else "none",
                        "why": ("; ".join(room) + ". Nível no caminho do alvo: o preço pode parar ali (ou romper: nos 30 dias medidos, "
                                "nível perto não segurou mais que 50% das vezes).") if room else "os níveis mais próximos estão além do alvo: caminho livre"}
    # volume relativo: confirma ou desmente o movimento de 15 min
    rv, mom = row.get("rvol"), row.get("mom15")
    if rv is not None and mom and rv >= VOL_HI:
        cols["rvol"] = _vote("vol_hi", mom, cal, key, f"movimento de 15 min ({'alta' if mom > 0 else 'baixa'}) com volume {rv:.1f}× o normal")
    elif rv is not None and mom and rv <= VOL_LO:
        cols["rvol"] = _vote("vol_lo", mom, cal, key, f"movimento de 15 min ({'alta' if mom > 0 else 'baixa'}) com pouco volume ({rv:.1f}×)")
    else:
        cols["rvol"] = none("volume normal para o horário: não confirma nem desmente" if rv is not None else "sem volume nesta fonte")
    # fluxo: sem histórico tick a tick para calibrar -> peso fixo pequeno, marcado como não validado
    imb, n, real = row.get("flow_imbalance"), row.get("flow_n") or 0, row.get("flow_mode") == "real"
    lim = 0.20 if real else 0.35
    if imb is not None and abs(imb) >= lim and (real or n >= 30):
        d = 1 if imb > 0 else -1
        cols["flow_imbalance"] = {"dir": d, "w": 0.5 if real else 0.25, "tone": "buy" if d > 0 else "sell",
                                  "why": f"fluxo {'comprador' if d > 0 else 'vendedor'} {abs(imb) * 100:.0f}% em 5 min ({'agressão REAL' if real else 'proxy de ticks'}). "
                                         "Peso pequeno: não há histórico de fluxo para medir o acerto."}
    else:
        cols["flow_imbalance"] = none("fluxo equilibrado" if imb is not None else "sem fluxo nesta fonte")
    # velocidade: só o pico conta
    mv = row.get("move_5m_atr")
    if mv is not None and abs(mv) >= SPIKE_ATR:
        cols["move_5m_atr"] = _vote("spike", 1 if mv > 0 else -1, cal, key, f"pico de {abs(mv):.1f} ATR em 5 min")
        if cols["move_5m_atr"]["dir"] == 0:
            cols["move_5m_atr"]["tone"] = "warn"
    else:
        cols["move_5m_atr"] = none("velocidade normal (abaixo de 1,5 ATR em 5 min)")
    # custo
    sa = row.get("spread_stop", row.get("spread_atr"))
    if key in REFERENCE:
        sa = None
        cols["spread_atr"] = none("referência: o DXY não é negociado no painel; use para ler a força do dólar")
    elif sa is None:
        cols["spread_atr"] = none("sem spread")
    elif sa >= COST_BAD:
        cols["spread_atr"] = {"dir": 0, "w": 0.0, "tone": "bad", "why": f"spread = {sa * 100:.0f}% do stop: custo alto, evite scalp neste ativo agora"}
    elif sa >= COST_WARN:
        cols["spread_atr"] = {"dir": 0, "w": 0.0, "tone": "warn", "why": f"spread = {sa * 100:.0f}% do stop: custo pesa; exige acerto maior"}
    else:
        cols["spread_atr"] = {"dir": 0, "w": 0.0, "tone": "ok", "why": f"spread = {sa * 100:.0f}% do stop: custo baixo"}
    # acerto histórico
    h = row.get("hit")
    if row.get("news") and row["news"].get("block"):
        cols["hit"] = {"dir": 0, "w": 0.0, "tone": "warn", "why": "notícia forte: o histórico não vale nesta janela"}
    elif h and h.get("verdict") == "favorável":
        d = 1 if h["side"] == "compra" else -1
        cols["hit"] = {"dir": d, "w": 1.0, "tone": "buy" if d > 0 else "sell", "why": f"situação igual à de agora acertou {_pc(h['p'])} na {h['side']} (precisa {_pc(h['need'])})"}
    elif h and h.get("verdict") == "inconclusivo" and h.get("need") is not None and h["p"] > h["need"]:
        d = 1 if h["side"] == "compra" else -1
        cols["hit"] = {"dir": d, "w": 0.4, "tone": "buy" if d > 0 else "sell", "why": f"{h['side']} {_pc(h['p'])} acima do necessário ({_pc(h['need'])}), mas pode ser acaso: peso pequeno"}
    elif h and h.get("verdict") == "desfavorável" and key not in REFERENCE:
        cols["hit"] = {"dir": 0, "w": 0.0, "tone": "bad", "why": "nenhum lado paga o spread nesta situação"}
    else:
        cols["hit"] = none("histórico sem vantagem (perto de 50% ou poucos casos)")
    # DXY (fica no resumo; não é coluna)
    dx = None
    if dxy_ctx and key != "DXY" and dxy_ctx.get("dir") and key in (dxy_ctx.get("corr") or {}):
        r = dxy_ctx["corr"][key]
        if r is not None and abs(r) >= DXY_R:
            push = dxy_ctx["dir"] * (1 if r > 0 else -1)
            dx = _vote("dxy", push, cal, key, f"DXY {'forte' if dxy_ctx['dir'] > 0 else 'fraco'} hoje e {key} anda {'junto' if r > 0 else 'ao contrário'} (r {r:+.2f})")

    votes = [v for v in cols.values() if v["dir"]] + ([dx] if dx and dx["dir"] else [])
    buy = sum(v["w"] for v in votes if v["dir"] > 0)
    sell = sum(v["w"] for v in votes if v["dir"] < 0)
    score = buy - sell
    nogo = None
    if row.get("market_closed"):
        nogo = "mercado fechado"
    elif (row.get("feed_delay_s") or 0) >= 300:
        nogo = f"cotação atrasada ~{round(row['feed_delay_s'] / 60)} min"
    elif row.get("quote_age_s") is not None and row["quote_age_s"] - (row.get("feed_delay_s") or 0) >= 120:
        nogo = "cotação parada"
    elif row.get("news") and row["news"].get("block"):
        nogo = "notícia forte"
    elif sa is not None and sa >= COST_BAD:
        nogo = "custo alto"
    elif h and h.get("verdict") == "desfavorável" and key not in REFERENCE:
        nogo = "nenhum lado paga o spread"
    support, against = (buy, sell) if score > 0 else (sell, buy)
    if abs(score) >= 1.2 and against <= 0.5 * support:
        label, d = ("compra" if score > 0 else "venda"), (1 if score > 0 else -1)
    elif abs(score) >= 0.5:
        label, d = ("leve compra" if score > 0 else "leve venda"), (1 if score > 0 else -1)
    else:
        label, d = "neutro", 0
    return {"cols": cols, "dxy": dx, "buy": round(buy, 2), "sell": round(sell, 2), "score": round(score, 2),
            "label": label, "dir": d, "strong": label in ("compra", "venda"), "nogo": nogo,
            "n_for": sum(1 for v in votes if v["dir"] == d) if d else 0,
            "n_against": sum(1 for v in votes if d and v["dir"] == -d)}
