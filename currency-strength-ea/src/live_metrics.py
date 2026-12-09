"""Métricas do dashboard ao vivo — funções puras, testáveis sem MT5.

Tudo aqui recebe dados já baixados (candles e ticks em DataFrame) e devolve
números. Nenhuma função inventa dado: se o histórico não basta para uma
métrica, ela devolve `None` e o dashboard mostra "—".

Convenções de entrada:

- Candles: DataFrame indexado por timestamp UTC (DatetimeIndex tz-aware) da
  ABERTURA do candle, colunas `open, high, low, close, tick_volume`.
- Ticks: DataFrame com `time_msc` (epoch ms), `bid`, `ask`, `last`,
  `volume_real`, `flags` (formato de `mt5.copy_ticks_from`).

IMPORTANTE sobre volume e fluxo:

- Em FX/CFD (Exness etc.) não existe volume financeiro centralizado. O que o
  MT5 entrega é *tick volume* (quantas vezes a cotação mudou). Ele acompanha a
  atividade, mas não é dinheiro negociado. O dashboard rotula assim.
- Fluxo "real" (agressão comprador/vendedor, tamanho de lote) só existe em
  ativos de bolsa cujo feed traz negócios — ex.: WIN/WDO na B3 via corretora
  brasileira. Nesses ativos os ticks vêm com `TICK_FLAG_BUY/SELL` e
  `volume_real`. Em FX o dashboard cai para um *proxy* (tick rule sobre o mid),
  e diz isso na tela.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from src.pairs import CURRENCY_PRECEDENCE, split_pair

# Flags de tick do MT5 (constantes do pacote MetaTrader5, repetidas aqui para
# não depender do pacote nos testes).
TICK_FLAG_BUY = 32
TICK_FLAG_SELL = 64


# --- Unidades ---------------------------------------------------------------------


def pip_size(digits: int, point: float) -> tuple[float, str]:
    """Tamanho do pip e o nome da unidade. FX cotado com 5 ou 3 casas usa
    pip = 10 points; o resto (ouro, índices, B3) usa o próprio point ("pts")."""
    if digits in (3, 5):
        return point * 10, "pips"
    return point, "pts"


# --- Preço e variação ----------------------------------------------------------------


def price_at_or_before(candles: pd.DataFrame, ts: datetime) -> float | None:
    """Fechamento do último candle que JÁ tinha fechado no instante `ts`.
    Candle indexado pela abertura; com M1, o candle aberto em ts-1min fecha em ts."""
    if candles.empty:
        return None
    bar = candles.index[1] - candles.index[0] if len(candles) > 1 else pd.Timedelta(minutes=1)
    closed = candles[candles.index + bar <= ts]
    if closed.empty:
        return None
    return float(closed["close"].iloc[-1])


def pct_change(now_price: float, ref_price: float | None) -> float | None:
    if ref_price is None or ref_price == 0:
        return None
    return (now_price / ref_price - 1.0) * 100.0


def window(candles: pd.DataFrame, now: datetime, hours: float) -> pd.DataFrame:
    return candles[candles.index >= now - timedelta(hours=hours)]


def range_position(candles_24h: pd.DataFrame, price: float) -> dict:
    if candles_24h.empty:
        return {"high": None, "low": None, "position": None}
    hi = max(float(candles_24h["high"].max()), price)
    lo = min(float(candles_24h["low"].min()), price)
    pos = None if hi == lo else (price - lo) / (hi - lo)
    return {"high": hi, "low": lo, "position": pos}


def vwap(candles: pd.DataFrame) -> float | None:
    """VWAP ponderado por tick volume (o único volume disponível em FX)."""
    if candles.empty:
        return None
    typical = (candles["high"] + candles["low"] + candles["close"]) / 3.0
    vol = candles["tick_volume"].astype(float)
    if vol.sum() <= 0:
        return float(typical.mean())
    return float((typical * vol).sum() / vol.sum())


def polarity(candles: pd.DataFrame, ref: float | None, price: float, now: datetime) -> dict:
    """Lado do preço em relação a uma referência (VWAP 24h, abertura do dia) e
    há quantos minutos ele está desse lado. `flip_minutes=None` quando ficou
    do mesmo lado a janela toda."""
    if ref is None:
        return {"side": None, "flip_minutes": None}
    side = 1 if price > ref else -1 if price < ref else 0
    if side == 0 or candles.empty:
        return {"side": side, "flip_minutes": None}
    closes = candles["close"].to_numpy()
    sides = np.sign(closes - ref)
    opposite = np.nonzero(sides == -side)[0]
    if len(opposite) == 0:
        return {"side": side, "flip_minutes": None}
    last_opp_ts = candles.index[opposite[-1]]
    bar = candles.index[1] - candles.index[0] if len(candles) > 1 else pd.Timedelta(minutes=1)
    minutes = (now - (last_opp_ts + bar)).total_seconds() / 60
    return {"side": side, "flip_minutes": max(0.0, minutes)}


# --- Volatilidade -------------------------------------------------------------------


def atr(candles: pd.DataFrame, n: int = 14) -> float | None:
    """ATR simples (média do true range) dos últimos `n` candles."""
    if len(candles) < n + 1:
        return None
    h, l, c = candles["high"], candles["low"], candles["close"]
    prev = c.shift(1)
    tr = pd.concat([h - l, (h - prev).abs(), (l - prev).abs()], axis=1).max(axis=1)
    return float(tr.iloc[-n:].mean())


def exhaustion(h1: pd.DataFrame, change_24h_pct: float | None, min_samples: int = 200) -> dict:
    """Quão extremo é o movimento de 24h atual frente ao histórico do próprio
    ativo: percentil do |Δ24h| na distribuição de |Δ24h| (H1 rolante, 24
    candles) e z-score com sinal. Descritivo: um movimento no percentil 95 não
    significa que vai reverter — significa só que é raro."""
    if change_24h_pct is None or len(h1) < 24 + min_samples:
        return {"percentile": None, "z": None, "samples": int(max(0, len(h1) - 24))}
    c = h1["close"].astype(float)
    hist = ((c / c.shift(24) - 1.0) * 100.0).dropna().to_numpy()
    if len(hist) < min_samples:
        return {"percentile": None, "z": None, "samples": len(hist)}
    pct = float((np.abs(hist) < abs(change_24h_pct)).mean() * 100.0)
    sd = float(hist.std(ddof=1))
    z = None if sd == 0 else float(change_24h_pct / sd)
    return {"percentile": pct, "z": z, "samples": len(hist)}


def hourly_profile(m5: pd.DataFrame) -> list[float | None]:
    """Movimento típico (mediana de |retorno| do M5, em bps) por hora UTC.
    Mostra em que horas do dia o ativo costuma andar."""
    if m5.empty:
        return [None] * 24
    r = (m5["close"] / m5["open"] - 1.0).abs() * 1e4
    by_hour = r.groupby(m5.index.hour).median()
    return [float(by_hour[h]) if h in by_hour.index else None for h in range(24)]


# --- Volume relativo ----------------------------------------------------------------


def relative_volume(m5: pd.DataFrame, now: datetime, n_bars: int = 3, lookback_days: int = 20, min_days: int = 5) -> dict:
    """Tick volume dos últimos `n_bars` candles M5 FECHADOS dividido pela
    mediana do mesmo trecho de horário nos dias anteriores. Comparar com o
    mesmo horário é essencial: 3x o volume da madrugada é normal em Londres."""
    step = pd.Timedelta(minutes=5)
    closed = m5[m5.index + step <= now]
    if len(closed) < n_bars:
        return {"rvol": None, "current": None, "baseline": None, "days": 0}
    last = closed.iloc[-n_bars:]
    current = float(last["tick_volume"].sum())
    stamps = last.index
    vols = closed["tick_volume"]
    sums = []
    for d in range(1, lookback_days + 1):
        past = stamps - pd.Timedelta(days=d)
        present = past.isin(vols.index)
        if present.all():
            sums.append(float(vols.loc[past].sum()))
    if len(sums) < min_days:
        return {"rvol": None, "current": current, "baseline": None, "days": len(sums)}
    base = float(np.median(sums))
    return {"rvol": None if base <= 0 else current / base, "current": current, "baseline": base, "days": len(sums)}


# --- Fluxo de ordens -----------------------------------------------------------------


def order_flow(ticks: pd.DataFrame, now_ms: int, window_s: int = 300, big_quantile: float = 0.99, big_window_s: int = 1800) -> dict:
    """Saldo comprador/vendedor nos últimos `window_s` segundos.

    - modo "real": negócios com agressor identificado (flags BUY/SELL) e
      `volume_real`. Saldo = volume agressor comprador - vendedor. "Lotes
      grandes" = negócios estritamente acima do quantil `big_quantile` do tamanho dos
      negócios da última `big_window_s` — é o que dá para chamar de rastro de
      player grande num feed de bolsa.
    - modo "proxy": sem negócios no feed (FX/CFD). Conta mudanças de mid para
      cima vs para baixo (tick rule). Mede pressão de cotação, NÃO volume de
      grandes players — o dashboard rotula como proxy.
    """
    empty = {"mode": None, "delta": None, "imbalance": None, "n": 0, "big_buy": None, "big_sell": None, "big_threshold": None}
    if ticks is None or ticks.empty:
        return empty
    recent = ticks[ticks["time_msc"] >= now_ms - window_s * 1000]
    flags = ticks["flags"].astype(np.int64)
    is_trade = ((flags & (TICK_FLAG_BUY | TICK_FLAG_SELL)) != 0) & (ticks["volume_real"] > 0)
    if is_trade.any():
        tr_all = ticks[is_trade]
        tr = tr_all[tr_all["time_msc"] >= now_ms - window_s * 1000]
        if tr.empty:
            return {**empty, "mode": "real"}
        f = tr["flags"].astype(np.int64)
        buy_mask = (f & TICK_FLAG_BUY) != 0
        sell_mask = (f & TICK_FLAG_SELL) != 0
        buy = float(tr.loc[buy_mask, "volume_real"].sum())
        sell = float(tr.loc[sell_mask, "volume_real"].sum())
        total = buy + sell
        sizes = tr_all[tr_all["time_msc"] >= now_ms - big_window_s * 1000]["volume_real"]
        thr = float(sizes.quantile(big_quantile)) if len(sizes) >= 50 else None
        big_buy = big_sell = None
        if thr is not None:
            big = tr["volume_real"] > thr  # estrito: com lotes discretos, ">=" pegaria o lote comum
            big_buy = int((big & buy_mask).sum())
            big_sell = int((big & sell_mask).sum())
        return {
            "mode": "real",
            "delta": buy - sell,
            "imbalance": None if total == 0 else (buy - sell) / total,
            "n": int(len(tr)),
            "big_buy": big_buy,
            "big_sell": big_sell,
            "big_threshold": thr,
        }
    mid = ((recent["bid"] + recent["ask"]) / 2.0).to_numpy()
    if len(mid) < 2:
        return {**empty, "mode": "proxy"}
    d = np.sign(np.diff(mid))
    up, down = int((d > 0).sum()), int((d < 0).sum())
    total = up + down
    return {
        "mode": "proxy",
        "delta": float(up - down),
        "imbalance": None if total == 0 else (up - down) / total,
        "n": total,
        "big_buy": None,
        "big_sell": None,
        "big_threshold": None,
    }


# --- Custo e risco -------------------------------------------------------------------


def breakeven_hit_rate(stop_dist: float, cost: float) -> float | None:
    """Taxa de acerto mínima para empatar num trade 1:1 (stop = alvo =
    `stop_dist`) pagando `cost` por operação (spread + comissão, em preço).
    Ganho líquido = stop - custo; perda = stop + custo."""
    if stop_dist is None or stop_dist <= 0 or cost is None:
        return None
    return (stop_dist + cost) / (2.0 * stop_dist)


def lot_size(risk_money: float, stop_dist: float, tick_size: float, tick_value: float, vol_min: float, vol_step: float, vol_max: float) -> dict:
    """Lote para arriscar `risk_money` com o stop a `stop_dist` (em preço).
    Arredonda PARA BAIXO no passo do lote — nunca arrisca mais que o pedido."""
    if stop_dist <= 0 or tick_size <= 0 or tick_value <= 0 or vol_step <= 0:
        return {"lots": None, "risk_per_lot": None, "below_min": False}
    risk_per_lot = stop_dist / tick_size * tick_value
    raw = risk_money / risk_per_lot
    lots = math.floor(raw / vol_step + 1e-9) * vol_step
    lots = min(lots, vol_max)
    below = lots < vol_min
    return {"lots": None if below else round(lots, 8), "risk_per_lot": risk_per_lot, "below_min": below}


# --- Força das moedas ---------------------------------------------------------------


def currency_strength(changes: dict[str, float | None]) -> dict[str, dict]:
    """Força de cada moeda = média dos retornos sinalizados dos pares em que
    ela aparece (Método A do projeto). `changes` mapeia par canônico ->
    variação % (base contra cotada)."""
    acc: dict[str, list[float]] = {c: [] for c in CURRENCY_PRECEDENCE}
    for pair, ch in changes.items():
        if ch is None:
            continue
        try:
            base, quote = split_pair(pair)
        except ValueError:
            continue
        if base in acc:
            acc[base].append(ch)
        if quote in acc:
            acc[quote].append(-ch)
    return {c: {"strength": float(np.mean(v)) if v else None, "pairs": len(v)} for c, v in acc.items()}


# --- Alertas ------------------------------------------------------------------------

DEFAULT_THRESHOLDS = {
    "rvol_high": 2.0,
    "rvol_low": 0.5,
    "exhaustion_pct": 90.0,
    "flip_recent_min": 15.0,
    "spread_atr_high": 0.25,
    "flow_imbalance": 0.35,
    "flow_min_n": 30,
    "event_soon_min": 10,
}


def build_alerts(rows: list[dict], clock: dict, th: dict | None = None) -> list[dict]:
    """Converte o estado em frases curtas. São avisos de contexto, não sinais
    de compra/venda: nada aqui foi validado como edge."""
    th = {**DEFAULT_THRESHOLDS, **(th or {})}
    alerts: list[dict] = []

    def add(level: str, symbol: str | None, text: str, kind: str):
        alerts.append({"level": level, "symbol": symbol, "text": text, "kind": kind})

    if clock.get("fx_closed"):
        add("critical", None, "Mercado FX fechado (fim de semana): cotações congeladas, spread largo.", "clock")
    elif clock.get("rollover"):
        add("serious", None, "Janela do rollover (16h-19h de NY): spread costuma abrir, evite scalping.", "clock")
    for e in clock.get("events", []):
        m = e["minutes_from_now"]
        if 0 <= m <= th["event_soon_min"]:
            add("warning", None, f"{e['label']} em {m} min — {e['note']}.", "clock")
        elif -5 <= m < 0:
            add("warning", None, f"{e['label']} há {-m} min — {e['note']}.", "clock")

    for r in rows:
        s = r["symbol"]
        rv = r.get("rvol")
        if rv is not None and rv >= th["rvol_high"]:
            add("warning", s, f"volume {rv:.1f}× o normal para este horário (tick volume, 15 min).", "volume")
        elif rv is not None and rv <= th["rvol_low"] and not clock.get("fx_closed"):
            add("info", s, f"volume só {rv:.1f}× o normal para o horário — mercado parado.", "volume")
        ex = r.get("exhaustion_pct")
        ch = r.get("change_24h")
        if ex is not None and ex >= th["exhaustion_pct"] and ch is not None:
            dir_ = "alta" if ch > 0 else "baixa"
            add("warning", s, f"{dir_} de {ch:+.2f}% em 24h: maior que {ex:.0f}% dos dias do histórico (movimento esticado).", "exhaustion")
        fm = r.get("vwap_flip_min")
        side = r.get("vwap_side")
        if fm is not None and fm <= th["flip_recent_min"] and side:
            lado = "acima" if side > 0 else "abaixo"
            add("info", s, f"cruzou para {lado} do VWAP 24h há {fm:.0f} min (mudança de polaridade).", "polarity")
        sa = r.get("spread_atr")
        if sa is not None and sa >= th["spread_atr_high"]:
            add("serious", s, f"spread = {sa*100:.0f}% do ATR M5: custo alto para scalping agora.", "cost")
        imb, n = r.get("flow_imbalance"), r.get("flow_n") or 0
        if imb is not None and abs(imb) >= th["flow_imbalance"] and n >= th["flow_min_n"]:
            lado = "comprador" if imb > 0 else "vendedor"
            tipo = "agressão real" if r.get("flow_mode") == "real" else "proxy de ticks"
            add("info", s, f"fluxo {lado} {abs(imb)*100:.0f}% nos últimos 5 min ({tipo}, n={n}).", "flow")
        bb, bs = r.get("big_buy"), r.get("big_sell")
        if bb is not None and bs is not None and (bb + bs) >= 3 and abs(bb - bs) >= 3:
            lado = "compra" if bb > bs else "venda"
            add("warning", s, f"lotes grandes concentrados na {lado}: {bb} compra × {bs} venda (5 min).", "flow")
    order = {"critical": 0, "serious": 1, "warning": 2, "info": 3}
    alerts.sort(key=lambda a: order[a["level"]])
    return alerts
