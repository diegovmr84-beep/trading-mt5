"""Monta o snapshot do dashboard: fonte de dado + perfis + relógio + métricas.

Cadência:
- rápido (a cada ciclo, ~2 s): tick, M1, ticks, conta -> preço, Δ, VWAP do
  dia, polaridade, fluxo, spread, posições.
- lento (a cada `slow_every_s`, ~60 s): M5 e H1 -> níveis-chave, volume
  relativo, exaustão, perfil horário.

Chamadas ao MT5 acontecem numa única thread (a do loop): o pacote MetaTrader5
não é thread-safe.
"""

from __future__ import annotations

import math
import re
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from src import column_bias as cb
from src import dxy_study
from src import econ_calendar as ec
from src import forward_check
from src import live_clock as clock
from src import live_metrics as lm
from src import live_study as study
from src import surprise_study as surp
from src.live_assets import profile_for, session_closed, usd_per_quote

UTC = timezone.utc
CALIB_EVERY_S = 900      # recalibra o viés das colunas a cada 15 min
FLIP_ALERT_S = 600       # aviso de viés que virou fica 10 min


def jsonable(obj):
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return None if math.isnan(f) or math.isinf(f) else f
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, datetime):
        return obj.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return obj


def day_bounds(profile, now: datetime) -> tuple[datetime, datetime, datetime | None]:
    """(início do dia do ativo, início do dia anterior, abertura do pregão principal do dia)."""
    tz, hm, wd = profile.anchor
    start = clock.last_anchor(now, tz, hm, wd)
    prev = clock.last_anchor(now, tz, hm, wd, back=1)
    cash_open = None
    if profile.cash:
        ctz, (oh, om), _ = profile.cash
        d0 = clock.local_now(ctz, start).date()
        for k in range(0, 4):
            t = clock.local_to_utc(ctz, d0 + timedelta(days=k), oh, om)
            if t >= start:
                cash_open = t if (t - start) < timedelta(hours=30) else None
                break
    return start, prev, cash_open


class Engine:
    def __init__(self, source, keys: list[str], suffix: str = "", slow_every_s: float = 60.0, thresholds: dict | None = None,
                 crypto_flow=None, daily_loss_limit: float | None = None, max_trades: int | None = None, account_day_tz: str = "BRT",
                 calendar=None, news=None, store=None):
        self.src = source
        self.keys = keys
        self.symbols = source.resolve(keys, suffix)
        self.watch = [(k, s) for k, s in self.symbols.items() if s]
        self.missing = [k for k, s in self.symbols.items() if not s]
        self.sym_to_key = {s: k for k, s in self.watch}
        self.slow_every_s = slow_every_s
        self.thresholds = thresholds or {}
        # {ativo: OKXFlow}; aceita um OKXFlow solto (BTC) por compatibilidade
        self.crypto = crypto_flow if isinstance(crypto_flow, dict) else ({"BTCUSD": crypto_flow} if crypto_flow is not None else {})
        self.daily_loss_limit = daily_loss_limit
        self.max_trades = max_trades
        self.account_day_tz = account_day_tz
        self._slow_at = 0.0
        self._corr: dict = {"keys": [], "matrix": []}
        self._slow: dict[str, dict] = {}
        # agenda econômica, estudo de notícias e validação ao vivo (store=None: não grava nada, ex. demo)
        self.calendar = calendar
        self.news = news
        self.store = store
        self._releases: list[dict] = []
        self._releases_at: float | None = None   # None = nunca (monotonic() conta desde o boot e pode ser pequeno)
        self._detect_at: float | None = None
        self._last_logged: dict[str, pd.Timestamp] = {}
        self._forward: dict = {}
        self.study_errors: list[str] = []
        self._alert_since: dict[str, datetime] = {}   # alerta -> quando apareceu (some quando deixa de valer)
        # stop (= alvo) em ATRs do M5 escolhido no painel: muda a coluna de acerto, custo e alertas
        k = (store.meta_get("stop_k") if store is not None else None) or "1"
        self.stop_k = int(k) if k in ("1", "2", "3") else 1
        self._calib: dict = {}                # {k: {ativo: {sinal: taxa}}} recalibrado a cada CALIB_EVERY_S
        self._calib_at: float | None = None
        self._calib_n = 0
        self._dxy_rel: dict = {}
        self._bias_prev: dict[str, dict] = {}
        self._flips: dict[str, dict] = {}     # viés que virou (aviso de saída), fica 10 min
        self._past: list[dict] = []           # notícias dos últimos 7 dias, para lançar o valor divulgado
        self._surprise: dict = {}
        self._info = {s: source.symbol_info(s) for _, s in self.watch}
        self.src.detect_offset([s for _, s in self.watch])

    # -- parte lenta ---------------------------------------------------------------
    def _refresh_slow(self) -> None:
        now = self.src.now()
        closes = {}
        for key, s in self.watch:
            m5 = self.src.rates(s, "M5")
            h1 = self.src.rates(s, "H1")
            prof = profile_for(key)
            closed = m5[m5.index + pd.Timedelta(minutes=5) <= now] if not m5.empty else m5
            base = {}
            for k in study.STOP_KS:
                try:
                    base[k] = study.build_base(closed, prof.anchor, k=k)
                except Exception:
                    base[k] = None
            self._slow[s] = {"m5": m5, "h1": h1, "profile": lm.hourly_profile(m5), "study": base,
                             "typical_range": study.typical_daily_range(h1, prof.anchor, now)}
            if not m5.empty:
                closes[key] = m5["close"]
        try:
            self._corr = study.correlations(closes, now)
        except Exception:
            self._corr = {"keys": [], "matrix": []}
        try:
            self._dxy_rel = dxy_study.relations(closes, now)
        except Exception as exc:  # noqa: BLE001
            self._dxy_rel = {}
            self.study_errors = (self.study_errors + [f"DXY: {type(exc).__name__}: {exc}"])[-5:]
        loaded = sum(1 for v in self._slow.values() if not v["m5"].empty)
        if (self._calib_at is None or time.monotonic() - self._calib_at >= CALIB_EVERY_S or not self._calib
                or loaded > self._calib_n):     # chegou histórico de mais ativos: recalibra na hora
            self._calibrate(now)
        self._studies_tick(now)
        self._slow_at = time.monotonic()

    def _calibrate(self, now: datetime) -> None:
        """Mede, em cada ativo, quanto seguir cada sinal das colunas acertou (trade 1:1, por stop)."""
        try:
            dxy_s = next((s for k, s in self.watch if k == dxy_study.DXY_KEY), None)
            dxy_dir = None
            if dxy_s and dxy_s in self._slow:
                m5d = self._slow[dxy_s]["m5"]
                dxy_dir = cb.dxy_direction(m5d[m5d.index + pd.Timedelta(minutes=5) <= now], profile_for("DXY").anchor)
            per_k: dict[int, dict] = {k: {} for k in study.STOP_KS}
            for key, s in self.watch:
                sl = self._slow.get(s)
                if not sl or sl["m5"].empty:
                    continue
                m5 = sl["m5"][sl["m5"].index + pd.Timedelta(minutes=5) <= now]
                r = (self._dxy_rel.get(key) or {}).get("r")
                feats = cb.features(m5, profile_for(key).anchor, dxy_dir if key != dxy_study.DXY_KEY else None, r)
                for k in study.STOP_KS:
                    per_k[k][key] = cb._follow_stats((sl.get("study") or {}).get(k), feats)
            got = {k: cb.calibrate(v) for k, v in per_k.items() if v}
            if got:
                self._calib = got
                self._calib_n = len(per_k[study.STOP_KS[0]])
            self._calib_at = time.monotonic()
        except Exception as exc:  # noqa: BLE001
            self._calib_at = time.monotonic()
            self.study_errors = (self.study_errors + [f"calibração: {type(exc).__name__}: {exc}"])[-5:]

    def calibration_view(self) -> dict:
        """Tabela "quanto cada sinal acertou" do stop escolhido: por sinal, a média de todos e cada ativo."""
        c = self._calib.get(self.stop_k) or {}
        if not c:
            return {}
        out = {"pool": {f: {"p": v["p"], "p_raw": v["p_raw"], "n_eff": v["n_eff"]} for f, v in c["_pool"].items()},
               "assets": {a: {f: round(v["p"], 4) for f, v in fs.items()} for a, fs in c.items() if a != "_pool"},
               "labels": cb.FEATURE_TXT}
        return out

    def _bias(self, rows: list[dict], now: datetime) -> dict | None:
        """Viés por coluna em cada linha, estado do DXY e viradas de viés (aviso de saída)."""
        dxy_view = None
        try:
            dxy_view = dxy_study.view(rows, self._dxy_rel)
        except Exception as exc:  # noqa: BLE001
            self.study_errors = (self.study_errors + [f"DXY: {type(exc).__name__}: {exc}"])[-5:]
        ctx = None
        if dxy_view:
            ctx = {"dir": dxy_view["state"]["dir"], "corr": {a["key"]: a["r"] for a in dxy_view["assets"]}}
        cal = self._calib.get(self.stop_k) or {}
        for r in rows:
            if "error" in r:
                continue
            try:
                b = cb.row_bias(r, cal.get(r["key"]), ctx)
            except Exception as exc:  # noqa: BLE001
                self.study_errors = (self.study_errors + [f"viés {r['key']}: {type(exc).__name__}: {exc}"])[-5:]
                continue
            r["bias"] = b
            prev = self._bias_prev.get(r["key"])
            if prev and prev["dir"] and prev["strong"] and b["dir"] != prev["dir"] and (r.get("feed_delay_s") or 0) < 300:
                self._flips[r["key"]] = {"from": prev["label"], "to": b["label"], "at": now, "price": r.get("price"),
                                         "symbol": r["symbol"], "why": b["nogo"]}
            if b["strong"] or b["dir"] == 0 or (prev and b["dir"] != prev["dir"]):
                self._bias_prev[r["key"]] = {"dir": b["dir"], "strong": b["strong"], "label": b["label"]}
            fl = self._flips.get(r["key"])
            if fl and b["strong"] and b["dir"] != 0 and fl["to"] != b["label"]:
                self._flips.pop(r["key"], None)     # já firmou num novo viés forte: o aviso antigo sai
        self._flips = {k: v for k, v in self._flips.items() if (now - v["at"]).total_seconds() < FLIP_ALERT_S}
        return dxy_view

    def _studies_tick(self, now: datetime) -> None:
        """Mede notícias que já passaram, detecta dias de dado no histórico e confere vereditos."""
        m5k = {k: self._slow[s]["m5"] for k, s in self.watch if s in self._slow}
        h1k = {k: self._slow[s]["h1"] for k, s in self.watch if s in self._slow}
        try:
            if self.news is not None and self.calendar is not None:
                self.news.measure_releases(self.calendar.releases(end=now), m5k, h1k, now)
            due = self._detect_at is None or time.monotonic() - self._detect_at >= 3600
            if self.news is not None and due and m5k and all(not v.empty for v in m5k.values()):
                self.news.detect_and_measure(m5k, h1k, now, self.covered_dates())
                self._detect_at = time.monotonic()
            if self.store is not None:
                for k, df in m5k.items():
                    if not df.empty:
                        forward_check.resolve_pending(self.store, k, df, now)
                self._forward = forward_check.summary(self.store.hit_rows())
        except Exception as exc:  # estudo nunca derruba a tela
            self.study_errors = (self.study_errors + [f"{type(exc).__name__}: {exc}"])[-5:]

    def covered_dates(self) -> set:
        """Dias (em NY) em que há agenda guardada dos EUA: neles não se "detecta" dado."""
        if self.calendar is None:
            return set()
        out = set()
        for r in self.calendar.releases():
            if r["currency"] == "USD" and r["source"] == "ForexFactory":
                out.add(clock.local_now("NY", r["utc"]).date())
        return out

    def _release_views(self, now: datetime) -> list[dict]:
        """Agenda de ontem até +7 dias, só do que mexe nos ativos da lista, com o valor divulgado
        (se você lançou) e o que os ativos fizeram antes quando o dado veio acima/abaixo."""
        if self.calendar is None:
            return []
        if self._releases_at is None or time.monotonic() - self._releases_at >= 30:
            keys = {k for k, _ in self.watch}
            watch = [k for k, _ in self.watch]
            actuals = {(a["release_id"], a["title"]): a for a in self.store.actuals()} if self.store is not None else {}
            if self.news is not None and actuals:
                try:
                    self._surprise = surp.build(list(actuals.values()), self.news.rows())
                except Exception as exc:  # noqa: BLE001
                    self.study_errors = (self.study_errors + [f"surpresa: {type(exc).__name__}: {exc}"])[-5:]
            rels, past = [], []
            for r in self.calendar.releases(now - timedelta(days=7), now + timedelta(days=7)):
                mine = sorted(set(r["assets"]) & keys)
                if not mine or not (r["impact"] in ("High", "Medium")):
                    continue
                items = []
                for i in r["items"]:
                    a = actuals.get((r["id"], i["title"]))
                    it = {**i, "actual": a["actual"] if a else None, "sign": a["sign"] if a else None,
                          "basis": a["basis"] if a else None}
                    if i["impact"] != "Low" and (i.get("forecast") or i.get("previous")):
                        s1, s2 = (surp.outlook(self._surprise, r["currency"], i["title"], sg, [k for k in watch if k in mine])
                                  for sg in (1, -1))
                        it["if_above"], it["if_below"] = surp.outlook_text(s1), surp.outlook_text(s2)
                        if a and a["sign"] is not None:
                            it["after"] = surp.outlook_text(surp.outlook(self._surprise, r["currency"], i["title"], a["sign"], mine))
                    items.append(it)
                r = {**r, "assets": mine, "items": items}
                if r["utc"] <= now and any(i.get("forecast") or i.get("previous") for i in items):
                    past.append(r)
                if r["utc"] >= now - timedelta(days=1):
                    typ = self.news.typical(r["category"], mine) if self.news is not None else None
                    rels.append({**r, "typical": typ})
            self._releases, self._past, self._releases_at = rels, past, time.monotonic()
        return [{**ec.release_view(r, now, r.get("typical")), "minutes_from_now": round((r["utc"] - now).total_seconds() / 60)}
                for r in self._releases]

    def actuals_form(self, now: datetime) -> list[dict]:
        """Itens das notícias que já saíram (7 dias), mais recentes primeiro, para digitar o valor."""
        out = []
        for r in sorted(self._past, key=lambda r: r["utc"], reverse=True):
            for i in r["items"]:
                if i["impact"] == "Low" or not (i.get("forecast") or i.get("previous")):
                    continue
                out.append({"release_id": r["id"], "utc": r["utc"], "label": r["label"], "impact": i["impact"],
                            "title": i["title"], "title_pt": i["title_pt"], "forecast": i.get("forecast"),
                            "previous": i.get("previous"), "actual": i.get("actual"), "sign": i.get("sign"),
                            "basis": i.get("basis"), "after": i.get("after"),
                            "measuring": (now - r["utc"]).total_seconds() < 65 * 60})
        return out[:60]

    def set_actual(self, release_id: str, title: str, actual: str) -> dict:
        """Grava (ou apaga, se vazio) o valor divulgado de um item da agenda."""
        if self.store is None:
            raise ValueError("sem banco (modo demo ou --no-calendar): nada é gravado")
        if self.calendar is None:
            raise ValueError("agenda desligada")
        rel = next((r for r in self.calendar.releases() if r["id"] == release_id), None)
        if rel is None:
            raise ValueError("notícia não encontrada na agenda guardada")
        if not str(actual or "").strip():
            self.store.delete_actual(release_id, title)
            self._releases_at = None
            return {"deleted": True}
        row = surp.make_row(rel, title, actual)
        if row is None:
            raise ValueError("valor não reconhecido (use, por exemplo, 0.3%, 227K, -1.2, 52.4)")
        self.store.save_actual(row)
        self._releases_at = None   # a agenda e o estudo refazem na próxima atualização
        return {"sign": row["sign"], "basis": row["basis"], "value": row["value"]}

    def set_stop_k(self, k: int) -> None:
        if int(k) not in study.STOP_KS:
            raise ValueError("stop deve ser 1, 2 ou 3 ATRs")
        self.stop_k = int(k)
        if self.store is not None:
            self.store.meta_set("stop_k", str(self.stop_k))

    def _asset_news(self, key: str, views: list[dict]) -> dict | None:
        """Notícia forte mais próxima deste ativo entre 15 min atrás e 60 min à frente."""
        best = None
        for v in views:
            if v["impact"] != "High" or key not in v["assets"]:
                continue
            m = v["minutes_from_now"]
            if -15 <= m <= 60 and (best is None or abs(m) < abs(best["minutes_from_now"])):
                best = v
        if best is None:
            return None
        per = ((best.get("typical") or {}).get("per_asset") or {}).get(key)
        realized = [{"title_pt": i["title_pt"], "actual": i["actual"], "forecast": i.get("forecast"),
                     "previous": i.get("previous"), "sign": i["sign"],
                     "basis": i.get("basis"), "after": i.get("after")}
                    for i in best["items"] if i.get("actual") and i.get("sign") is not None]
        return {"label": best["label"], "short": best.get("short"), "category": best["category"], "minutes_from_now": best["minutes_from_now"],
                "utc": best["utc"], "typical": per, "block": -15 <= best["minutes_from_now"] <= 30, "realized": realized}

    # -- por ativo -------------------------------------------------------------------
    def _row(self, key: str, s: str, now: datetime, views: list[dict] | None = None) -> dict:
        prof = profile_for(key)
        info = self._info[s]
        t = self.src.tick(s)
        m1 = self.src.rates(s, "M1")
        slow = self._slow.get(s, {})
        m5, h1 = slow.get("m5", pd.DataFrame()), slow.get("h1", pd.DataFrame())
        row: dict = {"key": key, "symbol": s, "label": prof.label, "asset_class": prof.asset_class, "description": info.get("description")}
        if t is None or m1.empty:
            loading = getattr(self.src, "loading", None)
            row["error"] = "carregando histórico…" if loading and loading(s) else "sem cotação"
            return row
        bid, ask = t["bid"], t["ask"]
        price = (bid + ask) / 2
        pip, unit = lm.pip_size(info["digits"], info["point"], fx=prof.asset_class == "moeda")
        spread = ask - bid if bid and ask else None

        ref24 = lm.price_at_or_before(m1, now - timedelta(hours=24))
        if ref24 is None and not h1.empty:
            ref24 = lm.price_at_or_before(h1, now - timedelta(hours=24))
        ch24 = lm.pct_change(price, ref24)

        day_start, prev_start, cash_open = day_bounds(prof, now)
        kl = lm.key_levels(m5, now, day_start, prev_start, cash_open, prof.or_minutes, prof.overnight, price)
        m1_day = m1[m1.index >= day_start]
        vw = kl["vwap_day"] if kl["vwap_day"] is not None else lm.vwap(m1_day)
        pol = lm.polarity(m1_day, vw, price, now)

        m1_24 = lm.window(m1, now, 24)
        rng = lm.range_position(m1_24, price)
        closed_m5 = m5[m5.index + pd.Timedelta(minutes=5) <= now] if not m5.empty else m5
        atr_m5 = lm.atr(closed_m5, 14)
        near = lm.nearest_levels(kl["levels"], price, atr_m5)
        p5 = lm.price_at_or_before(m1, now - timedelta(minutes=5))
        move5 = None if (not atr_m5 or p5 is None) else (price - p5) / atr_m5

        rv15 = lm.relative_volume(m5, now, n_bars=3) if not m5.empty else {"rvol": None}
        rv5 = lm.relative_volume(m5, now, n_bars=1) if not m5.empty else {"rvol": None}
        ex = lm.exhaustion(h1, ch24) if not h1.empty else {"percentile": None, "z": None}

        ticks = self.src.ticks(s)
        now_ms = int(now.timestamp() * 1000)
        f5 = lm.order_flow(ticks, now_ms, window_s=300)
        f1 = lm.order_flow(ticks, now_ms, window_s=60)

        spark = m1_24["close"].resample("10min").last().dropna() if not m1_24.empty else pd.Series(dtype=float)
        age = (now - t["time_utc"]).total_seconds() if t.get("time_utc") else None
        closed, opens_in = session_closed(prof, now)

        row.update({
            "price": price, "bid": bid, "ask": ask, "digits": info["digits"], "pip": pip, "unit": unit,
            "quote_age_s": age, "market_closed": closed, "opens_in_min": opens_in,
            "feed_delay_s": getattr(self.src, "feed_delay", lambda _s: 0)(s),
            "change_24h": ch24,
            "change_day": lm.pct_change(price, kl["day_open"]),
            "day_start_utc": day_start, "cash_open_utc": cash_open,
            "exhaustion_pct": ex["percentile"], "exhaustion_z": ex["z"],
            "high_24h": rng["high"], "low_24h": rng["low"], "range_pos": rng["position"],
            "vwap_day": vw, "vwap_side": pol["side"], "vwap_flip_min": pol["flip_minutes"],
            "levels": kl["levels"], "level_above": near["above"], "level_below": near["below"],
            "atr_m5": atr_m5, "atr_m5_pips": None if atr_m5 is None else atr_m5 / pip,
            "move_5m_atr": move5,
            "spread": spread, "spread_pips": None if spread is None else spread / pip, "spread_estimated": bool(t.get("spread_estimated")),
            "spread_atr": None if (spread is None or not atr_m5) else spread / atr_m5,
            "breakeven_1atr": None if (spread is None or not atr_m5) else lm.breakeven_hit_rate(atr_m5, spread),
            "rvol": rv15["rvol"], "rvol_5m": rv5["rvol"], "rvol_kind": "tick",
            "flow_mode": f5["mode"], "flow_source": "ticks da corretora", "flow_imbalance": f5["imbalance"],
            "flow_delta": f5["delta"], "flow_n": f5["n"], "flow_imbalance_1m": f1["imbalance"],
            "big_buy": f5["big_buy"], "big_sell": f5["big_sell"], "big_threshold": f5["big_threshold"],
            "hourly_profile": slow.get("profile"),
            "spark": [float(v) for v in spark.to_numpy()],
            "spark_start_utc": spark.index[0] if len(spark) else None,
            "lot": {**{k: info[k] for k in ("tick_size", "tick_value", "volume_min", "volume_step", "volume_max", "contract_size")},
                    "tick_value": info["tick_value"] * (usd_per_quote(s, price, self._fx()) if info.get("tick_value_in_quote") else 1.0)},
        })
        # --- estudos: acerto histórico na situação atual e força do dia
        p15 = lm.price_at_or_before(m1, now - timedelta(minutes=15))
        st_side, st_mom, st_bucket = study.current_state(price, vw, p15, now)
        bases = slow.get("study") or {}
        k_sel = self.stop_k
        need_by_k = {k: (None if (spread is None or not atr_m5) else lm.breakeven_hit_rate(k * atr_m5, spread)) for k in study.STOP_KS}
        hit_by_k = {}
        for k in study.STOP_KS:
            h = study.hit_rate(bases.get(k), st_side, st_mom, st_bucket, need_by_k[k])
            hit_by_k[k] = {**h, "k": k} if h else None
        row["mom15"] = st_mom
        row.update({"stop_k": k_sel, "hit": hit_by_k[k_sel], "hit_by_k": hit_by_k, "need_by_k": need_by_k,
                    "stop_dist": None if not atr_m5 else k_sel * atr_m5,
                    "stop_pips": None if not atr_m5 else k_sel * atr_m5 / pip,
                    "spread_stop": None if (spread is None or not atr_m5) else spread / (k_sel * atr_m5)})
        news = self._asset_news(key, views or [])
        if news is not None and atr_m5:
            typ = news.get("typical") or {}
            st = typ.get("stop_typ") if typ.get("n_stop", 0) >= 3 else None      # com menos de 3 notícias, não sugere
            news["stop_atr"] = st
            news["stop_pips"] = None if st is None else st * atr_m5 / pip
        row["news"] = news
        if self.store is not None and atr_m5:
            # anota uma vez por candle de 5 min: entrada = preço na virada do candle (M1, mais fresco que o M5)
            edge = pd.Timestamp(now).floor("5min")
            entry = lm.price_at_or_before(m1, edge.to_pydatetime())
            if self._last_logged.get(key) != edge and entry is not None and (pd.Timestamp(now) - edge).total_seconds() < 90:
                for k, h in hit_by_k.items():
                    if h:
                        self.store.log_hit(key, (edge - pd.Timedelta(minutes=5)).to_pydatetime(), k, h, float(entry), atr_m5,
                                           bool(news and news["block"]))
                self._last_logged[key] = edge
        lv = {l["name"]: l["price"] for l in kl["levels"]}
        row.update(study.day_strength(price, kl["day_open"], lv.get("Máx. dia"), lv.get("Mín. dia"), slow.get("typical_range")))
        row["typical_range"] = slow.get("typical_range")

        flow = self.crypto.get(key)
        if flow is not None:
            c = flow.snapshot()
            row.update({
                "flow_mode": "real", "flow_source": c["source"], "flow_imbalance": c["flow_imbalance"],
                "flow_imbalance_1m": c["flow_imbalance_1m"], "flow_delta": c["flow_delta"], "flow_n": c["flow_n"],
                "big_buy": c["big_buy"], "big_sell": c["big_sell"], "big_threshold": c["big_threshold"],
                "big_buy_usd": c["big_buy_usd"], "big_sell_usd": c["big_sell_usd"],
                "cvd_30m": c["cvd_30m"], "derivatives": c["derivatives"], "crypto_status": c["status"],
                "crypto_errors": c["errors"], "missed_trades": c["missed_trades"],
            })
            if c["rvol"] is not None:
                row.update({"rvol": c["rvol"], "rvol_kind": "real", "vol_15m_usd": c["vol_15m_usd"]})
        return row

    def _fx(self) -> dict:
        """Câmbio ao vivo para converter o valor do ponto de índices em iene (JP225)."""
        s = self.symbols.get("USDJPY")
        t = self.src.tick(s) if s else None
        return {"USDJPY": (t["bid"] + t["ask"]) / 2} if t else {}

    def stamp_alerts(self, alerts: list[dict], now: datetime) -> list[dict]:
        """Marca quando cada alerta apareceu. Os alertas são refeitos a cada atualização: só
        aparece o que vale agora. O mesmo alerta (mesmo tipo e ativo, mesmo texto a menos dos
        números, que mudam a cada segundo) mantém a hora em que surgiu."""
        seen = {}
        for a in alerts:
            key = f"{a['kind']}|{a.get('symbol')}|" + re.sub(r"[\d.,:+−-]+", "#", a["text"])
            since = self._alert_since.get(key, now)
            seen[key] = since
            a["since_utc"] = since
            a["age_min"] = (now - since).total_seconds() / 60
        self._alert_since = seen
        order = {"critical": 0, "serious": 1, "warning": 2, "info": 3}
        alerts.sort(key=lambda a: (order.get(a["level"], 9), a["age_min"]))
        return alerts

    # -- conta -------------------------------------------------------------------------
    def _account(self, now: datetime) -> dict | None:
        try:
            st = self.src.account_state()
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}
        if st is None:
            return None
        day0 = clock.last_anchor(now, self.account_day_tz, (0, 0))
        try:
            closed = self.src.closed_trades(day0)
            pos = self.src.positions()
        except Exception as exc:
            return {"state": st, "error": f"{type(exc).__name__}: {exc}"}
        for p in pos:
            p["key"] = self.sym_to_key.get(p["symbol"], p["symbol"])
        floating = st.get("floating")
        day = lm.account_day_stats(closed, floating, self.daily_loss_limit, self.max_trades)
        return {"state": st, "positions": pos, "day": day, "day_start_utc": day0,
                "closed": [{"time": c["time"], "symbol": c["symbol"], "pnl": c["pnl"]} for c in closed[-30:]]}

    def snapshot(self) -> dict:
        now = self.src.now()
        incomplete = any(v["m5"].empty or v["h1"].empty for v in self._slow.values())
        since = time.monotonic() - self._slow_at
        if since >= self.slow_every_s or not self._slow or (incomplete and since >= 10):
            self._refresh_slow()
        views = self._release_views(now)
        rows = []
        for key, s in self.watch:
            try:
                rows.append(self._row(key, s, now, views))
            except Exception as exc:  # um ativo com problema não derruba a tela
                rows.append({"key": key, "symbol": s, "error": f"{type(exc).__name__}: {exc}"})
        dxy_view = self._bias(rows, now)
        clk = clock.clock_snapshot(now, [k for k, _ in self.watch])
        try:
            clk["bands"] = clock.vol_bands(clk["sessions"], {r["key"]: r.get("hourly_profile") for r in rows if "error" not in r}, now)
        except Exception as exc:  # noqa: BLE001
            clk["bands"] = {}
            self.study_errors = (self.study_errors + [f"faixas: {type(exc).__name__}: {exc}"])[-5:]
        live_cal = self.calendar is not None and self.calendar.has_live_week(now)
        if live_cal:
            # com agenda real, saem os horários genéricos ("dados EUA 08:30", "FOMC às quartas")
            clk["events"] = [e for e in clk["events"] if e["key"] not in ("us_data", "us_data_10", "fomc")]
            for v in views:
                if v["impact"] == "High" and -15 <= v["minutes_from_now"] <= 24 * 60:
                    clk["events"].append({"key": "news", "label": v["label"], "assets": v["assets"], "utc": v["utc"],
                                          "minutes_from_now": v["minutes_from_now"], "impact": v["impact"],
                                          "note": " · ".join(i["title_pt"] for i in v["items"][:4])})
            clk["events"].sort(key=lambda e: e["minutes_from_now"])
        account = self._account(now)
        try:
            hmr = self.src.hmr()
        except Exception:
            hmr = []
        hmr_view = []
        for p in hmr:
            w = lm.hmr_window(p, now)
            if w:
                hmr_view.append({**p, "start_utc": w[0], "end_utc": w[1], "active": w[0] <= now < w[1]})
        hmr_view.sort(key=lambda p: p["start_utc"])
        alerts = lm.build_alerts([r for r in rows if "error" not in r], clk, self.thresholds,
                                 account if account and "day" in account else None, hmr, now, news=views, stop_k=self.stop_k,
                                 dxy=dxy_view, flips=list(self._flips.items()))
        alerts = self.stamp_alerts(alerts, now)
        return jsonable({
            "generated_utc": now,
            "demo": self.src.is_demo,
            "source": self.src.name,
            "source_status": self.src.status(),
            "account_info": getattr(self.src, "account", {}),
            "server_offset": {"source": getattr(self.src, "offset_source", None), "hours": (getattr(self.src, "offset_s", 0) or 0) / 3600},
            "missing_symbols": self.missing,
            "clock": clk,
            "rows": rows,
            "account": account,
            "hmr": hmr_view[:10],
            "alerts": alerts,
            "dxy": dxy_view,
            "studies": {"correlation": self._corr, "relations": study.top_relations(self._corr),
                        "calibration": self.calibration_view(),
                        "news": self.news.view() if self.news is not None else None,
                        "surprise": surp.view(self._surprise, [k for k, _ in self.watch]),
                        "forward": self._forward, "errors": self.study_errors},
            "stop_k": self.stop_k,
            "can_save": self.store is not None,
            "calendar": views,
            "actuals_form": self.actuals_form(now),
            "calendar_status": {**(self.calendar.status() if self.calendar is not None else {}), "live": live_cal},
            "thresholds": {**lm.DEFAULT_THRESHOLDS, **self.thresholds},
        })
