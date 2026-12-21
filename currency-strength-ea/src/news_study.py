"""Estudo de reação a notícias: como cada ativo se comporta na hora de cada tipo de dado.

Para cada notícia passada e cada ativo afetado, mede (em M5):

- `range_ratio_60`: quantas vezes a hora seguinte mexeu em relação ao normal daquele
  mesmo horário nos 20 dias anteriores (1 = normal; 3 = três vezes mais).
- `move_5/15/60`: deslocamento do preço 5, 15 e 60 min depois, em ATRs do M5 de antes.
- `range_5/15/60`: amplitude (máx − mín) nas mesmas janelas, em ATRs.
- `follow_hit` / `fade_hit`: entrar no fechamento do 1º candle de 5 min a favor (follow)
  ou contra (fade) esse candle, alvo = stop = metade do candle da notícia (mín. 1 ATR),
  até 55 min. Alvo e stop no mesmo candle contam como perda para os dois.
- `retrace`: a hora terminou devolvendo metade ou mais do 1º movimento de 5 min.
- `up_15` / `dn_15`: quanto o preço subiu / caiu além da entrada nos 15 min (em ATRs). É o
  recuo contra uma venda / uma compra: dá o stop que aguenta a reação típica.

Notícias antigas sem M5 disponível são medidas no H1 (só `range_ratio_60` e direção).

De onde vêm as notícias:
- agenda guardada (ForexFactory, toda semana que o painel ficou aberto) e FOMC oficial;
- dias de dado forte dos EUA às 08:30 e 10:00 de NY detectados pelo próprio mercado
  (pico simultâneo nos pares de dólar e no ouro), para o passado sem agenda guardada.
  Sexta-feira entre os dias 1 e 7 vira "provável payroll". São rótulos inferidos.

Tudo vai para o banco (`StudyStore`) e é medido uma vez só: o estudo cresce sozinho.
É descritivo: diz o tamanho e o comportamento típico da reação, não a direção.
"""
from __future__ import annotations

import math
import threading
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from src import live_clock as clock
from src import econ_calendar as ec

UTC = timezone.utc
USD_PROBES = ("EURUSD", "USDJPY", "GBPUSD", "USDCHF", "AUDUSD", "XAUUSD", "DXY")
DETECT_RATIO = {"M5": 3.0, "H1": 1.8}
MIN_PROBES = 3
STOP_KS = (1, 2, 3)
STUDY_CATEGORIES = {"fomc", "fomc_coletiva", "fomc_ata", "juros", "payroll", "cpi", "ppi", "pce", "emprego", "pib", "varejo", "ism_pmi",
                    "seguro_desemprego", "adp", "jolts", "banco_central", "petroleo",
                    "us_0830", "us_1000", "payroll_provavel"}


def _nan(x) -> float | None:
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else float(x)


_WIN_CACHE: dict = {}


def _window_ranges(df: pd.DataFrame, bars: int) -> pd.Series:
    """Amplitude (máx − mín) de cada janela de `bars` candles seguidos, indexada pelo
    início da janela. Janelas com buraco no meio ficam de fora. Guardada em cache."""
    key = (id(df), len(df), df.index[-1] if len(df) else None, bars)
    hit = _WIN_CACHE.get(key)
    if hit is not None:
        return hit
    if len(df) < bars:
        out = pd.Series(dtype=float)
    else:
        hi = df["high"].astype(float).rolling(bars).max().shift(-(bars - 1))
        lo = df["low"].astype(float).rolling(bars).min().shift(-(bars - 1))
        step = (df.index[1:] - df.index[:-1]).min() if len(df) > 1 else pd.Timedelta(0)
        end = pd.Series(df.index, index=df.index).shift(-(bars - 1))
        ok = (end - df.index.to_series()) == step * (bars - 1)
        out = (hi - lo)[ok.to_numpy()].dropna()
    if len(_WIN_CACHE) > 64:
        _WIN_CACHE.clear()
    _WIN_CACHE[key] = out
    return out


def _slot_ranges(df: pd.DataFrame, t0: pd.Timestamp, width: pd.Timedelta, bars: int, days: int = 20) -> list[float]:
    """Amplitude da mesma janela (mesmo horário UTC) nos `days` dias anteriores que têm dado."""
    ws = _window_ranges(df, bars)
    if ws.empty:
        return []
    look = pd.DatetimeIndex([t0 - pd.Timedelta(days=d) for d in range(1, days * 2 + 1)])
    vals = ws.reindex(look).dropna()
    return [float(v) for v in vals.iloc[:days]]


def measure_m5(m5: pd.DataFrame, t: datetime) -> dict | None:
    """Reação no M5 à notícia das `t` (o candle das `t` precisa existir)."""
    if m5 is None or m5.empty:
        return None
    t0 = pd.Timestamp(t).floor("5min")
    if t0 < m5.index[0] + pd.Timedelta(hours=2) or t0 > m5.index[-1]:
        return None
    pre = m5[m5.index < t0].tail(15)
    post = m5[(m5.index >= t0) & (m5.index < t0 + pd.Timedelta(minutes=60))]
    if len(pre) < 15 or len(post) < 12 or post.index[0] != t0 or (t0 - pre.index[-1]) > pd.Timedelta(minutes=30):
        return None
    h, l, c = pre["high"].to_numpy(float), pre["low"].to_numpy(float), pre["close"].to_numpy(float)
    tr = np.maximum(h[1:], c[:-1]) - np.minimum(l[1:], c[:-1])
    atr = float(tr.mean())
    if not atr or atr <= 0:
        return None
    p0 = float(c[-1])
    ph, pl, pc = post["high"].to_numpy(float), post["low"].to_numpy(float), post["close"].to_numpy(float)
    out = {f"move_{k}": (pc[k // 5 - 1] - p0) / atr for k in (5, 15, 60)}
    for k in (5, 15, 60):
        n = k // 5
        out[f"range_{k}"] = (max(ph[:n].max(), p0) - min(pl[:n].min(), p0)) / atr
    out["up_15"] = max(0.0, float(ph[:3].max()) - p0) / atr
    out["dn_15"] = max(0.0, p0 - float(pl[:3].min())) / atr
    slots = _slot_ranges(m5, t0, pd.Timedelta(minutes=60), 12)
    rng60 = float(ph.max() - pl.min())
    out["range_ratio_60"] = rng60 / float(np.median(slots)) if len(slots) >= 5 and np.median(slots) > 0 else None
    d = int(np.sign(out["move_5"]))
    out["spike_dir"] = d
    out["follow_hit"] = out["fade_hit"] = None
    if d != 0:
        e = pc[0]
        r = max(atr, (ph[0] - pl[0]) / 2)
        for i in range(1, 12):
            up = ph[i] >= e + r
            dn = pl[i] <= e - r
            good, bad = (up, dn) if d > 0 else (dn, up)
            if good and bad:
                out["follow_hit"], out["fade_hit"] = 0.0, 0.0
                break
            if good:
                out["follow_hit"], out["fade_hit"] = 1.0, 0.0
                break
            if bad:
                out["follow_hit"], out["fade_hit"] = 0.0, 1.0
                break
        out["retrace"] = 1.0 if out["move_60"] * d < 0.5 * abs(out["move_5"]) else 0.0
    else:
        out["retrace"] = None
    return out


def measure_h1(h1: pd.DataFrame, t: datetime) -> dict | None:
    """Reação no H1 (notícias antigas): amplitude da hora da notícia vs o normal da hora."""
    if h1 is None or h1.empty:
        return None
    t0 = pd.Timestamp(t).floor("1h")
    i = h1.index.get_indexer([t0])[0]
    if i < 0:
        return None
    bar = h1.iloc[i:i + 1]
    rng = float(bar["high"].iloc[0] - bar["low"].iloc[0])
    slots = _slot_ranges(h1, t0, pd.Timedelta(hours=1), 1)
    if len(slots) < 5 or np.median(slots) <= 0:
        return None
    return {"range_ratio_60": rng / float(np.median(slots)),
            "spike_dir": int(np.sign(float(bar["close"].iloc[0] - bar["open"].iloc[0])))}


def detect_us_releases(data: dict[str, pd.DataFrame], res: str, start: datetime, end: datetime,
                       skip_dates: set | None = None) -> list[dict]:
    """Dias com pico simultâneo às 08:30 / 10:00 de NY nos ativos de dólar."""
    probes = {k: df for k, df in data.items() if k in USD_PROBES and df is not None and not df.empty}
    if len(probes) < MIN_PROBES:
        return []
    skip_dates = skip_dates or set()
    out = []
    day = start.date()
    while day <= end.date():
        if day.weekday() < 5 and day not in skip_dates:
            for (hh, mm), cat in (((8, 30), "us_0830"), ((10, 0), "us_1000")):
                t = clock.local_to_utc("NY", day, hh, mm)
                if t >= end or t < start:
                    continue
                ratios = []
                for df in probes.values():
                    m = (measure_m5_bar_ratio(df, t) if res == "M5" else measure_h1(df, t))
                    if m and m.get("range_ratio_60") is not None:
                        ratios.append(m["range_ratio_60"])
                first_friday = cat == "us_0830" and day.weekday() == 4 and day.day <= 7
                # o payroll sai quase sempre na 1ª sexta do mês: nessa data basta um pico menor
                need = DETECT_RATIO[res] * (0.75 if first_friday else 1.0)
                if len(ratios) >= MIN_PROBES and float(np.median(ratios)) >= need:
                    c = "payroll_provavel" if first_friday else cat
                    out.append({"id": f"det:USD:{t:%Y%m%dT%H%M}", "utc": t, "currency": "USD", "category": c,
                                "category_pt": ec.CATEGORY_PT[c], "label": "EUA · " + ec.CATEGORY_PT[c], "impact": "High",
                                "assets": list(ec.ALL_ASSETS), "origin": "detectado"})
        day += timedelta(days=1)
    return out


def measure_m5_bar_ratio(m5: pd.DataFrame, t: datetime) -> dict | None:
    """Amplitude do candle de 5 min da notícia vs o mesmo candle nos dias anteriores."""
    t0 = pd.Timestamp(t).floor("5min")
    i = m5.index.get_indexer([t0])[0]
    if i < 0:
        return None
    bar = m5.iloc[i:i + 1]
    slots = _slot_ranges(m5, t0, pd.Timedelta(minutes=5), 1)
    if len(slots) < 5 or np.median(slots) <= 0:
        return None
    return {"range_ratio_60": float(bar["high"].iloc[0] - bar["low"].iloc[0]) / float(np.median(slots))}


def _agg(rows: list[dict]) -> dict:
    def med(col, absval=False):
        v = [r[col] for r in rows if r.get(col) is not None]
        if absval:
            v = [abs(x) for x in v]
        return float(np.median(v)) if v else None

    def rate(col):
        v = [r[col] for r in rows if r.get(col) is not None]
        return (float(np.mean(v)), len(v)) if v else (None, 0)

    # recuo nos 15 min contra uma entrada de lado qualquer: cada evento entra com os dois lados
    adverse = [r[c] for r in rows for c in ("up_15", "dn_15") if r.get(c) is not None]
    stop = {"stop_typ": float(np.median(adverse)) if adverse else None, "n_stop": len(adverse) // 2,
            "p_stop": {k: float(np.mean([a >= k for a in adverse])) for k in STOP_KS} if adverse else None}
    fr, fn = rate("follow_hit")
    dr, _ = rate("fade_hit")
    rr, rn = rate("retrace")
    return {"n": len(rows), "n_m5": sum(1 for r in rows if r.get("res") == "M5"),
            "range_ratio": med("range_ratio_60"), "move_15": med("move_15", True), "range_15": med("range_15"),
            "range_5": med("range_5"), "follow": fr, "fade": dr, "n_trades": fn, "retrace": rr, "n_retrace": rn, **stop}


class NewsStudy:
    def __init__(self, store=None, watch: list[str] | None = None, log=print):
        self.store = store
        self.watch = set(watch or ec.ALL_ASSETS)
        self.log = log
        self.lock = threading.Lock()
        self._mem: list[dict] = []          # sem banco (demo): só em memória
        # (release, ativo) -> resolução já medida ("M5" é definitiva; "H1" e "M5-" podem ser refeitas no M5)
        self._done: dict = store.measured_ids() if store is not None else {}
        self._tried: dict = {}   # (release, ativo) -> início do H1 em que já tentou sem sucesso
        self._summary: dict = {}
        self._dirty = True
        self.backfill_state = "aguardando"

    # -- medir e guardar -----------------------------------------------------------------
    def _save(self, rel: dict, asset: str, origin: str, res: str, m: dict) -> None:
        if self.store is not None:
            self.store.save_reaction(rel, asset, origin, res, m)
        else:
            self._mem.append({"release_id": rel["id"], "asset": asset, "utc": rel["utc"], "category": rel["category"],
                              "origin": origin, "res": res, **m})
        self._done[(rel["id"], asset)] = res
        self._dirty = True

    def measure_releases(self, releases: list[dict], m5: dict[str, pd.DataFrame], h1: dict[str, pd.DataFrame],
                         now: datetime, origin: str = "agenda") -> int:
        n = 0
        for rel in releases:
            if rel["category"] not in STUDY_CATEGORIES:
                continue
            if rel.get("impact") not in ("High", "Medium"):
                continue
            if rel["utc"] + timedelta(minutes=65) > now:
                continue
            for a in rel["assets"]:
                k = (rel["id"], a)
                if a not in self.watch or self._done.get(k) == "M5":
                    continue
                m, res = measure_m5(m5.get(a), rel["utc"]), "M5"
                h = h1.get(a)
                h_start = h.index[0] if h is not None and not h.empty else None
                if m is None and k not in self._done and h_start is not None and not (k in self._tried and self._tried[k] <= h_start):
                    m, res = measure_h1(h, rel["utc"]), "H1"
                    if m is None:
                        self._tried[k] = h_start   # só tenta de novo com um H1 que comece antes
                if m is None:
                    continue
                self._save(rel, a, rel.get("origin", origin), res, m)
                n += 1
        return n

    def upgrade_windows(self, releases: list[dict], window, now: datetime, log=print, max_calls: int = 800) -> int:
        """Mede no M5 notícias antigas baixando só a janela de cada uma (`window(ativo, t)`).
        Guarda a amplitude vs o normal medida no H1 quando a janela curta não dá para calculá-la."""
        old = {(r["release_id"], r["asset"]): r for r in self.rows()}
        no_data: dict[str, datetime] = {}       # ativo -> data a partir da qual (para trás) a fonte não tem M5
        calls = n = 0
        for rel in sorted(releases, key=lambda r: r["utc"], reverse=True):
            if rel["category"] not in STUDY_CATEGORIES or rel.get("impact") != "High" or rel["utc"] + timedelta(minutes=65) > now:
                continue
            for a in rel["assets"]:
                k = (rel["id"], a)
                if a not in self.watch or self._done.get(k) == "M5" or (a in no_data and rel["utc"] <= no_data[a]):
                    continue
                if calls >= max_calls:
                    return n
                try:
                    df = window(a, rel["utc"])
                except Exception as exc:  # noqa: BLE001
                    log(f"janela M5 {a} {rel['utc']:%Y-%m-%d}: {exc}")
                    continue
                if df is None:
                    no_data[a] = now            # fonte não tem M5 antigo deste ativo
                    continue
                calls += 1
                if df.empty:
                    no_data[a] = rel["utc"]
                    continue
                m = measure_m5(df, rel["utc"])
                if m is None:
                    continue
                prev = old.get(k) or {}
                if m.get("range_ratio_60") is None and prev.get("range_ratio_60") is not None:
                    m["range_ratio_60"] = prev["range_ratio_60"]
                self._save(rel, a, prev.get("origin") or rel.get("origin", "agenda"), "M5", m)
                n += 1
        return n

    def detect_and_measure(self, m5: dict, h1: dict, now: datetime, covered_dates: set) -> int:
        n = 0
        for data, res in ((m5, "M5"), (h1, "H1")):
            idx = [df.index for df in data.values() if df is not None and not df.empty]
            if not idx:
                continue
            start = max(min(i[0] for i in idx).to_pydatetime() + timedelta(days=8), now - timedelta(days=800))
            rels = detect_us_releases(data, res, start, now - timedelta(minutes=65), covered_dates)
            n += self.measure_releases(rels, m5, h1, now, origin="detectado")
        return n

    # -- resumo --------------------------------------------------------------------------
    def rows(self) -> list[dict]:
        return self.store.reactions() if self.store is not None else list(self._mem)

    def summary(self) -> dict:
        """{categoria: {ativo: agregado, "_todos": agregado}}"""
        if not self._dirty:
            return self._summary
        by: dict = {}
        for r in self.rows():
            by.setdefault(r["category"], {}).setdefault(r["asset"], []).append(r)
        out = {}
        for cat, assets in by.items():
            out[cat] = {a: _agg(rs) for a, rs in assets.items()}
            out[cat]["_todos"] = _agg([r for rs in assets.values() for r in rs])
            out[cat]["_events"] = len({r["release_id"] for rs in assets.values() for r in rs})
        self._summary, self._dirty = out, False
        return out

    def typical(self, category: str, assets: list[str]) -> dict | None:
        s = self.summary().get(category)
        if not s:
            return None
        per = {a: s[a] for a in assets if a in s}
        top = max(per.items(), key=lambda kv: kv[1]["range_ratio"] or 0) if per else None
        return {"events": s.get("_events", 0), "all": s.get("_todos"),
                "top_asset": top[0] if top else None, "top": top[1] if top else None, "per_asset": per}

    def view(self) -> dict:
        s = self.summary()
        cats = sorted(s, key=lambda c: -(s[c]["_todos"]["range_ratio"] or 0))
        return {"categories": [{"category": c, "label": ec.CATEGORY_PT.get(c, c), "events": s[c]["_events"],
                                "all": s[c]["_todos"],
                                "assets": {a: v for a, v in s[c].items() if not a.startswith("_")}} for c in cats],
                "measured": sum(v["_todos"]["n"] for v in s.values()),
                "backfill": self.backfill_state}


def backfill_long(news: "NewsStudy", calendar, source, keys: list[str], store=None, log=print, now: datetime | None = None) -> int:
    """Uma vez por dia: baixa H1 de ~2 anos (se a fonte souber) e mede as reuniões do FOMC
    e os dias de dado forte dos EUA desse período. Roda em segundo plano."""
    fetch = getattr(source, "long_history", None)
    if fetch is None:
        news.backfill_state = "fonte sem histórico longo"
        return 0
    if store is not None:
        last = store.meta_get("long_backfill_v2_at")
        if last and (datetime.now(UTC) - datetime.fromisoformat(last)).total_seconds() < 20 * 3600:
            news.backfill_state = "feito nas últimas 24 h"
            return 0
    news.backfill_state = "baixando histórico de 2 anos…"
    h1 = {}
    for k in keys:
        try:
            df = fetch(k)
            if df is not None and not df.empty:
                h1[k] = df
        except Exception as exc:  # noqa: BLE001
            log(f"histórico longo {k}: {exc}")
    now = now or datetime.now(UTC)
    news.backfill_state = "medindo notícias passadas…"
    n = 0
    if calendar is not None:
        n += news.measure_releases(calendar.releases(end=now), {}, h1, now)
    covered = set()
    if calendar is not None:
        covered = {clock.local_now("NY", r["utc"]).date() for r in calendar.releases()
                   if r["currency"] == "USD" and r["source"] == "ForexFactory"}
    idx = [df.index for df in h1.values()]
    rels = []
    if idx:
        start = max(min(i[0] for i in idx).to_pydatetime() + timedelta(days=30), now - timedelta(days=800))
        rels = detect_us_releases(h1, "H1", start, now - timedelta(minutes=65), covered)
        n += news.measure_releases(rels, {}, h1, now, origin="detectado")
    window = getattr(source, "event_window", None)
    if window is not None:
        news.backfill_state = "baixando o M5 da hora de cada notícia antiga…"
        allrel = (calendar.releases(end=now) if calendar is not None else []) + [{**r, "origin": "detectado"} for r in rels]
        up = news.upgrade_windows(allrel, window, now, log=log)
        log(f"Estudo de notícias: {up} notícias antigas medidas no M5 (janela da notícia).")
        n += up
    if store is not None:
        store.meta_set("long_backfill_v2_at", datetime.now(UTC).isoformat())
    news.backfill_state = f"pronto ({n} medições novas)"
    log(f"Estudo de notícias: {n} medições novas no histórico de 2 anos.")
    return n
