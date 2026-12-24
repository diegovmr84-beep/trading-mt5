"""Fluxo real de BTC, ETH, ouro, prata e WTI a partir de dado PÚBLICO da OKX (perpétuos USDT).

O BTCUSD da Exness é um CFD: o feed só tem bid/ask, sem negócios. Mas o preço
do BTC é global, e o mercado de perpétuos é onde está o grosso do volume. A
OKX publica sem chave:

- negócios com o lado agressor (`side`): saldo comprador−vendedor (CVD) em
  dólares e negócios grandes ("baleias");
- funding rate: quem está pagando para manter a posição (excesso de compra ou
  venda alavancada);
- open interest: posições abrindo (OI sobe) ou fechando/liquidando (OI cai);
- livro de ofertas: desequilíbrio de liquidez perto do preço;
- razão de contas compradas/vendidas;
- candles com volume financeiro: volume relativo em dólares (não tick volume).

Binance e Bybit bloqueiam alguns países; a OKX respondeu nos testes. Tudo
aqui é rotulado na tela como "OKX perp", porque é o fluxo de outra praça e
não da Exness.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone

import numpy as np
import requests

UTC = timezone.utc
BASE = "https://www.okx.com"
INST = "BTC-USDT-SWAP"
# ativo do painel -> (perpétuo na OKX, moeda por contrato = ctVal, "lote grande" mínimo em US$)
OKX_MARKETS = {
    "BTCUSD": ("BTC-USDT-SWAP", 0.01, 100_000.0),
    "ETHUSD": ("ETH-USDT-SWAP", 0.1, 50_000.0),
    # metais e WTI: perpétuos da OKX com negócios reais (sem estatística de OI/long-short por moeda)
    "XAUUSD": ("XAU-USDT-SWAP", 0.001, 50_000.0),
    "XAGUSD": ("XAG-USDT-SWAP", 0.01, 25_000.0),
    "USOIL": ("CL-USDT-SWAP", 0.1, 25_000.0),
    "UKOIL": ("BZ-USDT-SWAP", 0.01, 25_000.0),
    # índices pelos perpétuos dos ETFs (1 ação por contrato): agressão real na OKX
    "USTEC": ("QQQ-USDT-SWAP", 1.0, 25_000.0),
    "US500": ("SPY-USDT-SWAP", 1.0, 25_000.0),
}
CRYPTO_ONLY_STATS = {"BTCUSD", "ETHUSD"}  # rubik (OI por moeda, long/short) só existe para cripto
CT_VAL = OKX_MARKETS["BTCUSD"][1]


def _num(x, default=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def flow_from_trades(trades: list[tuple], now_ms: int, window_s: int, big_threshold: float | None) -> dict:
    """`trades` = [(ts_ms, side, notional_usd)], side 'buy'/'sell' = agressor."""
    w = [t for t in trades if t[0] >= now_ms - window_s * 1000]
    buy = sum(t[2] for t in w if t[1] == "buy")
    sell = sum(t[2] for t in w if t[1] == "sell")
    tot = buy + sell
    out = {"buy_usd": buy, "sell_usd": sell, "delta_usd": buy - sell, "n": len(w), "imbalance": None if tot == 0 else (buy - sell) / tot}
    if big_threshold:
        bb = [t for t in w if t[2] >= big_threshold]
        out["big_buy"] = sum(1 for t in bb if t[1] == "buy")
        out["big_sell"] = sum(1 for t in bb if t[1] == "sell")
        out["big_buy_usd"] = sum(t[2] for t in bb if t[1] == "buy")
        out["big_sell_usd"] = sum(t[2] for t in bb if t[1] == "sell")
    return out


def book_imbalance(bids: list, asks: list, mid: float, band: float = 0.0025) -> float | None:
    """(liquidez de compra − venda) / total, só dentro de ±`band` do preço."""
    lo, hi = mid * (1 - band), mid * (1 + band)
    b = sum(_num(p[1], 0) for p in bids if _num(p[0], 0) >= lo)
    a = sum(_num(p[1], 0) for p in asks if _num(p[0], 0) <= hi)
    return None if a + b == 0 else (b - a) / (a + b)


def rvol_by_slot(candles: list[tuple], min_days: int = 5) -> dict:
    """`candles` = [(ts_ms, usd_volume)] de 15 min FECHADOS, ordenados. Compara o
    último com a mediana do mesmo horário nos dias anteriores."""
    if not candles:
        return {"rvol": None, "vol_usd": None, "days": 0}
    last_ts, last_vol = candles[-1]
    by_ts = dict(candles)
    hist = [by_ts[last_ts - d * 86_400_000] for d in range(1, 21) if (last_ts - d * 86_400_000) in by_ts]
    if len(hist) < min_days:
        return {"rvol": None, "vol_usd": last_vol, "days": len(hist)}
    med = float(np.median(hist))
    return {"rvol": None if med <= 0 else last_vol / med, "vol_usd": last_vol, "days": len(hist)}


class OKXFlow:
    def __init__(self, inst: str = INST, min_big_usd: float = 100_000.0, session: requests.Session | None = None,
                 ct_val: float | None = None, stats: bool = True):
        self.inst = inst
        self.stats = stats
        self.ct_val = ct_val if ct_val is not None else next((c for i, c, _ in OKX_MARKETS.values() if i == inst), CT_VAL)
        self.ccy = inst.split("-")[0]
        self.min_big_usd = min_big_usd
        self.http = session or requests.Session()
        self.lock = threading.Lock()
        self.trades: deque = deque()
        self.last_trade_id = 0
        self.missed = 0
        self.funding: dict = {}
        self.oi_hist: list = []
        self.book: float | None = None
        self.ls_ratio: float | None = None
        self.c15: dict[int, float] = {}
        self.status = "iniciando"
        self.errors = deque(maxlen=20)
        self._stop = threading.Event()

    def _get(self, path: str, params: dict) -> list:
        for attempt in range(3):
            r = self.http.get(BASE + path, params=params, timeout=8)
            if r.status_code == 429 and attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            break
        r.raise_for_status()
        j = r.json()
        if str(j.get("code")) != "0":
            raise RuntimeError(f"OKX {path}: {j.get('code')} {j.get('msg')}")
        return j.get("data", [])

    # -- coletas -----------------------------------------------------------------------
    def poll_trades(self) -> None:
        data = self._get("/api/v5/market/trades", {"instId": self.inst, "limit": 500})
        new = []
        for t in data:
            tid = int(t["tradeId"])
            if tid <= self.last_trade_id:
                continue
            new.append((int(t["ts"]), t["side"], float(t["sz"]) * self.ct_val * float(t["px"]), tid))
        if not new:
            return
        new.sort(key=lambda x: x[3])
        if self.last_trade_id and new[0][3] > self.last_trade_id + 1:
            self.missed += new[0][3] - self.last_trade_id - 1  # pico de negócios além do que 500 por consulta cobre
        with self.lock:
            self.last_trade_id = new[-1][3]
            self.trades.extend((ts, side, usd) for ts, side, usd, _ in new)
            cutoff = int(time.time() * 1000) - 1800 * 1000
            while self.trades and self.trades[0][0] < cutoff:
                self.trades.popleft()

    def poll_funding(self) -> None:
        d = self._get("/api/v5/public/funding-rate", {"instId": self.inst})[0]
        with self.lock:
            self.funding = {"rate": _num(d.get("fundingRate")), "next_ms": int(_num(d.get("fundingTime"), 0) or 0)}

    def poll_oi(self) -> None:
        # [ts, oi (USD), volume (USD)] a cada 5 min, mais novo primeiro
        rows = self._get("/api/v5/rubik/stat/contracts/open-interest-volume", {"ccy": self.ccy, "period": "5m"})
        hist = sorted((int(r[0]), float(r[1])) for r in rows)
        with self.lock:
            self.oi_hist = hist[-48:]

    def poll_book(self) -> None:
        d = self._get("/api/v5/market/books", {"instId": self.inst, "sz": 400})[0]
        bids, asks = d.get("bids", []), d.get("asks", [])
        if bids and asks:
            mid = (float(bids[0][0]) + float(asks[0][0])) / 2
            with self.lock:
                self.book = book_imbalance(bids, asks, mid)

    def poll_ls(self) -> None:
        rows = self._get("/api/v5/rubik/stat/contracts/long-short-account-ratio", {"ccy": self.ccy, "period": "5m"})
        if rows:
            with self.lock:
                self.ls_ratio = _num(sorted(rows)[-1][1])

    def poll_candles(self, backfill: bool = False) -> None:
        """Candles de 15 min com volume em USDT (`volCcyQuote`). No início
        busca ~20 dias para o volume relativo; depois só os mais recentes."""
        got = {}
        if backfill:
            after = None
            for _ in range(22):
                params = {"instId": self.inst, "bar": "15m", "limit": 100}
                if after:
                    params["after"] = after
                rows = self._get("/api/v5/market/history-candles", params)
                if not rows:
                    break
                for r in rows:
                    if r[8] == "1":
                        got[int(r[0])] = float(r[7])
                after = rows[-1][0]
                time.sleep(0.3)  # limite público: 10 consultas / 2 s
        rows = self._get("/api/v5/market/candles", {"instId": self.inst, "bar": "15m", "limit": 12})
        for r in rows:
            if r[8] == "1":
                got[int(r[0])] = float(r[7])
        with self.lock:
            self.c15.update(got)
            if len(self.c15) > 3000:
                for k in sorted(self.c15)[:-3000]:
                    del self.c15[k]

    # -- laço --------------------------------------------------------------------------
    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name=f"okx-{self.ccy}").start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        jobs = [(self.poll_trades, 2), (self.poll_book, 5), (self.poll_funding, 60), (self.poll_candles, 60)]
        if self.stats:
            jobs += [(self.poll_oi, 60), (self.poll_ls, 300)]
        due = {f: 0.0 for f, _ in jobs}
        try:
            self.poll_candles(backfill=True)
        except Exception as exc:
            self.errors.append(f"backfill: {exc}")
        while not self._stop.is_set():
            ok = True
            for f, every in jobs:
                if time.monotonic() >= due[f]:
                    try:
                        f()
                        due[f] = time.monotonic() + every
                    except Exception as exc:
                        ok = False
                        self.errors.append(f"{datetime.now(UTC):%H:%M:%S} {f.__name__}: {exc}")
                        due[f] = time.monotonic() + max(every, 10)
            self.status = "ok" if ok else "com falhas (ver erros)"
            time.sleep(0.5)

    # -- leitura -----------------------------------------------------------------------
    def snapshot(self) -> dict:
        now_ms = int(time.time() * 1000)
        with self.lock:
            trades = list(self.trades)
            funding, oi, book, ls = dict(self.funding), list(self.oi_hist), self.book, self.ls_ratio
            c15 = sorted(self.c15.items())
        sizes = [t[2] for t in trades]
        thr = max(self.min_big_usd, float(np.quantile(sizes, 0.995))) if len(sizes) >= 200 else self.min_big_usd
        f5 = flow_from_trades(trades, now_ms, 300, thr)
        f1 = flow_from_trades(trades, now_ms, 60, None)
        # CVD por minuto nos últimos 30 min (para o gráfico do detalhe)
        cvd, acc = [], 0.0
        start = now_ms - 30 * 60_000
        for m in range(30):
            a, b = start + m * 60_000, start + (m + 1) * 60_000
            acc += sum(t[2] if t[1] == "buy" else -t[2] for t in trades if a <= t[0] < b)
            cvd.append(acc)

        def oi_change(minutes):
            if len(oi) < 2:
                return None
            last_ts, last = oi[-1]
            ref = [v for ts, v in oi if ts <= last_ts - minutes * 60_000]
            return None if not ref or ref[-1] == 0 else (last / ref[-1] - 1) * 100

        rv = rvol_by_slot(c15)
        return {
            "status": self.status,
            "source": f"OKX perp {self.ccy}",
            "flow_mode": "real",
            "flow_imbalance": f5["imbalance"],
            "flow_imbalance_1m": f1["imbalance"],
            "flow_delta": f5["delta_usd"],
            "flow_n": f5["n"],
            "big_buy": f5.get("big_buy"),
            "big_sell": f5.get("big_sell"),
            "big_buy_usd": f5.get("big_buy_usd"),
            "big_sell_usd": f5.get("big_sell_usd"),
            "big_threshold": thr,
            "cvd_30m": cvd,
            "missed_trades": self.missed,
            "rvol": rv["rvol"],
            "vol_15m_usd": rv["vol_usd"],
            "derivatives": {
                "funding_rate": funding.get("rate"),
                "next_funding_utc": datetime.fromtimestamp(funding["next_ms"] / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if funding.get("next_ms") else None,
                "oi_usd": oi[-1][1] if oi else None,
                "oi_change_15m_pct": oi_change(15),
                "oi_change_1h_pct": oi_change(60),
                "book_imbalance": book,
                "long_short_ratio": ls,
            },
            "errors": list(self.errors)[-3:],
        }


def okx_flows_for(keys: list[str]) -> dict[str, "OKXFlow"]:
    """Um coletor por ativo cripto da lista (não inicia as threads)."""
    return {k: OKXFlow(inst, min_big_usd=big, ct_val=ct, stats=k in CRYPTO_ONLY_STATS)
            for k, (inst, ct, big) in OKX_MARKETS.items() if k in keys}
