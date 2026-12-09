"""Monta o snapshot do dashboard: junta fonte de dado, relógio e métricas.

Cadência:
- rápido (a cada ciclo, ~2 s): tick, M1, ticks -> preço, Δ24h, VWAP,
  polaridade, fluxo, spread.
- lento (a cada `slow_every_s`, ~60 s): M5, H1 e os 28 pares -> volume
  relativo, exaustão, perfil horário, força das moedas.

Todas as chamadas ao MT5 acontecem numa única thread (a do loop), porque o
pacote MetaTrader5 não é thread-safe.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from src import live_clock as clock
from src import live_metrics as lm
from src.pairs import generate_pairs

UTC = timezone.utc


def fx_day_start(now: datetime) -> datetime:
    """Início do dia FX: último 17:00 de Nova York antes de `now`."""
    day = clock.local_now("NY", now).date()
    t = clock.local_to_utc("NY", day, 17, 0)
    return t if t <= now else clock.local_to_utc("NY", day - timedelta(days=1), 17, 0)


def jsonable(obj):
    if isinstance(obj, dict):
        return {k: jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return None if math.isnan(f) or math.isinf(f) else f
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    return obj


class Engine:
    def __init__(self, source, watchlist: list[str], suffix: str = "", slow_every_s: float = 60.0, thresholds: dict | None = None):
        self.src = source
        self.suffix = suffix
        self.watch = [s for s in watchlist if source.ensure_symbol(s)]
        self.missing = [s for s in watchlist if s not in self.watch]
        self.slow_every_s = slow_every_s
        self.thresholds = thresholds or {}
        self._slow_at = 0.0
        self._slow: dict[str, dict] = {}
        self._strength: dict = {}
        self._info = {s: source.symbol_info(s) for s in self.watch}
        self.src.detect_offset(self.watch)

    # -- parte lenta ---------------------------------------------------------------
    def _refresh_slow(self, now: datetime) -> None:
        for s in self.watch:
            m5 = self.src.rates(s, "M5")
            h1 = self.src.rates(s, "H1")
            self._slow[s] = {"m5": m5, "h1": h1, "profile": lm.hourly_profile(m5)}
        changes = {}
        for p in generate_pairs():
            sym = p + self.suffix
            if not self.src.ensure_symbol(sym):
                continue
            m5 = self.src.rates(sym, "M5")
            t = self.src.tick(sym)
            if m5.empty or t is None:
                continue
            price = (t["bid"] + t["ask"]) / 2
            changes[p] = {
                "24h": lm.pct_change(price, lm.price_at_or_before(m5, now - timedelta(hours=24))),
                "day": lm.pct_change(price, lm.price_at_or_before(m5, fx_day_start(now))),
            }
        self._strength = {
            "24h": lm.currency_strength({p: c["24h"] for p, c in changes.items()}),
            "day": lm.currency_strength({p: c["day"] for p, c in changes.items()}),
            "pairs_available": len(changes),
        }
        self._slow_at = time.monotonic()

    # -- por símbolo -----------------------------------------------------------------
    def _row(self, s: str, now: datetime) -> dict:
        info = self._info[s]
        t = self.src.tick(s)
        m1 = self.src.rates(s, "M1")
        slow = self._slow.get(s, {})
        m5, h1 = slow.get("m5", pd.DataFrame()), slow.get("h1", pd.DataFrame())
        row: dict = {"symbol": s, "description": info.get("description")}
        if t is None or m1.empty:
            row["error"] = "sem cotação"
            return row
        bid, ask = t["bid"], t["ask"]
        price = (bid + ask) / 2 if bid and ask else t["last"]
        pip, unit = lm.pip_size(info["digits"], info["point"])
        spread = (ask - bid) if bid and ask else None

        ref24 = lm.price_at_or_before(m1, now - timedelta(hours=24))
        if ref24 is None and not h1.empty:
            ref24 = lm.price_at_or_before(h1, now - timedelta(hours=24))
        ch24 = lm.pct_change(price, ref24)
        day0 = fx_day_start(now)
        ch_day = lm.pct_change(price, lm.price_at_or_before(m1, day0) if (m1.index[0] <= day0) else None)

        m1_24 = lm.window(m1, now, 24)
        vw = lm.vwap(m1_24)
        pol = lm.polarity(m1_24, vw, price, now)
        rng = lm.range_position(m1_24, price)

        closed_m5 = m5[m5.index + pd.Timedelta(minutes=5) <= now] if not m5.empty else m5
        atr_m5 = lm.atr(closed_m5, 14)
        p5 = lm.price_at_or_before(m1, now - timedelta(minutes=5))
        move5 = None if (atr_m5 in (None, 0) or p5 is None) else (price - p5) / atr_m5

        rv15 = lm.relative_volume(m5, now, n_bars=3) if not m5.empty else {"rvol": None}
        rv5 = lm.relative_volume(m5, now, n_bars=1) if not m5.empty else {"rvol": None}
        ex = lm.exhaustion(h1, ch24) if not h1.empty else {"percentile": None, "z": None}

        ticks = self.src.ticks(s)
        now_ms = int(now.timestamp() * 1000)
        f5 = lm.order_flow(ticks, now_ms, window_s=300)
        f1 = lm.order_flow(ticks, now_ms, window_s=60)

        spark = m1_24["close"].resample("10min").last().dropna() if not m1_24.empty else pd.Series(dtype=float)
        quote_age_s = (now - t["time_utc"]).total_seconds() if t.get("time_utc") else None

        row.update(
            {
                "price": price,
                "bid": bid,
                "ask": ask,
                "digits": info["digits"],
                "pip": pip,
                "unit": unit,
                "quote_age_s": quote_age_s,
                "change_24h": ch24,
                "change_day": ch_day,
                "exhaustion_pct": ex["percentile"],
                "exhaustion_z": ex["z"],
                "high_24h": rng["high"],
                "low_24h": rng["low"],
                "range_pos": rng["position"],
                "vwap_24h": vw,
                "vwap_side": pol["side"],
                "vwap_flip_min": pol["flip_minutes"],
                "atr_m5": atr_m5,
                "atr_m5_pips": None if atr_m5 is None else atr_m5 / pip,
                "move_5m_atr": move5,
                "spread": spread,
                "spread_pips": None if spread is None else spread / pip,
                "spread_atr": None if (spread is None or not atr_m5) else spread / atr_m5,
                "breakeven_1atr": None if (spread is None or not atr_m5) else lm.breakeven_hit_rate(atr_m5, spread),
                "rvol": rv15["rvol"],
                "rvol_5m": rv5["rvol"],
                "flow_mode": f5["mode"],
                "flow_imbalance": f5["imbalance"],
                "flow_delta": f5["delta"],
                "flow_n": f5["n"],
                "flow_imbalance_1m": f1["imbalance"],
                "big_buy": f5["big_buy"],
                "big_sell": f5["big_sell"],
                "big_threshold": f5["big_threshold"],
                "hourly_profile": slow.get("profile"),
                "spark": [float(v) for v in spark.to_numpy()],
                "spark_start_utc": spark.index[0].strftime("%Y-%m-%dT%H:%M:%SZ") if len(spark) else None,
                "lot": {k: info[k] for k in ("tick_size", "tick_value", "volume_min", "volume_step", "volume_max")},
            }
        )
        return row

    def snapshot(self) -> dict:
        now = self.src.now()
        if time.monotonic() - self._slow_at >= self.slow_every_s or not self._slow:
            self._refresh_slow(now)
        rows = []
        for s in self.watch:
            try:
                rows.append(self._row(s, now))
            except Exception as exc:  # um símbolo com problema não derruba a tela
                rows.append({"symbol": s, "error": f"{type(exc).__name__}: {exc}"})
        clk = clock.clock_snapshot(now)
        alerts = lm.build_alerts([r for r in rows if "error" not in r], clk, self.thresholds)
        return jsonable(
            {
                "generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "demo": self.src.is_demo,
                "source": self.src.name,
                "account": getattr(self.src, "account", {}),
                "server_offset": {"source": getattr(self.src, "offset_source", None), "hours": (getattr(self.src, "offset_s", 0) or 0) / 3600},
                "missing_symbols": self.missing,
                "clock": clk,
                "rows": rows,
                "strength": self._strength,
                "alerts": alerts,
                "thresholds": {**lm.DEFAULT_THRESHOLDS, **self.thresholds},
            }
        )
