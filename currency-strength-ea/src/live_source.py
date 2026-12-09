"""Fontes de dado do dashboard ao vivo.

- `MT5Source`: dado real do terminal MT5 aberto e logado (Windows). Usa o
  mesmo `src/mt5_connector.connect()` do resto do projeto — nenhuma
  credencial passa por aqui.
- `DemoSource`: dado SINTÉTICO, só para ver a tela funcionando sem MT5 (ex.:
  num Mac/Linux, ou com o mercado fechado). Todo snapshot gerado por ela sai
  marcado `demo=True` e a tela mostra uma faixa "DEMO — dados sintéticos".
  Nunca usar para decidir trade.

Horário do servidor: o MT5 devolve timestamps no fuso do SERVIDOR da
corretora, escritos como se fossem UTC (a Exness usa UTC+0, muitas outras
UTC+2/+3). O deslocamento é detectado comparando o último tick com o relógio
local (só quando o tick é recente) ou fixado por `MT5_SERVER_UTC_OFFSET`.
"""

from __future__ import annotations

import os
import time
import zlib
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

UTC = timezone.utc
TIMEFRAMES = ("M1", "M5", "H1")
BARS = {"M1": 1600, "M5": 6500, "H1": 3200}  # ~26h, ~4 semanas, ~5 meses de pregão
TICK_LOOKBACK_S = 1800


def _empty_ticks() -> pd.DataFrame:
    return pd.DataFrame(columns=["time_msc", "bid", "ask", "last", "volume_real", "flags"])


class MT5Source:
    is_demo = False
    name = "MT5"

    def __init__(self, mt5_module):
        self.mt5 = mt5_module
        self._tf = {"M1": mt5_module.TIMEFRAME_M1, "M5": mt5_module.TIMEFRAME_M5, "H1": mt5_module.TIMEFRAME_H1}
        self.offset_s: int | None = None
        env = os.environ.get("MT5_SERVER_UTC_OFFSET")
        if env not in (None, ""):
            self.offset_s = int(float(env) * 3600)
        self.offset_source = "env" if self.offset_s is not None else "pending"
        acc = mt5_module.account_info()
        self.account = {
            "server": getattr(acc, "server", None),
            "currency": getattr(acc, "currency", None),
            "balance": getattr(acc, "balance", None),
        }

    # -- horário ----------------------------------------------------------------
    def detect_offset(self, symbols: list[str]) -> None:
        if self.offset_source == "env" or self.offset_source == "detected":
            return
        now = time.time()
        for s in symbols:
            t = self.mt5.symbol_info_tick(s)
            if t is None or not t.time:
                continue
            diff = t.time - now
            hours = round(diff / 3600)
            if abs(diff - hours * 3600) < 120:  # tick fresco: sobra < 2 min
                self.offset_s = int(hours * 3600)
                self.offset_source = "detected"
                return
        if self.offset_s is None:
            self.offset_s = 0
            self.offset_source = "assumed_0"

    def now(self) -> datetime:
        return datetime.now(UTC)

    def _to_utc_index(self, epoch_s) -> pd.DatetimeIndex:
        return pd.to_datetime(np.asarray(epoch_s, dtype="int64") - (self.offset_s or 0), unit="s", utc=True)

    # -- símbolos ----------------------------------------------------------------
    def ensure_symbol(self, symbol: str) -> bool:
        info = self.mt5.symbol_info(symbol)
        if info is None:
            return False
        if not info.visible:
            self.mt5.symbol_select(symbol, True)
        return True

    def symbol_info(self, symbol: str) -> dict | None:
        i = self.mt5.symbol_info(symbol)
        if i is None:
            return None
        return {
            "digits": i.digits,
            "point": i.point,
            "tick_size": i.trade_tick_size,
            "tick_value": i.trade_tick_value,
            "volume_min": i.volume_min,
            "volume_step": i.volume_step,
            "volume_max": i.volume_max,
            "description": i.description,
        }

    def tick(self, symbol: str) -> dict | None:
        t = self.mt5.symbol_info_tick(symbol)
        if t is None:
            return None
        return {
            "bid": t.bid,
            "ask": t.ask,
            "last": t.last,
            "time_utc": datetime.fromtimestamp(t.time - (self.offset_s or 0), UTC),
        }

    def rates(self, symbol: str, tf: str) -> pd.DataFrame:
        r = self.mt5.copy_rates_from_pos(symbol, self._tf[tf], 0, BARS[tf])
        if r is None or len(r) == 0:
            return pd.DataFrame(columns=["open", "high", "low", "close", "tick_volume"])
        df = pd.DataFrame(r)
        df.index = self._to_utc_index(df["time"])
        return df[["open", "high", "low", "close", "tick_volume"]].astype(float)

    def ticks(self, symbol: str) -> pd.DataFrame:
        # O MT5 não é consistente sobre o fuso do `date_from`; pedir a partir do
        # menor entre "agora UTC" e "agora no servidor" garante a janela inteira
        # (no pior caso vêm algumas horas a mais), e o corte exato é feito
        # depois, já em UTC.
        utc_now = int(time.time())
        start = min(utc_now, utc_now + (self.offset_s or 0)) - TICK_LOOKBACK_S
        t = self.mt5.copy_ticks_from(symbol, start, 300_000, self.mt5.COPY_TICKS_ALL)
        if t is None or len(t) == 0:
            return _empty_ticks()
        df = pd.DataFrame(t)
        df["time_msc"] = df["time_msc"].astype("int64") - (self.offset_s or 0) * 1000
        df = df[df["time_msc"] >= (utc_now - TICK_LOOKBACK_S) * 1000]
        return df[["time_msc", "bid", "ask", "last", "volume_real", "flags"]]


# --- Fonte sintética -----------------------------------------------------------------

DEMO_ANCHORS = {"EUR": 1.08, "GBP": 1.27, "AUD": 0.66, "NZD": 0.60, "USD": 1.0, "CAD": 0.73, "CHF": 1.12, "JPY": 0.0067}
DEMO_VOL = {"EUR": 0.00015, "GBP": 0.0002, "AUD": 0.00025, "NZD": 0.00025, "USD": 0.00012, "CAD": 0.00015, "CHF": 0.00018, "JPY": 0.0002}
DEMO_INDEX = "WIN_DEMO"


def _hour_activity(hours: np.ndarray) -> np.ndarray:
    """Padrão intradiário de atividade (UTC): baixa na madrugada, pico em
    Londres e no overlap com NY — só para o demo parecer um dia de mercado."""
    base = 0.35 + 0.25 * ((hours >= 0) & (hours < 7))
    base = base + 0.9 * ((hours >= 7) & (hours < 12)) + 1.3 * ((hours >= 12) & (hours < 16)) + 0.6 * ((hours >= 16) & (hours < 20))
    return base


class DemoSource:
    is_demo = True
    name = "DEMO"
    offset_source = "demo"
    account = {"server": "demo", "currency": "USD", "balance": None}

    def __init__(self, seed: int = 7):
        self.rng = np.random.default_rng(seed)
        self.t0 = datetime.now(UTC).replace(second=0, microsecond=0)
        n_m1 = 30 * 24 * 60
        idx = pd.date_range(end=self.t0 - timedelta(minutes=1), periods=n_m1, freq="1min", tz=UTC)
        act = _hour_activity(idx.hour.to_numpy())
        self.idx = idx
        self.act = act
        self.cur_logs: dict[str, np.ndarray] = {}
        for c, v in DEMO_VOL.items():
            steps = self.rng.normal(0, v, n_m1) * act
            if c == "USD":
                steps += 0.0000025  # dólar ganhando força: dá algo para ver
            self.cur_logs[c] = np.cumsum(steps)
        self.idx_log = np.cumsum(self.rng.normal(0, 0.0004, n_m1) * act)
        self._m1_cache: dict[str, pd.DataFrame] = {}
        self._h1_old: dict[str, pd.DataFrame] = {}
        self.ticks_store: dict[str, pd.DataFrame] = {}

    def detect_offset(self, symbols: list[str]) -> None:
        return

    def now(self) -> datetime:
        return datetime.now(UTC)

    def _advance(self) -> None:
        """Estende a série até o minuto atual, para o demo andar ao vivo."""
        now_min = datetime.now(UTC).replace(second=0, microsecond=0)
        last = self.idx[-1]
        n_new = int((now_min - last).total_seconds() // 60) - 1
        if n_new <= 0:
            return
        new_idx = pd.date_range(start=last + timedelta(minutes=1), periods=n_new, freq="1min", tz=UTC)
        act = _hour_activity(new_idx.hour.to_numpy())
        for c, v in DEMO_VOL.items():
            self.cur_logs[c] = np.concatenate([self.cur_logs[c], self.cur_logs[c][-1] + np.cumsum(self.rng.normal(0, v, n_new) * act)])
        self.idx_log = np.concatenate([self.idx_log, self.idx_log[-1] + np.cumsum(self.rng.normal(0, 0.0004, n_new) * act)])
        self.idx = self.idx.append(new_idx)
        self.act = np.concatenate([self.act, act])
        self._m1_cache.clear()

    def _log_series(self, symbol: str) -> tuple[np.ndarray, float]:
        if symbol == DEMO_INDEX:
            return self.idx_log, 128_000.0
        base, quote = symbol[:3], symbol[3:6]
        anchor = DEMO_ANCHORS[base] / DEMO_ANCHORS[quote]
        return self.cur_logs[base] - self.cur_logs[quote], anchor

    def ensure_symbol(self, symbol: str) -> bool:
        return symbol == DEMO_INDEX or (len(symbol) == 6 and symbol[:3] in DEMO_ANCHORS and symbol[3:] in DEMO_ANCHORS)

    def symbol_info(self, symbol: str) -> dict | None:
        if symbol == DEMO_INDEX:
            return {"digits": 0, "point": 5.0, "tick_size": 5.0, "tick_value": 1.0, "volume_min": 1, "volume_step": 1, "volume_max": 500, "description": "Índice sintético (demo, fluxo de bolsa)"}
        jpy = symbol.endswith("JPY")
        point = 0.001 if jpy else 0.00001
        return {"digits": 3 if jpy else 5, "point": point, "tick_size": point, "tick_value": 0.65 if jpy else 1.0, "volume_min": 0.01, "volume_step": 0.01, "volume_max": 200, "description": "par sintético (demo)"}

    def _m1(self, symbol: str) -> pd.DataFrame:
        self._advance()
        if symbol in self._m1_cache:
            return self._m1_cache[symbol]
        logs, anchor = self._log_series(symbol)
        close = anchor * np.exp(logs)
        open_ = np.concatenate([[close[0]], close[:-1]])
        rng = np.random.default_rng(zlib.crc32(symbol.encode()))
        wig = np.abs(rng.normal(0, 0.0001, len(close))) * close * self.act
        df = pd.DataFrame(
            {
                "open": open_,
                "high": np.maximum(open_, close) + wig,
                "low": np.minimum(open_, close) - wig,
                "close": close,
                "tick_volume": np.maximum(1, rng.poisson(40 * self.act)),
            },
            index=self.idx,
        )
        df = df[df.index.dayofweek < 5]  # sem fim de semana, como no mercado
        self._m1_cache[symbol] = df
        return df

    def _h1_history(self, symbol: str, first_close: float, start: pd.Timestamp) -> pd.DataFrame:
        if symbol not in self._h1_old:
            rng = np.random.default_rng(zlib.crc32(symbol.encode()) + 1)
            idx = pd.date_range(end=start - timedelta(hours=1), periods=120 * 24, freq="1h", tz=UTC)
            vol = 0.0035 if symbol == DEMO_INDEX else 0.0016
            logs = np.cumsum(rng.normal(0, vol, len(idx))[::-1])[::-1]
            close = first_close * np.exp(logs - logs[-1])
            open_ = np.concatenate([[close[0]], close[:-1]])
            df = pd.DataFrame({"open": open_, "high": np.maximum(open_, close) * 1.0004, "low": np.minimum(open_, close) * 0.9996, "close": close, "tick_volume": 2400.0}, index=idx)
            self._h1_old[symbol] = df[df.index.dayofweek < 5]
        return self._h1_old[symbol]

    def rates(self, symbol: str, tf: str) -> pd.DataFrame:
        m1 = self._m1(symbol)
        if tf == "M1":
            return m1.iloc[-BARS["M1"]:]
        rule = "5min" if tf == "M5" else "1h"
        agg = m1.resample(rule).agg({"open": "first", "high": "max", "low": "min", "close": "last", "tick_volume": "sum"}).dropna()
        if tf == "H1":
            agg = pd.concat([self._h1_history(symbol, float(m1["open"].iloc[0]), agg.index[0]), agg])
        return agg.iloc[-BARS[tf]:]

    def tick(self, symbol: str) -> dict | None:
        m1 = self._m1(symbol)
        mid = float(m1["close"].iloc[-1]) * (1 + self.rng.normal(0, 0.00003))
        info = self.symbol_info(symbol)
        half = info["point"] * (1 if symbol == DEMO_INDEX else 6 if "JPY" in symbol and symbol.startswith(("GBP", "AUD", "NZD", "CAD", "CHF")) else 4)
        if symbol == DEMO_INDEX:
            mid = round(mid / 5) * 5
        return {"bid": mid - half, "ask": mid + half, "last": mid, "time_utc": datetime.now(UTC)}

    def ticks(self, symbol: str) -> pd.DataFrame:
        now_ms = int(time.time() * 1000)
        store = self.ticks_store.get(symbol)
        start_ms = now_ms - TICK_LOOKBACK_S * 1000 if store is None or store.empty else int(store["time_msc"].iloc[-1]) + 1
        n = max(0, int((now_ms - start_ms) / 1000 * (3 if symbol == DEMO_INDEX else 1.5)))
        if n:
            t = np.sort(self.rng.integers(start_ms, now_ms, n))
            mid0 = self.tick(symbol)["last"]
            drift = self.rng.normal(0, 1)  # viés de fluxo que muda a cada chamada
            steps = self.rng.normal(drift * 0.15, 1, n)
            info = self.symbol_info(symbol)
            mid = mid0 + np.cumsum(steps) * info["point"] * (1 if symbol == DEMO_INDEX else 2) * 0.3
            if symbol == DEMO_INDEX:
                buy = steps > 0
                flags = np.where(buy, 32, 64) | 8 | 16
                vol = np.where(self.rng.random(n) < 0.01, self.rng.integers(50, 300, n), self.rng.integers(1, 10, n)).astype(float)
                last = np.round(mid / 5) * 5
                new = pd.DataFrame({"time_msc": t, "bid": last - 5, "ask": last + 5, "last": last, "volume_real": vol, "flags": flags})
            else:
                new = pd.DataFrame({"time_msc": t, "bid": mid - info["point"] * 4, "ask": mid + info["point"] * 4, "last": 0.0, "volume_real": 0.0, "flags": 6})
            store = new if store is None else pd.concat([store, new], ignore_index=True)
            store = store[store["time_msc"] >= now_ms - TICK_LOOKBACK_S * 1000]
            self.ticks_store[symbol] = store
        return self.ticks_store.get(symbol, _empty_ticks())
