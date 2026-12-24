"""Fontes de dado do dashboard — todas com a mesma interface.

- `MT5Source`: terminal MT5 aberto e logado (Windows). Cobre TODOS os ativos,
  inclusive USTEC/US30/US500/JP225. Também lê a conta: saldo, posições e
  negócios fechados do dia. Nenhuma credencial passa por aqui.
- `ExnessSource`: Trader API oficial da Exness (qualquer SO). Cobre ouro,
  prata, Brent, BTC, ETH e moedas, mas NÃO índices (limite da API). Lê conta, posições,
  negócios do dia e os períodos de margem elevada (HMR) em volta de notícias.
- `DemoSource`: dado SINTÉTICO para ver a tela sem corretora. Tudo sai
  marcado `demo=True` e a tela mostra a faixa "DEMO". Nunca usar para operar.

Horário do servidor MT5: o MT5 devolve timestamps no fuso do SERVIDOR escritos
como se fossem UTC (Exness = UTC+0; outras corretoras UTC+2/+3). O
deslocamento é detectado pelo último tick (quando recente) ou fixado por
`MT5_SERVER_UTC_OFFSET`.
"""

from __future__ import annotations

import os
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from src.live_assets import usd_per_quote, PROFILES, resolve_symbol

UTC = timezone.utc
BARS = {"M1": 1600, "M5": 6500, "H1": 3200}  # ~26h, ~4 semanas, ~5 meses de pregão
TICK_LOOKBACK_S = 1800
CANDLE_COLS = ["open", "high", "low", "close", "tick_volume"]


def _empty_candles() -> pd.DataFrame:
    return pd.DataFrame(columns=CANDLE_COLS, index=pd.DatetimeIndex([], tz=UTC), dtype=float)


def _empty_ticks() -> pd.DataFrame:
    return pd.DataFrame(columns=["time_msc", "bid", "ask", "last", "volume_real", "flags"])


# =====================================================================================
# MT5
# =====================================================================================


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
        self.account = {"server": getattr(acc, "server", None), "currency": getattr(acc, "currency", None), "login": None}

    def resolve(self, keys: list[str], suffix: str = "") -> dict[str, str | None]:
        syms = self.mt5.symbols_get() or []
        names = [s.name for s in syms]
        out = {}
        for k in keys:
            hit = resolve_symbol(k, names, suffix)
            if hit:
                info = self.mt5.symbol_info(hit)
                if info is not None and not info.visible:
                    self.mt5.symbol_select(hit, True)
            out[k] = hit
        return out

    def detect_offset(self, symbols: list[str]) -> None:
        if self.offset_source in ("env", "detected"):
            return
        now = time.time()
        for s in symbols:
            t = self.mt5.symbol_info_tick(s)
            if t is None or not t.time:
                continue
            diff = t.time - now
            hours = round(diff / 3600)
            if abs(diff - hours * 3600) < 120:  # tick fresco
                self.offset_s, self.offset_source = int(hours * 3600), "detected"
                return
        if self.offset_s is None:
            self.offset_s, self.offset_source = 0, "assumed_0"

    def now(self) -> datetime:
        return datetime.now(UTC)

    def _utc(self, epoch_s) -> pd.DatetimeIndex:
        return pd.to_datetime(np.asarray(epoch_s, dtype="int64") - (self.offset_s or 0), unit="s", utc=True)

    def symbol_info(self, symbol: str) -> dict | None:
        i = self.mt5.symbol_info(symbol)
        if i is None:
            return None
        return {"digits": i.digits, "point": i.point, "tick_size": i.trade_tick_size, "tick_value": i.trade_tick_value,
                "contract_size": i.trade_contract_size, "volume_min": i.volume_min, "volume_step": i.volume_step,
                "volume_max": i.volume_max, "description": i.description}

    def tick(self, symbol: str) -> dict | None:
        t = self.mt5.symbol_info_tick(symbol)
        if t is None:
            return None
        return {"bid": t.bid, "ask": t.ask, "time_utc": datetime.fromtimestamp(t.time - (self.offset_s or 0), UTC)}

    def rates(self, symbol: str, tf: str) -> pd.DataFrame:
        r = self.mt5.copy_rates_from_pos(symbol, self._tf[tf], 0, BARS[tf])
        if r is None or len(r) == 0:
            return _empty_candles()
        df = pd.DataFrame(r)
        df.index = self._utc(df["time"])
        return df[CANDLE_COLS].astype(float)

    def ticks(self, symbol: str) -> pd.DataFrame:
        # Pede a partir do menor entre "agora UTC" e "agora no servidor" e corta
        # depois, já em UTC: cobre a janela qualquer que seja o fuso do date_from.
        utc_now = int(time.time())
        start = min(utc_now, utc_now + (self.offset_s or 0)) - TICK_LOOKBACK_S
        t = self.mt5.copy_ticks_from(symbol, start, 300_000, self.mt5.COPY_TICKS_ALL)
        if t is None or len(t) == 0:
            return _empty_ticks()
        df = pd.DataFrame(t)
        df["time_msc"] = df["time_msc"].astype("int64") - (self.offset_s or 0) * 1000
        df = df[df["time_msc"] >= (utc_now - TICK_LOOKBACK_S) * 1000]
        return df[["time_msc", "bid", "ask", "last", "volume_real", "flags"]]

    # -- conta ---------------------------------------------------------------------------
    def account_state(self) -> dict | None:
        a = self.mt5.account_info()
        if a is None:
            return None
        return {"balance": a.balance, "equity": a.equity, "margin": a.margin, "floating": a.profit, "currency": a.currency,
                "margin_level": a.margin_level or None}

    def positions(self) -> list[dict]:
        out = []
        for p in self.mt5.positions_get() or []:
            out.append({"symbol": p.symbol, "side": "buy" if p.type == 0 else "sell", "volume": p.volume, "open_price": p.price_open,
                        "sl": p.sl or None, "tp": p.tp or None, "profit": p.profit + p.swap,
                        "open_utc": datetime.fromtimestamp(p.time - (self.offset_s or 0), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")})
        return out

    def closed_trades(self, since: datetime) -> list[dict]:
        """Posições fechadas desde `since`: P&L líquido (lucro + comissão +
        swap + taxa) somando TODOS os negócios da posição, inclusive a
        comissão cobrada na entrada."""
        off = timedelta(seconds=self.offset_s or 0)
        deals = self.mt5.history_deals_get(since - timedelta(days=3) + off, datetime.now(UTC) + off + timedelta(days=1)) or []
        by_pos: dict[int, dict] = {}
        for d in deals:
            if d.type not in (0, 1):  # só compra/venda; ignora depósitos etc.
                continue
            pos = by_pos.setdefault(d.position_id, {"pnl": 0.0, "close_time": None, "symbol": d.symbol})
            pos["pnl"] += d.profit + d.commission + d.swap + getattr(d, "fee", 0.0)
            if d.entry in (1, 3):  # OUT / OUT_BY
                t = datetime.fromtimestamp(d.time - (self.offset_s or 0), UTC)
                pos["close_time"] = max(pos["close_time"], t) if pos["close_time"] else t
        rows = [{"time": v["close_time"], "symbol": v["symbol"], "pnl": v["pnl"]} for v in by_pos.values() if v["close_time"] and v["close_time"] >= since]
        return sorted(rows, key=lambda r: r["time"])

    def hmr(self) -> list[dict]:
        return []

    def status(self) -> dict:
        return {"offset": self.offset_source}


# =====================================================================================
# Exness Trader API
# =====================================================================================


class ExnessSource:
    is_demo = False
    name = "Exness API"
    offset_source = "utc"
    offset_s = 0

    def __init__(self, client, m1_refresh_s: float = 10.0):
        from src.exness_api import ExnessAPIError  # noqa: F401  (só para falhar cedo se faltar dependência)

        self.client = client
        self.m1_refresh_s = m1_refresh_s
        acc = client.account()
        settings = acc.get("settings", {})
        self.account = {"server": "Exness API", "currency": settings.get("currency"), "login": acc.get("account_id"),
                        "leverage": settings.get("leverage")}
        self.max_candles = 1000
        try:
            for m in client.limits().get("limits", {}).get("rest", {}).get("methods", []):
                if m.get("api_operation_id") == "getCandleHistory":
                    self.max_candles = int((m.get("limits") or {}).get("max_candles_per_request") or self.max_candles)
        except Exception:
            pass
        self.cache: dict[tuple[str, str], pd.DataFrame] = {}
        self.fetched_at: dict[tuple[str, str], float] = {}
        self.cond: dict[str, dict] = {}
        self.streams = None
        self._snap: tuple[float, dict] | None = None
        self._deals: tuple[float, datetime, list] | None = None
        self.lock = threading.Lock()

    def resolve(self, keys: list[str], suffix: str = "") -> dict[str, str | None]:
        from src.exness_api import ExnessStreams

        available = self.client.instruments()
        out = {k: resolve_symbol(k, available, suffix) for k in keys}
        found = [v for v in out.values() if v]
        if found:
            self.streams = ExnessStreams(self.client, found)
            self.streams.start()
        return out

    def detect_offset(self, symbols: list[str]) -> None:
        return

    def now(self) -> datetime:
        return datetime.now(UTC)

    def symbol_info(self, symbol: str) -> dict | None:
        if symbol not in self.cond:
            self.cond[symbol] = self.client.conditions(symbol)
        c = self.cond[symbol]
        digits = int(c.get("point_digits") or 2)
        tick_size = 10 ** -digits
        contract = float(c.get("contract_size") or 1)
        return {"digits": digits, "point": tick_size, "tick_size": tick_size,
                # Valor de 1 tick por lote, na moeda da COTAÇÃO (JPY no USDJPY):
                # o engine converte para US$ com o preço atual.
                "tick_value": contract * tick_size, "tick_value_in_quote": True, "contract_size": contract,
                "volume_min": float(c.get("volume_min") or 0.01), "volume_step": float(c.get("volume_step") or 0.01),
                "volume_max": float(c.get("volume_max") or 100), "description": c.get("description")}

    def _to_df(self, candles: list[dict]) -> pd.DataFrame:
        if not candles:
            return _empty_candles()
        df = pd.DataFrame(candles)
        df.index = pd.to_datetime(df["time"], utc=True)
        df = df.rename(columns={"volume": "tick_volume"})
        return df[CANDLE_COLS].astype(float)

    def rates(self, symbol: str, tf: str) -> pd.DataFrame:
        key = (symbol, tf)
        refresh = self.m1_refresh_s if tf == "M1" else 55.0
        now = datetime.now(UTC)
        if key in self.cache and time.monotonic() - self.fetched_at.get(key, 0) < refresh:
            return self.cache[key]
        if key not in self.cache:
            # carga inicial: de trás para frente, em blocos do limite da conta
            parts, frm, need = [], now, BARS[tf]
            while need > 0:
                n = min(need, self.max_candles)
                chunk = self.client.candles(symbol, tf, frm, count=-n)
                if not chunk:
                    break
                parts.insert(0, self._to_df(chunk))
                need -= len(chunk)
                frm = parts[0].index[0].to_pydatetime() - timedelta(seconds=1)
                if len(chunk) < n:
                    break
            df = pd.concat(parts) if parts else _empty_candles()
        else:
            old = self.cache[key]
            frm = old.index[-1].to_pydatetime() if len(old) else now - timedelta(hours=2)
            new = self._to_df(self.client.candles(symbol, tf, frm, count=self.max_candles))
            df = pd.concat([old[old.index < frm], new])
        df = df[~df.index.duplicated(keep="last")].sort_index().iloc[-BARS[tf]:]
        self.cache[key], self.fetched_at[key] = df, time.monotonic()
        return df

    def tick(self, symbol: str) -> dict | None:
        t = self.streams.tick(symbol) if self.streams else None
        if t:
            return t
        # sem stream ainda: último candle de 5 s com bid e ask
        c = self.client.candles(symbol, "S5", datetime.now(UTC), count=-1, price_type="both")
        if not c:
            return None
        last = c[-1]
        bid = (last.get("bid") or {}).get("close", last.get("close"))
        ask = (last.get("ask") or {}).get("close", bid)
        return {"bid": float(bid), "ask": float(ask), "time_utc": datetime.fromisoformat(str(last["time"]).replace("Z", "+00:00"))}

    def ticks(self, symbol: str) -> pd.DataFrame:
        rows = self.streams.ticks(symbol) if self.streams else []
        if not rows:
            return _empty_ticks()
        a = np.asarray(rows, dtype=float)
        return pd.DataFrame({"time_msc": a[:, 0].astype("int64"), "bid": a[:, 1], "ask": a[:, 2], "last": 0.0, "volume_real": 0.0, "flags": 6})

    # -- conta ---------------------------------------------------------------------------
    def _snapshot(self) -> dict:
        if self._snap is None or time.monotonic() - self._snap[0] > 5:
            self._snap = (time.monotonic(), self.client.snapshot())
        return self._snap[1]

    def account_state(self) -> dict | None:
        st = (self.streams.account_state if self.streams and self.streams.account_state else None) or self._snapshot().get("account_state")
        if not st:
            return None
        bal, eq, mg = float(st["balance"]), float(st["equity"]), float(st["used_margin"])
        return {"balance": bal, "equity": eq, "margin": mg, "floating": eq - bal, "currency": self.account.get("currency"),
                "margin_level": (eq / mg * 100) if mg else None}

    def positions(self) -> list[dict]:
        out = []
        for p in self._snapshot().get("positions", []) or []:
            sym, side = p["instrument"], p["direction"]
            vol, op = float(p["volume"]), float(p.get("open_price") or 0)
            t = self.tick(sym)
            profit = None
            if t and op:
                info = self.symbol_info(sym)
                px = t["bid"] if side == "buy" else t["ask"]
                gross = (px - op) * (1 if side == "buy" else -1) * vol * info["contract_size"] * usd_per_quote(sym, px)
                profit = gross + float(p.get("swap") or 0) + float(p.get("commission") or 0)
            out.append({"symbol": sym, "side": side, "volume": vol, "open_price": op, "sl": None, "tp": None, "profit": profit,
                        "open_utc": p.get("create_time")})
        return out

    def closed_trades(self, since: datetime) -> list[dict]:
        if self._deals is None or self._deals[1] != since or time.monotonic() - self._deals[0] > 20:
            items = self.client.deals(since - timedelta(days=1))
            self._deals = (time.monotonic(), since, items)
        by_pos: dict[str, dict] = {}
        for it in self._deals[2]:
            d = it.get("deal", it)
            if d.get("type") not in ("open", "close"):
                continue
            pos = by_pos.setdefault(str(d.get("position_id")), {"pnl": 0.0, "close_time": None, "symbol": d.get("instrument")})
            pos["pnl"] += float((d.get("profit") or {}).get("amount") or 0) + float(d.get("commission") or 0)
            if d["type"] == "close":
                t = datetime.fromisoformat(str(d["create_time"]).replace("Z", "+00:00"))
                pos["close_time"] = max(pos["close_time"], t) if pos["close_time"] else t
        rows = [{"time": v["close_time"], "symbol": v["symbol"], "pnl": v["pnl"]} for v in by_pos.values() if v["close_time"] and v["close_time"] >= since]
        return sorted(rows, key=lambda r: r["time"])

    def hmr(self) -> list[dict]:
        return self.streams.hmr_periods() if self.streams else []

    def status(self) -> dict:
        s = self.streams
        return {"ws": dict(s.status) if s else None, "errors": list(s.errors)[-3:] if s else [],
                "rest_calls_last_min": sum(1 for t in list(self.client.calls) if t > time.time() - 60)}


# =====================================================================================
# Demo (sintético)
# =====================================================================================

DEMO = {  # preço âncora, vol por minuto (log), digits, contrato, passo de lote
    "USTEC": (21500.0, 0.00045, 2, 1.0, 0.01),
    "US500": (6050.0, 0.00035, 2, 1.0, 0.01),
    "US30": (44000.0, 0.0003, 2, 1.0, 0.01),
    "JP225": (39500.0, 0.0004, 2, 1.0, 0.01),
    "XAUUSD": (2650.0, 0.0003, 3, 100.0, 0.01),
    "BTCUSD": (97000.0, 0.0008, 2, 1.0, 0.01),
    "USOIL": (70.0, 0.0005, 3, 1000.0, 0.01),
    "UKOIL": (74.0, 0.00045, 3, 1000.0, 0.01),
    "XAGUSD": (31.0, 0.0007, 3, 5000.0, 0.01),
    "ETHUSD": (3600.0, 0.001, 2, 1.0, 0.1),
    "EURUSD": (1.05, 0.00012, 5, 100000.0, 0.01),
    "GBPUSD": (1.27, 0.00014, 5, 100000.0, 0.01),
    "USDJPY": (152.0, 0.00013, 3, 100000.0, 0.01),
    "AUDUSD": (0.64, 0.00015, 5, 100000.0, 0.01),
    "USDCAD": (1.41, 0.0001, 5, 100000.0, 0.01),
    "USDCHF": (0.89, 0.00012, 5, 100000.0, 0.01),
    "DXY": (106.0, 0.00010, 3, 1000.0, 0.01),
    "HK50": (22000.0, 0.0005, 2, 1.0, 0.01),
    "CHINA50": (12700.0, 0.0005, 2, 1.0, 0.01),
}
DEMO_SPREAD = {"USTEC": 1.2, "US500": 0.4, "US30": 2.0, "JP225": 7.0, "XAUUSD": 0.16, "BTCUSD": 12.0, "USOIL": 0.02, "UKOIL": 0.025,
               "XAGUSD": 0.02, "ETHUSD": 1.2, "EURUSD": 0.00008, "GBPUSD": 0.0001, "USDJPY": 0.011, "AUDUSD": 0.0001,
               "USDCAD": 0.00015, "USDCHF": 0.00013, "DXY": 0.02, "HK50": 6.0, "CHINA50": 6.0}


def _activity(hours: np.ndarray) -> np.ndarray:
    a = 0.35 + 0.25 * ((hours >= 0) & (hours < 7))
    return a + 0.8 * ((hours >= 7) & (hours < 13)) + 1.4 * ((hours >= 13) & (hours < 16)) + 0.6 * ((hours >= 16) & (hours < 20))


class DemoSource:
    is_demo = True
    name = "DEMO"
    offset_source = "demo"
    offset_s = 0
    account = {"server": "demo", "currency": "USD", "login": None}

    def __init__(self, seed: int = 7):
        self.rng = np.random.default_rng(seed)
        self.t0 = datetime.now(UTC).replace(second=0, microsecond=0)
        self.series: dict[str, pd.DataFrame] = {}
        self.ticks_store: dict[str, pd.DataFrame] = {}
        self._trades = None

    def resolve(self, keys: list[str], suffix: str = "") -> dict[str, str | None]:
        return {k: (k if k in DEMO else None) for k in keys}

    def detect_offset(self, symbols):
        return

    def now(self) -> datetime:
        return datetime.now(UTC)

    def symbol_info(self, symbol: str) -> dict | None:
        p, _, digits, contract, step = DEMO[symbol]
        ts = 10 ** -digits
        return {"digits": digits, "point": ts, "tick_size": ts, "tick_value": contract * ts, "tick_value_in_quote": True, "contract_size": contract,
                "volume_min": step, "volume_step": step, "volume_max": 100.0, "description": f"{PROFILES[symbol].label} (sintético)"}

    def _m1(self, symbol: str) -> pd.DataFrame:
        now_min = datetime.now(UTC).replace(second=0, microsecond=0)
        df = self.series.get(symbol)
        p0, vol, digits, *_ = DEMO[symbol]
        if df is None:
            idx = pd.date_range(end=now_min - timedelta(minutes=1), periods=30 * 24 * 60, freq="1min", tz=UTC)
            last_close = None
        else:
            if df.index[-1] >= now_min - timedelta(minutes=1):
                return df
            idx = pd.date_range(start=df.index[-1] + timedelta(minutes=1), end=now_min - timedelta(minutes=1), freq="1min", tz=UTC)
            last_close = float(df["close"].iloc[-1])
        rng = np.random.default_rng(zlib.crc32(symbol.encode()) + len(idx) + int(idx[0].timestamp()) // 60)
        act = _activity(idx.hour.to_numpy())
        if not PROFILES[symbol].trades_weekend:
            act = act * (idx.dayofweek < 5)
        steps = rng.normal(0, vol, len(idx)) * act
        logs = np.cumsum(steps)
        close = (last_close if last_close else p0) * np.exp(logs)
        open_ = np.concatenate([[last_close if last_close else close[0]], close[:-1]])
        wig = np.abs(rng.normal(0, vol * 0.6, len(idx))) * close * act
        new = pd.DataFrame({"open": open_, "high": np.maximum(open_, close) + wig, "low": np.minimum(open_, close) - wig,
                            "close": close, "tick_volume": np.maximum(1, rng.poisson(60 * act + 1))}, index=idx)
        if not PROFILES[symbol].trades_weekend:
            new = new[new.index.dayofweek < 5]
        df = new if df is None else pd.concat([df, new]).iloc[-30 * 24 * 60:]
        self.series[symbol] = df
        return df

    def rates(self, symbol: str, tf: str) -> pd.DataFrame:
        m1 = self._m1(symbol)
        if tf == "M1":
            return m1.iloc[-BARS["M1"]:]
        rule = "5min" if tf == "M5" else "1h"
        agg = m1.resample(rule).agg({"open": "first", "high": "max", "low": "min", "close": "last", "tick_volume": "sum"}).dropna()
        if tf == "H1":  # 30 dias de M1 não bastam para a exaustão: estende com H1 sintético mais antigo
            p0, vol, *_ = DEMO[symbol]
            rng = np.random.default_rng(zlib.crc32(symbol.encode()) + 99)
            old_idx = pd.date_range(end=agg.index[0] - timedelta(hours=1), periods=120 * 24, freq="1h", tz=UTC)
            logs = np.cumsum(rng.normal(0, vol * 9, len(old_idx)))
            c = float(agg["open"].iloc[0]) * np.exp(logs - logs[-1])
            o = np.concatenate([[c[0]], c[:-1]])
            old = pd.DataFrame({"open": o, "high": np.maximum(o, c) * (1 + vol * 4), "low": np.minimum(o, c) * (1 - vol * 4), "close": c, "tick_volume": 3000.0}, index=old_idx)
            agg = pd.concat([old, agg])
        return agg.iloc[-BARS[tf]:]

    def tick(self, symbol: str) -> dict | None:
        m1 = self._m1(symbol)
        mid = float(m1["close"].iloc[-1]) * (1 + self.rng.normal(0, DEMO[symbol][1] * 0.3))
        half = DEMO_SPREAD[symbol] / 2
        return {"bid": mid - half, "ask": mid + half, "time_utc": m1.index[-1].to_pydatetime() + timedelta(minutes=1) if not PROFILES[symbol].trades_weekend and datetime.now(UTC).weekday() >= 5 else datetime.now(UTC)}

    def ticks(self, symbol: str) -> pd.DataFrame:
        now_ms = int(time.time() * 1000)
        store = self.ticks_store.get(symbol)
        start_ms = now_ms - TICK_LOOKBACK_S * 1000 if store is None or store.empty else int(store["time_msc"].iloc[-1]) + 1
        n = max(0, int((now_ms - start_ms) / 1000 * 1.5))
        if n:
            t = np.sort(self.rng.integers(start_ms, now_ms, n))
            mid0 = self.tick(symbol)["bid"]
            steps = self.rng.normal(self.rng.normal(0, 0.15), 1, n)
            mid = mid0 + np.cumsum(steps) * mid0 * DEMO[symbol][1] * 0.05
            half = DEMO_SPREAD[symbol] / 2
            new = pd.DataFrame({"time_msc": t, "bid": mid - half, "ask": mid + half, "last": 0.0, "volume_real": 0.0, "flags": 6})
            store = new if store is None else pd.concat([store, new], ignore_index=True)
            store = store[store["time_msc"] >= now_ms - TICK_LOOKBACK_S * 1000]
            self.ticks_store[symbol] = store
        return self.ticks_store.get(symbol, _empty_ticks())

    def account_state(self) -> dict | None:
        fl = sum(p["profit"] for p in self.positions())
        return {"balance": 5000.0, "equity": 5000.0 + fl, "margin": 210.0, "floating": fl, "currency": "USD", "margin_level": (5000 + fl) / 210 * 100}

    def positions(self) -> list[dict]:
        t = self.tick("XAUUSD")
        op = float(self._m1("XAUUSD")["close"].iloc[-30])
        return [{"symbol": "XAUUSD", "side": "buy", "volume": 0.1, "open_price": op, "sl": None, "tp": None,
                 "profit": (t["bid"] - op) * 0.1 * 100, "open_utc": (datetime.now(UTC) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")}]

    def closed_trades(self, since: datetime) -> list[dict]:
        if self._trades is None:
            pnl = [18.0, -15.0, 22.5, -14.0, -16.0, 30.0, -15.5]
            self._trades = [{"time": datetime.now(UTC) - timedelta(minutes=20 * (len(pnl) - i)), "symbol": s, "pnl": p}
                            for i, (p, s) in enumerate(zip(pnl, ["EURUSD", "XAUUSD", "GBPUSD", "BTCUSD", "XAGUSD", "XAUUSD", "USDJPY"]))]
        return [t for t in self._trades if t["time"] >= since]

    def hmr(self) -> list[dict]:
        start = datetime.now(UTC) + timedelta(minutes=40)
        return [{"period_id": "1", "event_type": "regular", "instruments": ["XAUUSD", "XAGUSD", "EURUSD", "USDJPY"], "leverage": "1:200",
                 "start_time": start.strftime("%Y-%m-%d %H:%M:00"), "end_time": (start + timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:00")}]

    def status(self) -> dict:
        return {}
