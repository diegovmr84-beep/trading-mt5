"""Estudos: acerto histórico 1:1, força do dia e correlações."""
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from src import live_metrics as lm
from src import live_study as study
from src.live_engine import Engine
from src.live_source import DemoSource

UTC = timezone.utc
ANCH = ("UTC", (0, 0), (0, 1, 2, 3, 4, 5, 6))


def _m5(close, start="2026-10-01"):
    idx = pd.date_range(start, periods=len(close), freq="5min", tz=UTC)
    c = pd.Series(close, index=idx)
    rng = np.abs(np.diff(np.r_[c.iloc[0], c.values])) + 0.05
    return pd.DataFrame({"open": c.shift(1).fillna(c.iloc[0]), "high": c + rng / 2, "low": c - rng / 2, "close": c,
                         "tick_volume": 100.0}, index=idx)


def test_passeio_aleatorio_fica_perto_de_50_e_inconclusivo():
    rs = np.random.default_rng(1)
    m5 = _m5(100 + np.cumsum(rs.normal(0, 0.1, 12000)))
    base = study.build_base(m5, ANCH)
    h = study.hit_rate(base, 1, 1, 2, need=0.55)
    assert h is not None and 0.4 < h["p"] < 0.6
    assert h["verdict"] in ("inconclusivo", "desfavorável")
    assert h["lo"] <= h["p"] <= h["hi"] and h["n_eff"] <= h["n"]


def test_tendencia_forte_vira_favoravel_para_compra():
    rs = np.random.default_rng(2)
    m5 = _m5(100 + np.cumsum(rs.normal(0.04, 0.1, 12000)))
    base = study.build_base(m5, ANCH)
    h = study.hit_rate(base, 1, 1, 2, need=0.52)
    assert h["side"] == "compra" and h["verdict"] == "favorável"


def test_buraco_nos_dados_nao_conta_como_trade():
    rs = np.random.default_rng(3)
    m5 = _m5(100 + np.cumsum(rs.normal(0, 0.1, 3000)))
    gap = m5.iloc[:1500]
    later = m5.iloc[1500:].copy()
    later.index = later.index + pd.Timedelta(days=3)
    base = study.build_base(pd.concat([gap, later]), ANCH)
    assert np.isnan(base.loc[gap.index[-1], "long"]) and np.isnan(base.loc[gap.index[-1], "short"])
    before = base[base.index <= gap.index[-1]].dropna(subset=["bars_long"])
    ends = before.index + pd.to_timedelta(before["bars_long"] * 5, unit="min")
    assert (ends <= gap.index[-1]).all()  # nenhum resultado usa candles depois do buraco


def test_wilson_e_forca_do_dia():
    lo, hi = study.wilson(0.6, 100)
    assert lo < 0.6 < hi and hi - lo < 0.2
    d = study.day_strength(110, 100, 112, 99, 10)
    assert d["move_x"] == 1.0 and abs(d["range_used"] - 1.3) < 1e-9
    assert study.day_strength(None, 100, 1, 1, 10)["move_x"] is None


def test_correlacao_e_relacoes():
    idx = pd.date_range("2026-12-01", periods=3000, freq="5min", tz=UTC)
    rs = np.random.default_rng(4)
    a = pd.Series(100 + np.cumsum(rs.normal(0, 0.1, 3000)), index=idx)
    b = 200 - a
    c = pd.Series(100 + np.cumsum(rs.normal(0, 0.1, 3000)), index=idx)
    corr = study.correlations({"A": a, "B": b, "C": c}, idx[-1].to_pydatetime())
    m = dict(zip(corr["keys"], corr["matrix"]))
    assert m["A"][1] < -0.95 and abs(m["A"][2]) < 0.3
    rel = study.top_relations(corr)
    assert rel[0]["a"] == "A" and rel[0]["b"] == "B" and rel[0]["corr"] < 0


def test_alertas_tem_tom_e_alerta_de_estudo():
    rows = [{"symbol": "XAUUSD", "vwap_flip_min": 3, "vwap_side": -1, "flow_imbalance": 0.6, "flow_n": 100,
             "move_x": 1.2, "hit": {"verdict": "favorável", "side": "compra", "p": 0.62, "need": 0.55,
                                     "n_eff": 80, "condition": "acima do VWAP"}}]
    al = lm.build_alerts(rows, {"fx_closed": False, "rollover": False, "events": []})
    tones = {a["kind"]: a["tone"] for a in al}
    assert tones["study"] == "positive" and tones["strength"] == "positive"
    assert tones["polarity"] == "negative" and tones["flow"] == "positive"
    assert all(a["tone"] in ("positive", "negative", "neutral") for a in al)


def test_engine_entrega_acerto_forca_e_estudos():
    snap = Engine(DemoSource(), ["XAUUSD", "EURUSD", "BTCUSD"]).snapshot()
    r = next(x for x in snap["rows"] if x["key"] == "XAUUSD")
    assert "hit" in r and "move_x" in r and "range_used" in r
    if r["hit"]:
        assert r["hit"]["verdict"] in ("favorável", "desfavorável", "inconclusivo")
    assert set(snap["studies"]["correlation"]["keys"]) <= {"XAUUSD", "EURUSD", "BTCUSD"}
    assert isinstance(snap["studies"]["relations"], list)
