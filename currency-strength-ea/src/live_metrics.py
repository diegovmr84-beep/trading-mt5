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
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from src.pairs import CURRENCY_PRECEDENCE, split_pair

# Flags de tick do MT5 (constantes do pacote MetaTrader5, repetidas aqui para
# não depender do pacote nos testes).
TICK_FLAG_BUY = 32
TICK_FLAG_SELL = 64


# --- Unidades ---------------------------------------------------------------------


def pip_size(digits: int, point: float, fx: bool = True) -> tuple[float, str]:
    """Unidade de distância mostrada na tela.

    - FX (5 ou 3 casas): pip = 10 points.
    - Índices, ouro, petróleo, BTC (`fx=False`): "pontos" = 1,00 do preço, que é
      como se fala nesses mercados (USTEC andou 40 pontos, ouro andou 5 dólares).
    """
    if not fx:
        return 1.0, "pts"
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


# --- Níveis-chave do dia ------------------------------------------------------------


def key_levels(m5: pd.DataFrame, now: datetime, day_start: datetime, prev_day_start: datetime,
               cash_open: datetime | None, or_minutes: int, overnight: bool, price: float) -> dict:
    """Níveis que scalpers de índice/ouro/petróleo olham, calculados do M5:

    - PDH/PDL/PDC: máxima, mínima e fechamento do dia anterior do ativo.
    - Abertura do dia, máxima e mínima do dia até agora (inclui o preço atual).
    - ONH/ONL: máxima/mínima "overnight" (início do dia até o pregão principal).
    - ORH/ORL: faixa dos primeiros `or_minutes` do pregão principal.
    - VWAP do dia: desde o início do dia, ponderado por tick volume.
    """
    step = pd.Timedelta(minutes=5)
    out: dict = {"levels": [], "day_open": None, "vwap_day": None}
    if m5.empty:
        return out
    today = m5[(m5.index >= day_start) & (m5.index < now)]
    prev = m5[(m5.index >= prev_day_start) & (m5.index < day_start)]
    lv = []
    if not prev.empty:
        lv += [("PDH", float(prev["high"].max())), ("PDL", float(prev["low"].min())), ("PDC", float(prev["close"].iloc[-1]))]
    if not today.empty:
        out["day_open"] = float(today["open"].iloc[0])
        out["vwap_day"] = vwap(today)
        lv += [("Abertura", out["day_open"]),
               ("Máx. dia", max(float(today["high"].max()), price)),
               ("Mín. dia", min(float(today["low"].min()), price))]
    if cash_open is not None and day_start <= cash_open:
        if overnight:
            on = today[today.index < cash_open]
            if not on.empty:
                lv += [("ONH", float(on["high"].max())), ("ONL", float(on["low"].min()))]
        or_end = cash_open + timedelta(minutes=or_minutes)
        if now >= or_end:
            orb = today[(today.index >= cash_open) & (today.index + step <= or_end)]
            if not orb.empty:
                lv += [("ORH", float(orb["high"].max())), ("ORL", float(orb["low"].min()))]
    if out["vwap_day"] is not None:
        lv.append(("VWAP dia", out["vwap_day"]))
    out["levels"] = [{"name": n, "price": p} for n, p in lv]
    return out


def nearest_levels(levels: list[dict], price: float, atr_value: float | None) -> dict:
    """Nível mais próximo acima e abaixo do preço, com a distância em ATR.
    Ignora "Máx./Mín. dia" (o preço sempre está colado num deles)."""
    res = {"above": None, "below": None}
    usable = [l for l in levels if l["name"] not in ("Máx. dia", "Mín. dia")]
    above = [l for l in usable if l["price"] > price]
    below = [l for l in usable if l["price"] < price]
    for side, group, key in (("above", above, min), ("below", below, max)):
        if group:
            l = key(group, key=lambda x: x["price"])
            dist = abs(l["price"] - price)
            res[side] = {**l, "dist": dist, "dist_atr": None if not atr_value else dist / atr_value}
    return res


# --- Conta: desempenho do dia --------------------------------------------------------


def account_day_stats(closed: list[dict], floating: float | None = None, daily_loss_limit: float | None = None,
                      max_trades: int | None = None) -> dict:
    """Estatística do dia a partir dos trades FECHADOS (`pnl` líquido de
    comissão e swap, `time` UTC), em ordem de fechamento."""
    pnls = [float(t["pnl"]) for t in closed]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    net = float(sum(pnls))
    streak = 0
    for p in reversed(pnls):
        if p < 0:
            streak += 1
        else:
            break
    cum = np.cumsum(pnls) if pnls else np.array([0.0])
    peak = np.maximum.accumulate(np.concatenate([[0.0], cum]))
    dd = float((np.concatenate([[0.0], cum]) - peak).min())
    total_now = net + (floating or 0.0)
    limit_hit = daily_loss_limit is not None and daily_loss_limit > 0 and total_now <= -daily_loss_limit
    return {
        "trades": len(pnls),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": None if not pnls else len(wins) / len(pnls),
        "net": net,
        "avg_win": float(np.mean(wins)) if wins else None,
        "avg_loss": float(np.mean(losses)) if losses else None,
        "payoff": (float(np.mean(wins)) / abs(float(np.mean(losses)))) if wins and losses else None,
        "loss_streak": streak,
        "max_drawdown": dd,
        "floating": floating,
        "net_with_floating": total_now,
        "daily_loss_limit": daily_loss_limit,
        "limit_used": None if not daily_loss_limit else max(0.0, -total_now) / daily_loss_limit,
        "limit_hit": bool(limit_hit),
        "max_trades": max_trades,
        "max_trades_hit": bool(max_trades and len(pnls) >= max_trades),
    }


# --- Períodos HMR da Exness ----------------------------------------------------------

_DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def hmr_window(period: dict, now: datetime) -> tuple[datetime, datetime] | None:
    """Converte um período HMR em (início, fim) UTC.

    - `regular`: datas absolutas "YYYY-MM-DD HH:MM:SS" (horário do servidor,
      tratado como UTC — a Exness opera em UTC+0).
    - `periodic`: semanal, "Day, HH:MM:SS". Devolve a ocorrência em curso ou
      a próxima.
    """
    from datetime import timezone as _tz

    st, en = str(period.get("start_time", "")), str(period.get("end_time", ""))
    try:
        if period.get("event_type") == "periodic" or "," in st:
            def parse(x):
                d, t = [y.strip() for y in x.split(",", 1)]
                h, m, *sec = [int(v) for v in t.split(":")]
                return _DAYS[d[:3].lower()], h, m, (sec[0] if sec else 0)
            (sd, sh, sm, ss), (ed, eh, em, es) = parse(st), parse(en)
            week0 = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
            for wk in (-1, 0, 1):
                base = week0 + timedelta(weeks=wk)
                start = base + timedelta(days=sd, hours=sh, minutes=sm, seconds=ss)
                end = base + timedelta(days=ed, hours=eh, minutes=em, seconds=es)
                if end <= start:
                    end += timedelta(weeks=1)
                if end > now:
                    return start, end
            return None
        start = datetime.fromisoformat(st.replace("Z", "+00:00"))
        end = datetime.fromisoformat(en.replace("Z", "+00:00"))
        if start.tzinfo is None:
            start = start.replace(tzinfo=_tz.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=_tz.utc)
        return (start, end) if end > now else None
    except (ValueError, KeyError, IndexError):
        return None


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
    "level_near_atr": 0.5,
    "stale_quote_s": 120,
    "loss_streak": 3,
    "funding_extreme": 0.0005,   # 0,05% por 8h
    "oi_jump_pct": 1.0,          # variação de OI em 15 min
}


def build_alerts(rows: list[dict], clock: dict, th: dict | None = None, account: dict | None = None,
                 hmr: list[dict] | None = None, now: datetime | None = None, news: list[dict] | None = None,
                 stop_k: int = 1, dxy: dict | None = None, flips: list | None = None) -> list[dict]:
    """Converte o estado em frases curtas e acionáveis: conta, notícia, horário, viés de cada
    ativo (o voto das colunas, calibrado no histórico do ativo), viés que virou (hora de
    rever a saída), dólar (DXY) e custo. O que cada coluna já mostra com cor (nível perto,
    cruzou o VWAP, volume, exaustão) não vira alerta sozinho: entra no viés."""
    th = {**DEFAULT_THRESHOLDS, **(th or {})}
    alerts: list[dict] = []

    def add(level: str, symbol: str | None, text: str, kind: str, tone: str = "neutral"):
        """tone: positive (alta/a favor, verde), negative (baixa/risco, vermelho), neutral (amarelo)."""
        alerts.append({"level": level, "symbol": symbol, "text": text, "kind": kind, "tone": tone})

    if account:
        st = account.get("day") or {}
        if st.get("limit_hit"):
            add("critical", None, f"Limite de perda do dia atingido ({st['net_with_floating']:.2f}). Pare de operar hoje.", "account", "negative")
        elif st.get("limit_used") is not None and st["limit_used"] >= 0.7:
            add("serious", None, f"Já usou {st['limit_used']*100:.0f}% do limite de perda do dia.", "account", "negative")
        if st.get("loss_streak", 0) >= th["loss_streak"]:
            add("serious", None, f"{st['loss_streak']} perdas seguidas. Pausa antes do próximo trade.", "account", "negative")
        if st.get("max_trades_hit"):
            add("warning", None, f"Atingiu o máximo de {st['max_trades']} trades do dia.", "account")

    if clock.get("rollover"):
        add("warning", None, "Perto da pausa CME / rollover (16h-19h de NY): spread costuma abrir.", "clock")
    for v in news or []:
        if v.get("impact") != "High":
            continue
        m = v["minutes_from_now"]
        quem = ", ".join(v["assets"][:6]) + ("…" if len(v["assets"]) > 6 else "")
        if 0 <= m <= 30:
            typ = v.get("typical") or {}
            top = typ.get("top")
            txt = f"{v['label']} em {m} min ({quem})."
            if top and top.get("range_ratio"):
                txt += f" Na hora seguinte, {typ['top_asset']} costuma mexer {top['range_ratio']:.1f}× o normal"
                if top.get("retrace") is not None and top.get("n_retrace", 0) >= 3:
                    txt += f"; o 1º movimento de 5 min devolve metade ou mais em {top['retrace']*100:.0f}% das vezes"
                txt += f" ({typ.get('events', 0)} notícias medidas)."
                st = top.get("stop_typ")
                if st is not None and top.get("n_stop", 0) >= 3:
                    ps = (top.get("p_stop") or {}).get(stop_k)
                    txt += (f" Nos 15 min, metade das vezes anda {st:.1f} ATR M5 contra qualquer lado: stop que aguenta ≥ {st:.1f} ATR"
                            + (f"; o seu de {stop_k}× seria tocado em {ps*100:.0f}% das vezes." if ps is not None else "."))
                else:
                    txt += f" Stop de {stop_k}× ATR M5 costuma ser pequeno nessa hora."
            else:
                txt += f" Ainda sem reação medida para esse tipo de notícia. Stop de {stop_k}× ATR M5 costuma ser pequeno nessa hora."
            for it in v.get("items", []):
                if it.get("if_above") or it.get("if_below"):
                    txt += f" Antes, com {it['title_pt']} acima da projeção: {it.get('if_above') or 'sem caso'}; abaixo: {it.get('if_below') or 'sem caso'}."
                    break
            add("serious" if m <= 15 else "warning", None, txt, "news")
        elif -60 <= m < 0:
            done = [i for i in v.get("items", []) if i.get("actual") and i.get("sign") is not None]
            if done:
                i = done[0]
                proj = i.get("basis") == "projeção"
                rel = {1: "acima d", 0: "em linha com ", -1: "abaixo d"}[i["sign"]]
                ref = "a projeção" if proj else "o anterior"      # "acima d" + "a projeção" = "acima da projeção"
                txt = (f"{v['label']}: {i['title_pt']} saiu {i['actual']}, {rel}{ref}"
                       + (f" ({i['forecast'] if proj else i.get('previous')})" if (i.get("forecast") or i.get("previous")) else "") + ".")
                txt += f" Nas outras vezes assim: {i['after']}." if i.get("after") else " Primeira vez com esse resultado lançado: ainda sem histórico."
                add("warning", None, txt, "news")
            elif m >= -15:
                add("warning", None, f"{v['label']} saiu há {-m} min: janela pós-notícia, spread e volatilidade acima do normal. "
                    "Lance o valor divulgado na agenda para o estudo de direção.", "news")

    for e in clock.get("events", []):
        if e.get("key") == "news":
            continue
        m = e["minutes_from_now"]
        quem = ", ".join(e.get("assets") or [])
        if 0 <= m <= th["event_soon_min"]:
            add("warning", None, f"{e['label']} em {m} min ({quem}) — {e['note']}.", "clock")
        elif -5 <= m < 0:
            add("warning", None, f"{e['label']} há {-m} min ({quem}) — {e['note']}.", "clock")

    for key, b in (clock.get("bands") or {}).items():
        lab = next((x["label"] for x in clock.get("sessions", []) if x["key"] == key), key)
        m = b.get("minutes_to_start")
        if m is None:
            continue
        ends = datetime.strptime(b["band_utc"][1], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) if now is not None else None
        quem = ", ".join(b["assets"][:5])
        if 0 < m <= 10:
            add("warning", None, f"Em {m} min começa a faixa mais volátil de {lab} ({b['ratio']:.1f}× o movimento normal, medido em {quem}): "
                "boa hora para scalp, com spread normal.", "clock", "positive")
        elif b.get("active") and -10 <= m <= 0 and ends is not None:
            add("info", None, f"Faixa mais volátil de {lab} em andamento até {ends:%H:%M} UTC ({b['ratio']:.1f}× o normal em {quem}).", "clock", "positive")

    for key, fl in flips or []:
        mins = (now - fl["at"]).total_seconds() / 60 if now is not None else 0
        de = fl["from"].upper()
        para = fl["to"] if fl["to"] != "neutro" else "neutro"
        lado = "comprado" if "compra" in fl["from"] else "vendido"
        txt = (f"viés virou de {de} para {para}" + (f" há {mins:.0f} min" if mins >= 1 else "") +
               (f" (preço {fl['price']:.5g})" if fl.get("price") else "") +
               f". Se está {lado}, hora de proteger ou sair: os sinais que sustentavam a entrada perderam força.")
        add("serious", fl["symbol"], txt, "bias", "negative" if "compra" in fl["from"] else "positive")

    if dxy and dxy.get("state"):
        st = dxy["state"]
        if st["dir"] and st["confirm"] >= 1:
            ups = [a["key"] for a in dxy["assets"] if a["push"] == 1 and abs(a["r"] or 0) >= 0.5]
            dns = [a["key"] for a in dxy["assets"] if a["push"] == -1 and abs(a["r"] or 0) >= 0.5]
            txt = f"Dólar {st['word']} ({st['text']})."
            if dns:
                txt += f" Pressão de venda: {', '.join(dns)}."
            if ups:
                txt += f" Pressão de compra: {', '.join(ups)}."
            if not (ups or dns):
                txt += " Nenhum ativo do painel com ligação forte ao dólar nos últimos 10 dias."
            add("warning", None, txt, "dxy", "neutral")
        if st.get("turning"):
            add("warning", None, f"DXY pode estar virando: voltou para o outro lado do VWAP e os 15 min vão contra o dia ({st['text']}). "
                "O empurrão do dólar perde força.", "dxy")

    if hmr and now is not None:
        for p in hmr:
            win = hmr_window(p, now)
            if win is None:
                continue
            start, end = win
            insts = ", ".join(p.get("instruments", [])[:6])
            if start <= now < end:
                add("critical", None, f"Exness em margem elevada (HMR, alavancagem máx. {p.get('leverage')}) até {end:%H:%M} UTC: {insts}. Notícia forte.", "news")
            elif 0 <= (start - now).total_seconds() / 60 <= 60:
                add("serious", None, f"HMR começa em {int((start - now).total_seconds() // 60)} min ({start:%H:%M} UTC): {insts}. Notícia forte agendada.", "news")

    costly: list[tuple] = []
    cme_pause = any(x.get("key") == "cme_break" and x.get("state") == "open" for x in clock.get("sessions", []))
    for r in rows:
        s = r["symbol"]
        age = r.get("quote_age_s")
        if age is not None and age - (r.get("feed_delay_s") or 0) >= th["stale_quote_s"]:
            # mercado fechado de propósito (pausa da CME, fim de semana): o aviso de horário já diz isso
            closed = r.get("market_closed") or (clock.get("fx_closed") and r.get("asset_class") != "cripto") or (
                cme_pause and r.get("asset_class") in ("índice", "metal", "energia"))
            if not closed:
                add("serious", s, f"cotação parada há {age/60:.0f} min (sem feed ou mercado fechado).", "clock")
            continue
        b = r.get("bias") or {}
        sa = None if r.get("key") == "DXY" else r.get("spread_stop", r.get("spread_atr"))   # DXY: referência, não negociado
        if sa is not None and sa >= th["spread_atr_high"]:
            costly.append((r.get("key") or s, s, sa))
        if b.get("strong") and r.get("key") != "DXY" and (r.get("feed_delay_s") or 0) < 300:   # atrasado: só contexto
            d = b["dir"]
            nomes = {"change_day": "dia de tendência", "exhaustion_pct": "exaustão", "vwap_flip_min": "VWAP", "rvol": "volume",
                     "flow_imbalance": "fluxo", "move_5m_atr": "pico de 5 min", "hit": "acerto histórico"}
            pro = sorted([(v["w"], nomes.get(c, c)) for c, v in b["cols"].items() if v["dir"] == d], reverse=True)
            if b.get("dxy") and b["dxy"]["dir"] == d:
                pro.append((b["dxy"]["w"], "DXY"))
            lado = "COMPRA" if d > 0 else "VENDA"
            base = f"viés de {lado}: {b['n_for']} a favor, {b['n_against']} contra ({', '.join(n for _, n in pro[:4])})"
            if b.get("nogo"):
                add("warning", s, base + f", mas NÃO opere agora: {b['nogo']}.", "bias")
            else:
                cst = f" Spread = {sa * 100:.0f}% do stop." if sa is not None else ""
                add("serious", s, base + "." + cst + " Confira o nível no caminho do alvo antes de entrar.", "bias",
                    "positive" if d > 0 else "negative")
        hit = r.get("hit") or {}
        if hit.get("verdict") == "favorável" and not b.get("strong"):
            add("warning", s, f"histórico favorece {hit['side'].upper()}: {hit['p']*100:.0f}% de acerto 1:1 (stop {hit.get('k', 1)}× ATR) em situação igual "
                f"({hit['condition']}; precisa {hit['need']*100:.0f}%, amostra ≈{hit['n_eff']:.0f}), mas as outras colunas não confirmam.",
                "study", "positive" if hit["side"] == "compra" else "negative")
        bb, bs = r.get("big_buy"), r.get("big_sell")
        if bb is not None and bs is not None and (bb + bs) >= 3 and abs(bb - bs) >= 3:
            lado = "compra" if bb > bs else "venda"
            add("warning", s, f"lotes grandes concentrados na {lado}: {bb} compra × {bs} venda (5 min).", "flow",
                "positive" if bb > bs else "negative")
        d = r.get("derivatives") or {}
        fr = d.get("funding_rate")
        if fr is not None and abs(fr) >= th["funding_extreme"]:
            lado = "comprados pagando caro (excesso de alavancagem na compra)" if fr > 0 else "vendidos pagando (excesso na venda)"
            add("warning", s, f"funding {fr*100:.3f}%/8h: {lado}.", "derivatives")
        oi = d.get("oi_change_15m_pct")
        if oi is not None and abs(oi) >= th["oi_jump_pct"]:
            add("info", s, f"open interest {oi:+.1f}% em 15 min ({'posições abrindo' if oi > 0 else 'posições fechando/liquidando'}).", "derivatives")
    if len(costly) == 1:
        k, sym, sa = costly[0]
        add("serious", sym, f"spread = {sa*100:.0f}% do stop ({stop_k}× ATR M5): custo alto para scalping agora.", "cost", "negative")
    elif costly:
        costly.sort(key=lambda x: -x[2])
        lst = ", ".join(f"{k} {sa*100:.0f}%" for k, _, sa in costly)
        add("serious", None, f"Custo alto agora (spread ≥ {th['spread_atr_high']*100:.0f}% do stop de {stop_k}× ATR M5) em {len(costly)} ativos: {lst}.",
            "cost", "negative")
    order = {"critical": 0, "serious": 1, "warning": 2, "info": 3}
    alerts.sort(key=lambda a: order[a["level"]])
    return alerts
