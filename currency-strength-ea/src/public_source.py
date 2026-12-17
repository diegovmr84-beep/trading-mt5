"""Fonte PÚBLICA de dados para o painel: funciona sem conta e sem chave.

Para quem não tem o MT5 aberto num Windows nem o escopo Trading na API da
Exness. Junta duas fontes gratuitas:

- OKX (perpétuos USDT, negócios reais, 24/7): ouro (XAU-USDT-SWAP), prata
  (XAG-USDT-SWAP), BTC, ETH e WTI (CL-USDT-SWAP, para USOIL). Preço, candles
  com volume financeiro em US$ e, no engine, fluxo de agressão real.
- Yahoo Finance (gráfico público): os 6 pares de moedas (cotação à vista,
  atualizada a cada poucos segundos, sem volume) e o Brent (futuro BZ=F, com
  volume da bolsa e, em geral, alguns minutos de atraso).

O que esta fonte NÃO tem e a tela deixa claro:
- spread da sua conta: usa um spread típico da Exness (conta Standard), que
  você pode corrigir com `--spreads`;
- preço idêntico ao da Exness: é o preço do mercado, próximo mas não igual
  (o ouro e a prata da OKX podem ter um pequeno ágio sobre o spot);
- dados da sua conta (saldo, posições, trades do dia).
"""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

from src.live_assets import PROFILES, profile_for

UTC = timezone.utc
OKX = "https://www.okx.com"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
BARS = {"M1": 1600, "M5": 8640, "H1": 2000}  # ~26h, ~30 dias (base dos estudos), ~3 meses (volume relativo do BTC/ouro vem do coletor OKX)
CANDLE_COLS = ["open", "high", "low", "close", "tick_volume"]
TICK_LOOKBACK_S = 1800

# ativo do painel -> (provedor, símbolo no provedor)
FEEDS: dict[str, tuple[str, str]] = {
    "XAUUSD": ("okx", "XAU-USDT-SWAP"),
    "XAGUSD": ("okx", "XAG-USDT-SWAP"),
    "BTCUSD": ("okx", "BTC-USDT-SWAP"),
    "ETHUSD": ("okx", "ETH-USDT-SWAP"),
    "USOIL": ("okx", "CL-USDT-SWAP"),
    "EURUSD": ("yahoo", "EURUSD=X"),
    "GBPUSD": ("yahoo", "GBPUSD=X"),
    "USDJPY": ("yahoo", "JPY=X"),
    "AUDUSD": ("yahoo", "AUDUSD=X"),
    "USDCAD": ("yahoo", "CAD=X"),
    "USDCHF": ("yahoo", "CHF=X"),
    "UKOIL": ("yahoo", "BZ=F"),
}

# casas decimais, tamanho do contrato (1 lote) na Exness e spread TÍPICO da conta
# Standard da Exness, em preço. Estimativas: corrija com --spreads se a sua conta
# mostrar outro valor.
SPEC: dict[str, tuple[int, float, float]] = {
    "EURUSD": (5, 100000.0, 0.00010),
    "GBPUSD": (5, 100000.0, 0.00012),
    "AUDUSD": (5, 100000.0, 0.00011),
    "USDCAD": (5, 100000.0, 0.00017),
    "USDCHF": (5, 100000.0, 0.00014),
    "USDJPY": (3, 100000.0, 0.011),
    "XAUUSD": (2, 100.0, 0.20),
    "XAGUSD": (3, 5000.0, 0.025),
    "UKOIL": (2, 1000.0, 0.03),
    "USOIL": (2, 1000.0, 0.03),
    "BTCUSD": (2, 1.0, 15.0),
    "ETHUSD": (2, 1.0, 1.5),
}

SOURCE_NOTE = {
    "okx": "OKX perpétuo (negócios reais, 24/7)",
    "yahoo": "Yahoo Finance",
}


def parse_spreads(text: str | None) -> dict[str, float]:
    """'EURUSD=0.9,XAUUSD=0.25' -> spread em PREÇO. Moedas em pips, o resto em
    unidades de preço (como a tela mostra)."""
    out: dict[str, float] = {}
    for part in (text or "").split(","):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip().upper()
        try:
            val = float(v.strip().replace(",", "."))
        except ValueError:
            continue
        digits = SPEC.get(k, (2,))[0]
        is_fx = profile_for(k).asset_class == "moeda"
        out[k] = val * (10 ** -(digits - 1)) if is_fx and digits in (3, 5) else val
    return out


def _empty_candles() -> pd.DataFrame:
    return pd.DataFrame(columns=CANDLE_COLS, index=pd.DatetimeIndex([], tz=UTC), dtype=float)


def _empty_ticks() -> pd.DataFrame:
    return pd.DataFrame(columns=["time_msc", "bid", "ask", "last", "volume_real", "flags"])


# --- provedores -----------------------------------------------------------------------


def _okx_rows_to_df(rows: list) -> pd.DataFrame:
    """[ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm] -> candles com volume em US$."""
    if not rows:
        return _empty_candles()
    a = np.asarray([[float(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[7] or 0)] for r in rows])
    df = pd.DataFrame(a[:, 1:], columns=CANDLE_COLS, index=pd.to_datetime(a[:, 0].astype("int64"), unit="ms", utc=True))
    return df.sort_index()


def _yahoo_to_df(result: dict, freq: str | None = None) -> pd.DataFrame:
    """O Yahoo devolve o candle em andamento com o horário do último negócio
    (ex. 23:12:21 num gráfico de 5 min): alinha ao início do período e junta."""
    ts = result.get("timestamp") or []
    if not ts:
        return _empty_candles()
    q = (result.get("indicators", {}).get("quote") or [{}])[0]
    df = pd.DataFrame({"open": q.get("open"), "high": q.get("high"), "low": q.get("low"), "close": q.get("close"),
                       "tick_volume": q.get("volume")}, index=pd.to_datetime(np.asarray(ts, dtype="int64"), unit="s", utc=True))
    df = df.dropna(subset=["open", "high", "low", "close"])
    df["tick_volume"] = df["tick_volume"].fillna(0.0)
    df = df.astype(float).sort_index()
    if freq and len(df):
        df.index = df.index.floor(freq)
        df = df.groupby(level=0).agg({"open": "first", "high": "max", "low": "min", "close": "last", "tick_volume": "sum"})
    return df


OKX_BAR = {"M1": "1m", "M5": "5m", "H1": "1H"}
YAHOO_INTERVAL = {"M1": ("1m", "5d"), "M5": ("5m", "60d"), "H1": ("60m", "1y")}
PANDAS_FREQ = {"M1": "1min", "M5": "5min", "H1": "1h"}
YAHOO_RECENT_S = {"M1": 3 * 3600, "M5": 12 * 3600, "H1": 5 * 86400}
REFRESH_S = {"M1": 20.0, "M5": 120.0, "H1": 1800.0}
YAHOO_REFRESH_S = {"M1": 60.0, "M5": 300.0, "H1": 1800.0}  # o Yahoo bloqueia (429) quem pede demais
YAHOO_GAP_S = 3.0  # intervalo mínimo entre duas chamadas ao Yahoo


class PublicSource:
    is_demo = False
    name = "Pública (OKX + Yahoo)"
    offset_source = "utc"
    offset_s = 0
    account = {"server": "fonte pública", "currency": None, "login": None}

    def __init__(self, spreads: dict[str, float] | None = None, tick_every_s: float = 2.0, session: requests.Session | None = None,
                 log=print):
        self.spread = {k: v[2] for k, v in SPEC.items()}
        self.spread.update(spreads or {})
        self.tick_every_s = tick_every_s
        self.http = session or requests.Session()
        self.http.headers.update({"User-Agent": UA})
        # Yahoo responde 429 a um User-Agent de Chrome que não é navegador; com "Mozilla/5.0" simples responde 200
        self.yhttp = requests.Session()
        self.yhttp.headers.update({"User-Agent": "Mozilla/5.0"})
        self.log = log
        self.lock = threading.Lock()
        self.cache: dict[tuple[str, str], pd.DataFrame] = {}
        self.fetched_at: dict[tuple[str, str], float] = {}
        self.last: dict[str, dict] = {}                 # ativo -> último tick
        self.tick_buf: dict[str, deque] = {}
        self.keys: list[str] = []
        self.errors: deque = deque(maxlen=20)
        self.calls: deque = deque(maxlen=2000)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loader: threading.Thread | None = None
        self._yahoo_lock = threading.Lock()
        self._yahoo_next = 0.0        # monotonic: próxima chamada permitida
        self._yahoo_cool = 0.0        # pausa crescente depois de 429

    # -- HTTP ------------------------------------------------------------------------
    def _get_json(self, url: str, params: dict | None = None, timeout: float = 10.0) -> dict:
        for attempt in range(3):
            self.calls.append(time.time())
            r = self.http.get(url, params=params, timeout=timeout)
            if r.status_code in (429, 502, 503) and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()
        return {}

    def _okx(self, path: str, params: dict) -> list:
        j = self._get_json(OKX + path, params)
        if str(j.get("code")) != "0":
            raise RuntimeError(f"OKX {path}: {j.get('code')} {j.get('msg')}")
        return j.get("data", [])

    def _yahoo(self, symbol: str, params: dict) -> dict:
        with self._yahoo_lock:  # uma chamada por vez, espaçadas
            wait = self._yahoo_next - time.monotonic()
            if wait > YAHOO_GAP_S + 1:
                raise RuntimeError(f"Yahoo em pausa por limite de consultas ({wait:.0f} s)")
            if wait > 0:
                time.sleep(wait)
            try:
                self.calls.append(time.time())
                r = self.yhttp.get(YAHOO + symbol, params=params, timeout=15)
                if r.status_code == 429:
                    self._yahoo_cool = min(300.0, max(30.0, self._yahoo_cool * 2))
                    self._yahoo_next = time.monotonic() + self._yahoo_cool
                    raise RuntimeError(f"Yahoo limitou as consultas (429); pausa de {self._yahoo_cool:.0f} s")
                r.raise_for_status()
                self._yahoo_cool = 0.0
                j = r.json()
            finally:
                self._yahoo_next = max(self._yahoo_next, time.monotonic() + YAHOO_GAP_S)
        res = (j.get("chart") or {}).get("result") or []
        if not res:
            err = (j.get("chart") or {}).get("error")
            raise RuntimeError(f"Yahoo {symbol}: {err}")
        return res[0]

    # -- interface comum ------------------------------------------------------------------
    def resolve(self, keys: list[str], suffix: str = "") -> dict[str, str | None]:
        out = {k: (k if k in FEEDS else None) for k in keys}
        self.keys = [k for k, v in out.items() if v]
        if self._thread is None and self.keys:
            self._thread = threading.Thread(target=self._run, daemon=True, name="public-ticks")
            self._thread.start()
            self._loader = threading.Thread(target=self._preload, daemon=True, name="public-history")
            self._loader.start()
        return out

    def _preload(self) -> None:
        """Carrega o histórico em segundo plano: a tela abre na hora e cada ativo
        aparece quando o seu histórico chega (OKX primeiro, é mais rápida)."""
        order = sorted(self.keys, key=lambda k: FEEDS[k][0] != "okx")
        for tf in ("M1", "M5", "H1"):
            for k in order:
                if self._stop.is_set():
                    return
                self._load(k, tf)
        self.log("Histórico carregado.")
        # depois da carga: mantém os candles atualizados, sem travar a tela
        while not self._stop.is_set():
            for k in order:
                for tf in ("M1", "M5", "H1"):
                    with self.lock:
                        age = time.monotonic() - self.fetched_at.get((k, tf), 0)
                    if age >= self._refresh(k, tf):
                        self._load(k, tf)
            time.sleep(1.0)

    def loading(self, symbol: str) -> bool:
        return (symbol, "M1") not in self.cache

    def detect_offset(self, symbols) -> None:
        return

    def now(self) -> datetime:
        return datetime.now(UTC)

    def symbol_info(self, symbol: str) -> dict | None:
        digits, contract, _ = SPEC.get(symbol, (2, 1.0, 0.0))
        ts = 10 ** -digits
        prov = FEEDS[symbol][0]
        label = PROFILES[symbol].label if symbol in PROFILES else symbol
        return {"digits": digits, "point": ts, "tick_size": ts, "tick_value": contract * ts, "tick_value_in_quote": True,
                "contract_size": contract, "volume_min": 0.01, "volume_step": 0.01, "volume_max": 200.0,
                "description": f"{label} · {SOURCE_NOTE[prov]} · spread estimado"}

    # -- candles -----------------------------------------------------------------------
    def _okx_history(self, inst: str, tf: str, n: int) -> pd.DataFrame:
        bar = OKX_BAR[tf]
        rows = self._okx("/api/v5/market/candles", {"instId": inst, "bar": bar, "limit": 300})
        parts = [_okx_rows_to_df(rows)]
        got = len(rows)
        after = rows[-1][0] if rows else None
        while after and got < n:
            more = self._okx("/api/v5/market/history-candles", {"instId": inst, "bar": bar, "limit": 100, "after": after})
            if not more:
                break
            parts.append(_okx_rows_to_df(more))
            got += len(more)
            after = more[-1][0]
            time.sleep(0.11)  # limite público: 20 consultas / 2 s
        df = pd.concat(parts)
        return df[~df.index.duplicated(keep="first")].sort_index()

    def _okx_recent(self, inst: str, tf: str) -> pd.DataFrame:
        return _okx_rows_to_df(self._okx("/api/v5/market/candles", {"instId": inst, "bar": OKX_BAR[tf], "limit": 20}))

    def _yahoo_history(self, sym: str, tf: str) -> pd.DataFrame:
        interval, rng = YAHOO_INTERVAL[tf]
        res = self._yahoo(sym, {"interval": interval, "range": rng})
        self._yahoo_tick(sym, res)
        return _yahoo_to_df(res, PANDAS_FREQ[tf])

    def _yahoo_recent(self, sym: str, tf: str) -> pd.DataFrame:
        now = int(time.time())
        res = self._yahoo(sym, {"interval": YAHOO_INTERVAL[tf][0], "period1": now - YAHOO_RECENT_S[tf], "period2": now + 60})
        self._yahoo_tick(sym, res)
        return _yahoo_to_df(res, PANDAS_FREQ[tf])

    def _load(self, symbol: str, tf: str) -> pd.DataFrame:
        """Busca (carga inicial ou atualização) e guarda no cache. Bloqueante."""
        key = (symbol, tf)
        with self.lock:
            cached = self.cache.get(key)
        prov, sym = FEEDS[symbol]
        try:
            if cached is None:
                self.log(f"  histórico {symbol} {tf}...")
                df = self._okx_history(sym, tf, BARS[tf]) if prov == "okx" else self._yahoo_history(sym, tf)
            else:
                new = self._okx_recent(sym, tf) if prov == "okx" else self._yahoo_recent(sym, tf)
                df = pd.concat([cached[cached.index < new.index[0]], new]) if len(new) else cached
        except Exception as exc:
            self.errors.append(f"{datetime.now(UTC):%H:%M:%S} {symbol} {tf}: {exc}")
            if cached is not None:
                with self.lock:
                    self.fetched_at[key] = time.monotonic() - self._refresh(symbol, tf) + 20  # tenta de novo em 20 s
            return cached if cached is not None else _empty_candles()
        df = df[~df.index.duplicated(keep="last")].sort_index().iloc[-BARS[tf]:]
        with self.lock:
            self.cache[key], self.fetched_at[key] = df, time.monotonic()
        return df

    def long_history(self, symbol: str, days: int = 730) -> pd.DataFrame:
        """H1 longo (até ~2 anos) para o estudo retroativo de notícias. Não entra no cache
        da tela; chamada uma vez, em segundo plano."""
        prov, sym = FEEDS[symbol]
        if prov == "okx":
            return self._okx_history(sym, "H1", days * 24)
        res = self._yahoo(sym, {"interval": "60m", "range": "2y" if days > 365 else "1y"})
        return _yahoo_to_df(res, "1h")

    def event_window(self, symbol: str, t: datetime) -> pd.DataFrame | None:
        """~8 h de M5 até 1 h depois de `t` (só OKX: a Yahoo não guarda M5 antigo). Usado para
        medir em M5 notícias antigas no estudo retroativo. None = este ativo não tem."""
        prov, sym = FEEDS[symbol]
        if prov != "okx":
            return None
        after = int((t + timedelta(minutes=65)).timestamp() * 1000)
        rows = self._okx("/api/v5/market/history-candles", {"instId": sym, "bar": "5m", "limit": 100, "after": after})
        time.sleep(0.11)  # limite público: 20 consultas / 2 s
        return _okx_rows_to_df(rows)

    @staticmethod
    def _refresh(symbol: str, tf: str) -> float:
        return (YAHOO_REFRESH_S if FEEDS[symbol][0] == "yahoo" else REFRESH_S)[tf]

    def rates(self, symbol: str, tf: str) -> pd.DataFrame:
        key = (symbol, tf)
        with self.lock:
            cached = self.cache.get(key)
        if cached is None:
            return _empty_candles()  # carga e atualização rodam em segundo plano (_preload)
        return self._with_live_bar(symbol, tf, cached)

    def _with_live_bar(self, symbol: str, tf: str, df: pd.DataFrame) -> pd.DataFrame:
        """Completa o M1 com os ticks recebidos depois do último candle baixado:
        atualiza o candle corrente e cria os minutos que ainda não vieram."""
        if tf != "M1" or df.empty:
            return df
        with self.lock:
            rows = list(self.tick_buf.get(symbol, ()))
        last_ts = df.index[-1]
        newer = [(pd.Timestamp(ms, unit="ms", tz=UTC), (b + a) / 2) for ms, b, a in rows if ms >= int(last_ts.timestamp() * 1000)]
        if not newer:
            return df
        ticks = pd.Series([p for _, p in newer], index=pd.DatetimeIndex([t for t, _ in newer]))
        bars = ticks.resample("1min").ohlc().dropna()
        if bars.empty:
            return df
        df = df.copy()
        for ts, b in bars.iterrows():
            if ts in df.index:
                df.loc[ts, "high"] = max(df.at[ts, "high"], b["high"])
                df.loc[ts, "low"] = min(df.at[ts, "low"], b["low"])
                df.loc[ts, "close"] = b["close"]
            elif ts > last_ts:
                df.loc[ts] = [b["open"], b["high"], b["low"], b["close"], 0.0]
        return df.sort_index()

    # -- cotação -------------------------------------------------------------------------
    def _set_tick(self, key: str, price: float, ts: datetime) -> None:
        half = self.spread.get(key, 0.0) / 2
        tick = {"bid": price - half, "ask": price + half, "time_utc": ts, "spread_estimated": True}
        with self.lock:
            prev = self.last.get(key)
            self.last[key] = tick
            buf = self.tick_buf.setdefault(key, deque())
            if prev is None or prev["bid"] != tick["bid"]:
                buf.append((int(ts.timestamp() * 1000), tick["bid"], tick["ask"]))
            cutoff = int(time.time() * 1000) - TICK_LOOKBACK_S * 1000
            while buf and buf[0][0] < cutoff:
                buf.popleft()

    def _yahoo_tick(self, sym: str, res: dict) -> None:
        meta = res.get("meta") or {}
        price, t = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
        key = next((k for k, (p, s) in FEEDS.items() if p == "yahoo" and s == sym), None)
        if key and price and t:
            self._set_tick(key, float(price), datetime.fromtimestamp(int(t), UTC))

    def _poll_okx(self) -> None:
        insts = {FEEDS[k][1]: k for k in self.keys if FEEDS[k][0] == "okx"}
        if not insts:
            return
        rows = self._okx("/api/v5/market/tickers", {"instType": "SWAP"})
        for r in rows:
            k = insts.get(r.get("instId"))
            if k and r.get("bidPx") and r.get("askPx"):
                mid = (float(r["bidPx"]) + float(r["askPx"])) / 2
                self._set_tick(k, mid, datetime.fromtimestamp(int(r["ts"]) / 1000, UTC))

    def _poll_yahoo(self, sym: str) -> None:
        now = int(time.time())
        res = self._yahoo(sym, {"interval": "1m", "period1": now - 600, "period2": now + 60})
        self._yahoo_tick(sym, res)

    def _run(self) -> None:
        ysyms = [FEEDS[k][1] for k in self.keys if FEEDS[k][0] == "yahoo"]
        i, next_okx = 0, 0.0
        while not self._stop.is_set():
            t0 = time.monotonic()
            if t0 >= next_okx:
                try:
                    self._poll_okx()
                except Exception as exc:
                    self.errors.append(f"{datetime.now(UTC):%H:%M:%S} OKX: {exc}")
                next_okx = t0 + self.tick_every_s
            if ysyms and time.monotonic() >= self._yahoo_next and not (self._loader and self._loader.is_alive()):
                sym = ysyms[i % len(ysyms)]  # um par por vez: cada um atualiza a cada ~3 s × nº de pares
                i += 1
                try:
                    self._poll_yahoo(sym)
                except Exception as exc:
                    self.errors.append(f"{datetime.now(UTC):%H:%M:%S} Yahoo {sym}: {exc}")
            time.sleep(max(0.2, 1.0 - (time.monotonic() - t0)))

    def stop(self) -> None:
        self._stop.set()

    def tick(self, symbol: str) -> dict | None:
        t = self.last.get(symbol)
        return dict(t) if t else None

    def ticks(self, symbol: str) -> pd.DataFrame:
        # Yahoo não tem tick a tick (uma cotação a cada ~20 s): fluxo "proxy" seria ruído.
        if FEEDS.get(symbol, ("",))[0] == "yahoo":
            return _empty_ticks()
        with self.lock:
            rows = list(self.tick_buf.get(symbol, ()))
        if not rows:
            return _empty_ticks()
        a = np.asarray(rows, dtype=float)
        return pd.DataFrame({"time_msc": a[:, 0].astype("int64"), "bid": a[:, 1], "ask": a[:, 2], "last": 0.0, "volume_real": 0.0, "flags": 6})

    # -- conta: esta fonte não lê conta ----------------------------------------------------
    def account_state(self) -> dict | None:
        return None

    def positions(self) -> list[dict]:
        return []

    def closed_trades(self, since: datetime) -> list[dict]:
        return []

    def hmr(self) -> list[dict]:
        return []

    def status(self) -> dict:
        return {"errors": list(self.errors)[-3:], "loading": [k for k in self.keys if self.loading(k)], "rest_calls_last_min": sum(1 for t in list(self.calls) if t > time.time() - 60),
                "feeds": {k: FEEDS[k][0] for k in self.keys}}
