"""Seletor de stop (1, 2, 3 ATRs) e valor divulgado x projeção."""
import sqlite3
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from src import econ_calendar as ec
from src import forward_check as fc
from src import live_metrics as lm
from src import live_study as study
from src import news_study as ns
from src import surprise_study as sp
from src.live_engine import Engine
from src.live_source import DemoSource
from src.study_store import StudyStore

UTC = timezone.utc
ANCH = ("UTC", (0, 0), (0, 1, 2, 3, 4, 5, 6))


# --- valor divulgado ------------------------------------------------------------------

@pytest.mark.parametrize("txt,like,val", [
    ("0.3%", None, 0.3), ("-0,2%", None, -0.2), ("227K", None, 227000), ("250", "227K", 250000),
    ("1.2M", None, 1.2e6), ("−3.4B", None, -3.4e9), ("52.4", None, 52.4), ("<0.1%", None, 0.1), ("abc", None, None),
    ("", None, None), ("1,234.5", None, 1234.5),
])
def test_le_o_valor_como_a_agenda_escreve(txt, like, val):
    v = sp.parse_value(txt, like)
    assert (v is None and val is None) or v == pytest.approx(val)


def test_surpresa_contra_projecao_ou_anterior():
    assert sp.surprise("0.4%", "0.3%", "0.2%")["sign"] == 1
    assert sp.surprise("0.3", "0.3%", None)["sign"] == 0
    s = sp.surprise("180", "227K", "250K")
    assert s["sign"] == -1 and s["surprise"] == pytest.approx(-47000) and s["basis"] == "projeção"
    s = sp.surprise("4.2%", None, "4.1%")
    assert s["sign"] == 1 and s["basis"] == "anterior"
    assert sp.surprise("x", "1%", None) is None


def _cpi_release(t, rid="USD:a"):
    return {"id": rid, "utc": t, "currency": "USD", "category": "cpi",
            "items": [{"title": "CPI m/m", "title_pt": "CPI m/m", "impact": "High", "forecast": "0.3%", "previous": "0.2%"}]}


def test_estudo_de_direcao_junta_valor_e_reacao():
    t = datetime(2026, 11, 12, 13, 30, tzinfo=UTC)
    actuals, reactions = [], []
    for i, (val, gold, eur) in enumerate([("0.5%", -1.5, -1.0), ("0.4%", -0.8, -0.5), ("0.4%", 0.3, -0.2), ("0.1%", 1.2, 0.9)]):
        rel = _cpi_release(t + timedelta(days=30 * i), f"USD:{i}")
        actuals.append(sp.make_row(rel, "CPI m/m", val))
        reactions += [{"release_id": rel["id"], "asset": "XAUUSD", "move_15": gold, "res": "M5"},
                      {"release_id": rel["id"], "asset": "EURUSD", "move_15": eur, "res": "M5"}]
    st = sp.build(actuals, reactions)
    d = st[("USD", "CPI m/m")]
    assert d["events"] == {1: 3, 0: 0, -1: 1}
    assert d["assets"]["XAUUSD"][1] == {"n": 3, "up": 1, "down": 2, "median": pytest.approx(-0.8)}
    lines = sp.outlook(st, "USD", "CPI m/m", 1, ["XAUUSD", "EURUSD"])
    assert lines[0]["asset"] == "EURUSD" and lines[0]["main"] == "cai"     # 3 de 3 antes do 2 de 3
    assert sp.outlook_text(lines).startswith("EURUSD caiu 3 de 3")
    v = sp.view(st, ["XAUUSD", "EURUSD"])
    assert v[0]["by_sign"]["abaixo"]["text"].startswith("XAUUSD subiu 1 de 1")


def test_engine_grava_valor_e_mostra_na_agenda(tmp_path):
    store = StudyStore(str(tmp_path / "s.db"))
    src = DemoSource()
    now = src.now()
    cal = ec.EconCalendar(store=store, fetch=False)
    t = now - timedelta(minutes=10)
    cal._merge([{"id": "ff:USD:x:CPI m/m", "utc": t, "currency": "USD", "title": "CPI m/m", "impact": "High",
                 "forecast": "0.2%", "previous": "0.3%", "category": "cpi", "source": "ForexFactory", "fetched_utc": now}])
    news = ns.NewsStudy(store=store, watch=["XAUUSD", "EURUSD"])
    eng = Engine(src, ["XAUUSD", "EURUSD"], calendar=cal, news=news, store=store)
    snap = eng.snapshot()
    form = snap["actuals_form"]
    assert form and form[0]["title"] == "CPI m/m" and form[0]["actual"] is None and form[0]["measuring"]
    rid = form[0]["release_id"]
    with pytest.raises(ValueError):
        eng.set_actual(rid, "CPI m/m", "muito")
    assert eng.set_actual(rid, "CPI m/m", "0.4%")["sign"] == 1
    snap = eng.snapshot()
    assert snap["actuals_form"][0]["actual"] == "0.4%" and snap["actuals_form"][0]["sign"] == 1
    assert any("CPI m/m saiu 0.4%, acima da projeção (0.2%)" in a["text"] for a in snap["alerts"] if a["kind"] == "news")
    eng.set_actual(rid, "CPI m/m", "")
    assert eng.snapshot()["actuals_form"][0]["actual"] is None


def test_demo_nao_grava_valor():
    cal = ec.EconCalendar(store=None, fetch=False)
    eng = Engine(DemoSource(), ["XAUUSD"], calendar=cal)
    with pytest.raises(ValueError):
        eng.set_actual("USD:x", "CPI m/m", "0.3%")


# --- stop de k ATRs -----------------------------------------------------------------------

def _walk(n=3000, seed=1):
    idx = pd.date_range("2026-11-01", periods=n, freq="5min", tz=UTC)
    c = pd.Series(100 + np.cumsum(np.random.default_rng(seed).normal(0, 0.1, n)), index=idx)
    return pd.DataFrame({"open": c.shift(1).fillna(100), "high": c + 0.05, "low": c - 0.05, "close": c, "tick_volume": 1.0})


def test_stop_maior_resolve_mais_devagar():
    m5 = _walk()
    b1, b3 = study.build_base(m5, ANCH, k=1), study.build_base(m5, ANCH, k=3)
    assert b3["bars_long"].mean() > 2 * b1["bars_long"].mean()
    assert b3["bars_long"].max() <= study.HORIZONS[3]
    # caminho aleatório: acerto perto de 50% em qualquer tamanho de stop
    for b in (b1, b3):
        assert 0.4 < b["long"].mean() < 0.6


def test_custo_pesa_menos_com_stop_maior():
    assert lm.breakeven_hit_rate(2.0, 0.2) < lm.breakeven_hit_rate(1.0, 0.2)


def test_validacao_por_tamanho_de_stop(tmp_path):
    store = StudyStore(str(tmp_path / "s.db"))
    idx = pd.date_range("2026-12-01 10:00", periods=40, freq="5min", tz=UTC)
    c = pd.Series(np.r_[np.full(5, 100.0), np.linspace(100, 103, 35)], index=idx)
    m5 = pd.DataFrame({"open": c, "high": c + 0.05, "low": c - 0.05, "close": c})
    hit = {"side": "compra", "p": 0.6, "lo": 0.55, "need": 0.52, "n_eff": 50, "verdict": "favorável", "condition": "x"}
    ts = idx[4].to_pydatetime()
    for k in (1, 2):
        store.log_hit("XAUUSD", ts, k, hit, 100.0, 1.0, False)
    end = idx[-1].to_pydatetime() + timedelta(minutes=5)
    assert fc.resolve_pending(store, "XAUUSD", m5, end) == 1                     # k=2 ainda no prazo (3 h)
    assert fc.resolve_pending(store, "XAUUSD", m5, end + timedelta(hours=3)) == 1
    s = fc.summary(store.hit_rows())
    assert s[1]["favorável"]["hit"] == 1.0
    assert s[2]["favorável"]["resolved"] == 1 and s[2]["favorável"]["hit"] == 1.0
    assert fc.outcome(m5, ts, "compra", 100.0, 1.2, k=3) is None                 # 3,6 de alvo não chegou no prazo


def test_banco_antigo_migra_validacao_e_reacoes(tmp_path):
    db = str(tmp_path / "old.db")
    con = sqlite3.connect(db)
    con.executescript("""
    CREATE TABLE hit_forward (asset TEXT, ts_utc TEXT, side TEXT, p REAL, lo REAL, need REAL, n_eff REAL, verdict TEXT,
        condition TEXT, entry REAL, atr REAL, outcome REAL, resolved_utc TEXT, near_news INTEGER DEFAULT 0, PRIMARY KEY (asset, ts_utc));
    INSERT INTO hit_forward VALUES ('XAUUSD','2026-12-01T10:00:00Z','compra',0.6,0.5,0.52,50,'favorável','x',100,1,1,'2026-12-01T11:10:00Z',0);
    CREATE TABLE news_reactions (release_id TEXT, asset TEXT, utc TEXT, category TEXT, currency TEXT, label TEXT, origin TEXT, res TEXT,
        move_5 REAL, move_15 REAL, move_60 REAL, range_5 REAL, range_15 REAL, range_60 REAL, range_ratio_60 REAL, spike_dir INTEGER,
        follow_hit REAL, fade_hit REAL, retrace REAL, measured_utc TEXT, PRIMARY KEY (release_id, asset));
    INSERT INTO news_reactions (release_id, asset, utc, category, res) VALUES ('USD:a','XAUUSD','2026-11-12T13:30:00Z','cpi','M5');
    """)
    con.commit()
    con.close()
    store = StudyStore(db)
    StudyStore(db)                                   # abrir de novo não duplica
    rows = store.hit_rows()
    assert len(rows) == 1 and rows[0]["k"] == 1
    assert store.measured_ids()[("USD:a", "XAUUSD")] == "M5-"     # será refeita no M5 se ainda houver dado


def test_reacao_mede_recuo_e_stop_tipico():
    idx = pd.date_range("2026-11-02", periods=24 * 12 * 25, freq="5min", tz=UTC)
    rs = np.random.default_rng(5)
    c = pd.Series(100 + np.cumsum(rs.normal(0, 0.05, len(idx))), index=idx)
    m5 = pd.DataFrame({"open": c.shift(1).fillna(100), "high": c + 0.05, "low": c - 0.05, "close": c})
    t = datetime(2026, 11, 25, 13, 30, tzinfo=UTC)
    m5.loc[pd.Timestamp(t), "low"] -= 2.0          # despenca no candle da notícia
    m = ns.measure_m5(m5, t)
    assert m["dn_15"] > 5 and m["up_15"] < m["dn_15"]
    agg = ns._agg([{**m, "res": "M5"}] * 3)
    assert agg["n_stop"] == 3 and agg["stop_typ"] is not None
    assert agg["p_stop"][1] >= agg["p_stop"][3]


def test_alerta_de_noticia_traz_stop_que_aguenta():
    now = datetime(2026, 12, 10, 13, 20, tzinfo=UTC)
    top = {"range_ratio": 3.5, "retrace": None, "n_retrace": 0, "stop_typ": 4.2, "n_stop": 6, "p_stop": {1: 0.9, 2: 0.7, 3: 0.55}}
    v = {"impact": "High", "minutes_from_now": 10, "assets": ["XAUUSD"], "label": "EUA · CPI",
         "typical": {"top_asset": "XAUUSD", "top": top, "events": 6},
         "items": [{"title_pt": "CPI m/m", "if_above": "XAUUSD caiu 2 de 2", "if_below": ""}]}
    al = lm.build_alerts([], {"events": []}, now=now, news=[v], stop_k=2)
    txt = next(a["text"] for a in al if a["kind"] == "news")
    assert "≥ 4.2 ATR" in txt and "2× seria tocado em 70%" in txt and "XAUUSD caiu 2 de 2" in txt


def test_seletor_de_stop_muda_coluna_e_persiste(tmp_path):
    store = StudyStore(str(tmp_path / "s.db"))
    eng = Engine(DemoSource(), ["XAUUSD", "EURUSD"], store=store)
    snap = eng.snapshot()
    assert snap["stop_k"] == 1
    eng.set_stop_k(3)
    snap = eng.snapshot()
    r = next(x for x in snap["rows"] if x["key"] == "EURUSD")
    assert snap["stop_k"] == 3 and r["stop_k"] == 3
    assert r["stop_pips"] == pytest.approx(3 * r["atr_m5_pips"])
    assert r["need_by_k"]["3"] < r["need_by_k"]["1"]
    if r["hit"]:
        assert r["hit"]["k"] == 3 and r["hit"]["need"] == r["need_by_k"]["3"]
    assert Engine(DemoSource(), ["XAUUSD"], store=store).stop_k == 3          # lembra depois de reabrir
    with pytest.raises(ValueError):
        eng.set_stop_k(5)


def test_noticia_antiga_ganha_m5_pela_janela_e_guarda_ratio_do_h1(tmp_path):
    store = StudyStore(str(tmp_path / "s.db"))
    news = ns.NewsStudy(store=store, watch=["XAUUSD", "EURUSD"])
    t = datetime(2025, 6, 18, 18, 0, tzinfo=UTC)
    rel = {"id": "USD:fomc", "utc": t, "currency": "USD", "category": "fomc", "impact": "High", "label": "FOMC",
           "assets": ["XAUUSD", "EURUSD"]}
    store.save_reaction(rel, "XAUUSD", "agenda", "H1", {"range_ratio_60": 5.5, "spike_dir": 1})
    news._done[("USD:fomc", "XAUUSD")] = "H1"
    calls = []

    def window(asset, when):
        calls.append(asset)
        if asset != "XAUUSD":
            return None                                        # sem M5 antigo (Yahoo)
        idx = pd.date_range(when - timedelta(hours=7), when + timedelta(minutes=55), freq="5min", tz=UTC)
        c = pd.Series(2300.0, index=idx)
        df = pd.DataFrame({"open": c, "high": c + 1, "low": c - 1, "close": c, "tick_volume": 1.0})
        df.loc[pd.Timestamp(when), "high"] += 12
        return df

    assert news.upgrade_windows([rel], window, datetime(2026, 12, 1, tzinfo=UTC)) == 1
    row = next(r for r in store.reactions() if r["asset"] == "XAUUSD")
    assert row["res"] == "M5" and row["range_ratio_60"] == 5.5 and row["up_15"] > 5
    assert news.upgrade_windows([rel], window, datetime(2026, 12, 1, tzinfo=UTC)) == 0   # não refaz
    assert calls.count("EURUSD") == 2                     # uma consulta por rodada, não uma por notícia


def test_alerta_guarda_hora_em_que_surgiu_e_some_quando_deixa_de_valer():
    eng = Engine.__new__(Engine)
    eng._alert_since = {}
    t0 = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
    a = lambda txt: {"level": "warning", "symbol": "XAUUSD", "kind": "volume", "text": txt, "tone": "neutral"}
    out = eng.stamp_alerts([a("volume 2.1× o normal")], t0)
    assert out[0]["since_utc"] == t0 and out[0]["age_min"] == 0
    out = eng.stamp_alerts([a("volume 2.6× o normal")], t0 + timedelta(minutes=4))   # mesmo alerta, número mudou
    assert out[0]["since_utc"] == t0 and out[0]["age_min"] == 4
    eng.stamp_alerts([], t0 + timedelta(minutes=5))                                     # deixou de valer
    out = eng.stamp_alerts([a("volume 2.2× o normal")], t0 + timedelta(minutes=9))
    assert out[0]["since_utc"] == t0 + timedelta(minutes=9)                             # voltou: hora nova
