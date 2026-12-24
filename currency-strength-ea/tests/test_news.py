"""Agenda econômica, estudo de reação a notícias e validação ao vivo."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from src import econ_calendar as ec
from src import forward_check as fc
from src import live_metrics as lm
from src import news_study as ns
from src.live_engine import Engine
from src.live_source import DemoSource
from src.study_store import StudyStore

UTC = timezone.utc
FIX = Path(__file__).parent / "fixtures"


def _releases():
    evs = ec.parse_ff(json.loads((FIX / "ff_week.json").read_text()), datetime(2026, 12, 7, tzinfo=UTC))
    evs += ec.parse_fomc_page((FIX / "fomc_2025_2026.html").read_text())
    return ec.group_releases(evs)


def test_classifica_titulos():
    assert ec.classify("Non-Farm Employment Change") == "payroll"
    assert ec.classify("ADP Non-Farm Employment Change") == "adp"
    assert ec.classify("Core CPI m/m") == "cpi"
    assert ec.classify("PPI m/m") == "ppi"
    assert ec.classify("Unemployment Claims") == "seguro_desemprego"
    assert ec.classify("Federal Funds Rate") == "juros"
    assert ec.classify("FOMC Member Waller Speaks") == "discurso"
    assert ec.classify("Crude Oil Inventories") == "petroleo"
    assert ec.affected_assets("USD", "cpi") == ec.ALL_ASSETS
    assert ec.affected_assets("USD", "petroleo") == ec.OIL_ASSETS
    assert ec.affected_assets("JPY", "cpi") == ("USDJPY", "DXY", "JP225")


def test_fomc_oficial_com_horario_de_verao():
    fed = ec.parse_fomc_page((FIX / "fomc_2025_2026.html").read_text())
    ts = {f["utc"] for f in fed}
    assert datetime(2026, 12, 9, 19, 0, tzinfo=UTC) in ts    # inverno: 14h NY = 19h UTC
    assert datetime(2026, 6, 17, 18, 0, tzinfo=UTC) in ts    # verão: 14h NY = 18h UTC
    assert datetime(2025, 12, 10, 19, 0, tzinfo=UTC) in ts


def test_agrupa_release_e_junta_fomc_das_duas_fontes():
    rels = _releases()
    cpi = [r for r in rels if r["category"] == "cpi" and r["currency"] == "USD"]
    assert len(cpi) == 1 and len(cpi[0]["items"]) >= 2 and cpi[0]["impact"] == "High"
    assert cpi[0]["label"].startswith("EUA · Inflação")
    fomc = [r for r in rels if r["utc"] == datetime(2026, 12, 9, 19, 0, tzinfo=UTC) and r["currency"] == "USD"]
    assert len(fomc) == 1 and fomc[0]["category"] == "fomc"
    titles = [i["title"] for i in fomc[0]["items"]]
    assert titles.count("Federal Funds Rate") == 1         # Fed oficial + ForexFactory = uma vez só
    coletiva = [r for r in rels if r["currency"] == "USD" and r["category"] == "fomc_coletiva"]
    assert coletiva and coletiva[0]["utc"] == datetime(2026, 12, 9, 19, 30, tzinfo=UTC)


def _m5_with_spike(t_event: datetime, days=25, spike=15.0, after_dir=1):
    idx = pd.date_range(t_event - timedelta(days=days), t_event + timedelta(hours=3), freq="5min", tz=UTC)
    rs = np.random.default_rng(7)
    ret = rs.normal(0, 0.02, len(idx))
    i0 = idx.get_loc(pd.Timestamp(t_event))
    ret[i0] = 0.02 * spike * after_dir
    ret[i0 + 1:i0 + 12] += 0.03 * after_dir
    c = pd.Series(100 + np.cumsum(ret), index=idx)
    o = c.shift(1).fillna(c.iloc[0])
    hi = np.maximum(o, c) + 0.005
    lo = np.minimum(o, c) - 0.005
    return pd.DataFrame({"open": o, "high": hi, "low": lo, "close": c, "tick_volume": 10.0})


def test_mede_reacao_no_m5():
    t = datetime(2026, 11, 6, 13, 30, tzinfo=UTC)
    m5 = _m5_with_spike(t)
    m = ns.measure_m5(m5, t)
    assert m["range_ratio_60"] > 2 and m["move_5"] > 2 and m["spike_dir"] == 1
    assert m["follow_hit"] == 1.0 and m["fade_hit"] == 0.0 and m["retrace"] == 0.0
    assert ns.measure_m5(m5, t - timedelta(days=40)) is None        # fora do histórico


def test_detecta_dia_de_dado_e_payroll_provavel():
    t = datetime(2026, 11, 6, 13, 30, tzinfo=UTC)                   # sexta, dia 6, 08:30 NY
    data = {k: _m5_with_spike(t) for k in ("EURUSD", "USDJPY", "XAUUSD", "GBPUSD")}
    rels = ns.detect_us_releases(data, "M5", t - timedelta(days=3), t + timedelta(hours=2))
    assert [r["category"] for r in rels] == ["payroll_provavel"]
    assert ns.detect_us_releases(data, "M5", t - timedelta(days=3), t + timedelta(hours=2), {t.date()}) == []


def test_estudo_grava_uma_vez_e_resume(tmp_path):
    store = StudyStore(str(tmp_path / "s.db"))
    study = ns.NewsStudy(store=store, watch=["EURUSD", "XAUUSD"])
    t = datetime(2026, 11, 6, 13, 30, tzinfo=UTC)
    rel = {"id": "USD:x", "utc": t, "currency": "USD", "category": "payroll", "impact": "High", "label": "EUA · Payroll",
           "assets": ["EURUSD", "XAUUSD", "BTCUSD"]}
    m5 = {"EURUSD": _m5_with_spike(t), "XAUUSD": _m5_with_spike(t, spike=20)}
    now = t + timedelta(hours=2)
    assert study.measure_releases([rel], m5, {}, now) == 2           # BTC fora da lista
    assert study.measure_releases([rel], m5, {}, now) == 0           # não mede de novo
    again = ns.NewsStudy(store=store, watch=["EURUSD", "XAUUSD"])   # outra execução lê do banco
    assert again.measure_releases([rel], m5, {}, now) == 0
    typ = again.typical("payroll", ["EURUSD", "XAUUSD"])
    assert typ["events"] == 1 and typ["top"]["range_ratio"] > 2
    assert again.view()["measured"] == 2


def test_agenda_vira_alerta_com_reacao_tipica():
    news = [{"impact": "High", "minutes_from_now": 12, "label": "EUA · Payroll", "assets": ["EURUSD", "XAUUSD"],
             "typical": {"events": 20, "top_asset": "XAUUSD", "top": {"range_ratio": 4.3, "retrace": 0.6, "n_retrace": 10}}},
            {"impact": "High", "minutes_from_now": -5, "label": "EUA · CPI", "assets": ["EURUSD"], "typical": None},
            {"impact": "Medium", "minutes_from_now": 5, "label": "x", "assets": [], "typical": None}]
    al = lm.build_alerts([], {"events": []}, news=news)
    txt = [a["text"] for a in al if a["kind"] == "news"]
    assert len(txt) == 2 and "4.3× o normal" in txt[0] and "60%" in txt[0] and "pós-notícia" in txt[1]


def test_validacao_ao_vivo_confere_o_resultado(tmp_path):
    store = StudyStore(str(tmp_path / "s.db"))
    idx = pd.date_range("2026-12-01 10:00", periods=30, freq="5min", tz=UTC)
    c = pd.Series(np.r_[np.full(5, 100.0), np.linspace(100, 103, 25)], index=idx)
    m5 = pd.DataFrame({"open": c, "high": c + 0.1, "low": c - 0.1, "close": c})
    hit = {"side": "compra", "p": 0.6, "lo": 0.55, "need": 0.52, "n_eff": 50, "verdict": "favorável", "condition": "x"}
    ts = idx[4].to_pydatetime()
    store.log_hit("XAUUSD", ts, 1, hit, 100.0, 1.0, False)
    store.log_hit("XAUUSD", ts, 1, hit, 100.0, 1.0, False)            # mesmo candle: não duplica
    assert fc.resolve_pending(store, "XAUUSD", m5, ts + timedelta(minutes=30)) == 0   # cedo demais
    assert fc.resolve_pending(store, "XAUUSD", m5, idx[-1].to_pydatetime() + timedelta(minutes=5)) == 1
    s = fc.summary(store.hit_rows())[1]
    assert s["favorável"]["resolved"] == 1 and s["favorável"]["hit"] == 1.0
    assert fc.outcome(m5, ts, "venda", 100.0, 1.0) == 0.0


def test_engine_com_agenda_e_sem_gravar_no_demo():
    cal = ec.EconCalendar(store=None, fetch=False)
    now = DemoSource().now()
    cal._merge([{"id": "ff:USD:x:CPI m/m", "utc": now + timedelta(minutes=20), "currency": "USD", "title": "CPI m/m",
                 "impact": "High", "forecast": "0.2%", "previous": "0.3%", "category": "cpi", "source": "ForexFactory",
                 "fetched_utc": now}])
    eng = Engine(DemoSource(), ["XAUUSD", "EURUSD"], calendar=cal)
    snap = eng.snapshot()
    assert snap["calendar"] and snap["calendar"][0]["label"].startswith("EUA · Inflação")
    r = next(x for x in snap["rows"] if x["key"] == "EURUSD")
    assert r["news"]["block"] and r["news"]["short"] == "CPI"
    assert any(a["kind"] == "news" for a in snap["alerts"])
    assert not any(e["key"] == "us_data" for e in snap["clock"]["events"])   # agenda real substitui o genérico


def test_noticia_antiga_e_medida_quando_chega_historico_mais_longo():
    t = datetime(2025, 6, 18, 18, 0, tzinfo=UTC)
    idx = pd.date_range("2025-01-01", "2026-12-01", freq="1h", tz=UTC)
    rs = np.random.default_rng(3)
    c = pd.Series(100 + np.cumsum(rs.normal(0, 0.1, len(idx))), index=idx)
    h1 = pd.DataFrame({"open": c, "high": c + 0.2, "low": c - 0.2, "close": c})
    h1.loc[pd.Timestamp(t), "high"] += 3
    rel = {"id": "USD:fomc", "utc": t, "currency": "USD", "category": "fomc", "impact": "High", "assets": ["EURUSD"]}
    study = ns.NewsStudy(watch=["EURUSD"])
    now = datetime(2026, 12, 1, tzinfo=UTC)
    short = h1[h1.index >= "2026-09-01"]
    assert study.measure_releases([rel], {}, {"EURUSD": short}, now) == 0     # H1 curto: não cobre
    assert study.measure_releases([rel], {}, {"EURUSD": short}, now) == 0
    assert study.measure_releases([rel], {}, {"EURUSD": h1}, now) == 1        # chegou o histórico longo
    assert study.view()["categories"][0]["all"]["range_ratio"] > 5
