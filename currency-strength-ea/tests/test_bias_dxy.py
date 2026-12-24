"""DXY sintético, quadro do dólar, sessões China/Forex com faixa de pico, viés por coluna e alertas."""

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from src import column_bias as cb
from src import dxy_study
from src import live_clock as clock
from src import live_metrics as lm
from src import public_source as ps
from src.live_assets import DEFAULT_WATCHLIST, profile_for
from src.live_engine import Engine
from src.live_source import DemoSource

UTC = timezone.utc


# --- ativos -------------------------------------------------------------------------------
def test_watchlist_troca_pares_caros_pelo_dxy():
    assert "DXY" in DEFAULT_WATCHLIST
    assert not {"AUDUSD", "USDCAD", "USDCHF"} & set(DEFAULT_WATCHLIST)
    assert profile_for("DXY").asset_class == "índice dólar"


# --- DXY sintético ------------------------------------------------------------------------
PARTS = {"EURUSD": 1.0700, "USDJPY": 152.0, "GBPUSD": 1.2700, "USDCAD": 1.4100, "USDSEK": 10.90, "USDCHF": 0.8900}


def test_dxy_pela_formula_da_ice():
    v = ps.dxy_from(PARTS)
    expect = 50.14348112 * 1.07 ** -0.576 * 152 ** 0.136 * 1.27 ** -0.119 * 1.41 ** 0.091 * 10.9 ** 0.042 * 0.89 ** 0.036
    assert v == pytest.approx(expect) and 95 < v < 115
    assert ps.dxy_from({**PARTS, "USDSEK": None}) is None
    # euro sobe -> DXY cai
    assert ps.dxy_from({**PARTS, "EURUSD": 1.08}) < v


def test_candles_do_dxy_so_onde_todos_os_pares_tem_candle():
    idx = pd.date_range("2026-12-21 10:00", periods=5, freq="5min", tz=UTC)
    frames = {}
    for k, p in PARTS.items():
        a = np.full(5, p)
        frames[k] = pd.DataFrame({"open": a, "high": a * 1.001, "low": a * 0.999, "close": a, "tick_volume": 0.0}, index=idx)
    frames["USDSEK"] = frames["USDSEK"].iloc[1:]
    df = ps.dxy_candles(frames)
    assert len(df) == 4 and (df["high"] >= df[["open", "close"]].max(axis=1)).all()
    assert (df["low"] <= df[["open", "close"]].min(axis=1)).all()
    assert df["close"].iloc[-1] == pytest.approx(ps.dxy_from(PARTS))


def test_fonte_publica_calcula_tick_do_dxy_e_nao_tem_fluxo():
    src = ps.PublicSource(log=lambda *a: None)
    src.keys = ["EURUSD", "DXY"]
    now = datetime.now(UTC)
    for k, p in PARTS.items():
        src._set_tick(k, p, now)
    src._update_dxy()
    t = src.tick("DXY")
    assert (t["bid"] + t["ask"]) / 2 == pytest.approx(ps.dxy_from(PARTS))
    assert src.ticks("DXY").empty
    assert src.loading("DXY")            # sem candles dos pares ainda


# --- relógio --------------------------------------------------------------------------------
def test_sessoes_tem_china_e_forex_24h():
    mon = datetime(2026, 12, 21, 21, 40, tzinfo=UTC)
    st = {s["key"]: s for s in clock.session_status(mon)}
    assert st["forex"]["state"] == "open" and st["forex"]["window_utc"] == ["2026-12-20T22:00:00Z", "2026-12-25T22:00:00Z"]
    assert st["china"]["window_utc"][0] == "2026-12-22T01:30:00Z"       # 09:30 em Xangai
    sat = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    fx = next(s for s in clock.session_status(sat) if s["key"] == "forex")
    assert fx["state"] == "closed" and fx["window_utc"][0] == "2026-12-27T22:00:00Z"


def test_faixa_de_maior_volatilidade_dentro_da_sessao():
    now = datetime(2026, 12, 22, 6, 0, tzinfo=UTC)
    prof = [1.0] * 24
    for h in (13, 14, 15):
        prof[h] = 3.0
    prof[9] = 2.0
    profiles = {"EURUSD": prof, "GBPUSD": prof, "XAUUSD": prof}
    bands = clock.vol_bands(clock.session_status(now), profiles, now)
    lon = bands["london"]
    assert lon["band_utc"] == ["2026-12-22T13:00:00Z", "2026-12-22T16:00:00Z"] and lon["ratio"] > 2
    assert not lon["active"] and lon["minutes_to_start"] == 7 * 60
    fx = bands["forex"]
    assert fx["band_utc"][0] == "2026-12-22T13:00:00Z"
    assert bands["ny_cash"]["assets"] == ["XAUUSD"]   # só usa quem tem perfil
    assert "cme_break" not in bands


# --- viés por coluna --------------------------------------------------------------------------
def _trend_m5(n=3000, slope=0.02, seed=1):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-11-20", periods=n, freq="5min", tz=UTC)
    c = 100 + np.cumsum(rng.normal(slope, 0.3, n))
    return pd.DataFrame({"open": c, "high": c + 0.3, "low": c - 0.3, "close": c, "tick_volume": 1.0}, index=idx)


def test_sinais_das_colunas_olham_so_para_o_passado():
    m5 = _trend_m5()
    f = cb.features(m5, profile_for("XAUUSD").anchor)
    assert set(cb.FEATURES) <= set(f.columns) and f["vwap"].abs().sum() > 0
    f2 = cb.features(m5.iloc[:2000], profile_for("XAUUSD").anchor)
    pd.testing.assert_series_equal(f["vwap"].iloc[:2000], f2["vwap"], check_names=False)


def test_calibracao_segue_ou_inverte_o_sinal_conforme_o_historico():
    idx = pd.date_range("2026-11-20", periods=4000, freq="5min", tz=UTC)
    feats = pd.DataFrame(0.0, index=idx, columns=list(cb.FEATURES))
    feats["vwap"] = 1.0
    feats["spike"] = 1.0
    base = pd.DataFrame({"long": 1.0, "short": 0.0, "bars_long": 4.0, "bars_short": 4.0}, index=idx)
    base_inv = base.assign(long=0.0, short=1.0)
    st = {"A": cb._follow_stats(base, feats), "B": cb._follow_stats(base_inv, feats.assign(spike=0.0))}
    cal = cb.calibrate(st)
    assert cal["A"]["vwap"]["p"] > 0.5
    assert cal["B"]["vwap"]["p"] < 0.5 or cal["B"]["vwap"]["p"] < cal["A"]["vwap"]["p"]
    up = {"key": "A", "vwap_side": 1, "vwap_flip_min": 120}
    v = cb.row_bias(up, {f: {**c, "edge": 0.05} if f == "vwap" else c for f, c in cal["A"].items()})["cols"]["vwap_flip_min"]
    assert v["dir"] == 1 and v["tone"] == "buy" and "ajuda a COMPRA" in v["why"]
    inv = {f: {**c, "p": 0.45, "edge": -0.05} for f, c in cal["A"].items()}
    v = cb.row_bias(up, inv)["cols"]["vwap_flip_min"]
    assert v["dir"] == -1 and "costuma VOLTAR" in v["why"]
    flat = {f: {**c, "p": 0.505, "edge": 0.005} for f, c in cal["A"].items()}
    assert cb.row_bias(up, flat)["cols"]["vwap_flip_min"]["dir"] == 0


def _cal(edge):
    return {f: {"p": 0.5 + edge, "p_raw": 0.5 + edge, "n_eff": 500, "edge": edge} for f in cb.FEATURES}


def test_viés_forte_neutro_e_nao_operar():
    row = {"key": "USTEC", "move_x": 1.2, "vwap_side": 1, "vwap_flip_min": 90, "rvol": 2.0, "mom15": 1, "flow_imbalance": 0.3,
           "flow_mode": "real", "flow_n": 100, "spread_stop": 0.05, "stop_k": 1,
           "hit": {"verdict": "favorável", "side": "compra", "p": 0.6, "need": 0.52}}
    b = cb.row_bias(row, _cal(0.05))
    assert b["label"] == "compra" and b["strong"] and b["nogo"] is None and b["n_against"] == 0
    assert b["cols"]["spread_atr"]["tone"] == "ok"
    caro = cb.row_bias({**row, "spread_stop": 0.4}, _cal(0.05))
    assert caro["nogo"] == "custo alto" and caro["cols"]["spread_atr"]["tone"] == "bad"
    news = cb.row_bias({**row, "news": {"block": True}}, _cal(0.05))
    assert news["nogo"] == "notícia forte" and news["cols"]["hit"]["dir"] == 0
    calmo = cb.row_bias({"key": "USTEC", "move_x": 0.1, "spread_stop": 0.05}, _cal(0.05))
    assert calmo["label"] == "neutro" and calmo["dir"] == 0


def test_dxy_e_referencia_sem_custo_e_empurra_quem_anda_junto():
    b = cb.row_bias({"key": "DXY", "spread_stop": 1.3, "hit": {"verdict": "desfavorável"}}, _cal(0.03))
    assert b["nogo"] is None and b["cols"]["spread_atr"]["tone"] == "none"
    ctx = {"dir": 1, "corr": {"EURUSD": -0.95, "BTCUSD": -0.05}}
    e = cb.row_bias({"key": "EURUSD", "spread_stop": 0.1}, _cal(0.03), ctx)
    assert e["dxy"]["dir"] == -1 and e["sell"] > 0
    assert cb.row_bias({"key": "BTCUSD", "spread_stop": 0.1}, _cal(0.03), ctx)["dxy"] is None


# --- quadro do dólar ---------------------------------------------------------------------------
def test_relacao_com_dxy_mede_correlacao_e_beta():
    idx = pd.date_range("2026-12-10", periods=3000, freq="5min", tz=UTC)
    rng = np.random.default_rng(3)
    d = 100 * np.exp(np.cumsum(rng.normal(0, 0.0005, len(idx))))
    eur = 1.1 * (d / d[0]) ** -1.2
    noise = 50 * np.exp(np.cumsum(rng.normal(0, 0.001, len(idx))))
    rel = dxy_study.relations({"DXY": pd.Series(d, idx), "EURUSD": pd.Series(eur, idx), "BTCUSD": pd.Series(noise, idx)},
                              idx[-1].to_pydatetime())
    assert rel["EURUSD"]["r"] < -0.99 and rel["EURUSD"]["beta"] == pytest.approx(-1.2, abs=0.05)
    assert abs(rel["BTCUSD"]["r"]) < 0.25


def test_leitura_do_dxy_forte_e_quem_segue_ou_vai_contra():
    start = (datetime.now(UTC) - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [{"key": "DXY", "price": 106.5, "change_day": 0.5, "move_x": 1.0, "vwap_side": 1, "mom15": 1, "vwap_flip_min": 200,
             "day_start_utc": start},
            {"key": "EURUSD", "change_day": -0.55}, {"key": "XAUUSD", "change_day": 0.8}, {"key": "BTCUSD", "change_day": 1.0}]
    rel = {"EURUSD": {"r": -0.95, "beta": -1.1, "n": 500}, "XAUUSD": {"r": -0.55, "beta": -0.8, "n": 500},
           "BTCUSD": {"r": 0.05, "beta": 0.1, "n": 500}}
    v = dxy_study.view(rows, rel)
    st = v["state"]
    assert st["dir"] == 1 and st["word"] == "FORTE" and st["confirm"] == 2 and st["window"] == "dia"
    by = {a["key"]: a for a in v["assets"]}
    assert by["EURUSD"]["status"] == "segue" and by["EURUSD"]["push"] == -1
    assert by["XAUUSD"]["status"] == "contra" and by["BTCUSD"]["status"] == "descolado"
    txt = " ".join(v["opinion"])
    assert "Dólar FORTE" in txt and "Pressão de venda" in txt and "EURUSD" in txt and "força própria" in txt


def test_leitura_do_dxy_usa_24h_logo_depois_da_virada_do_dia():
    start = (datetime.now(UTC) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st = dxy_study.state({"key": "DXY", "price": 106.0, "change_day": 0.01, "move_x": 0.02, "change_24h": 0.4,
                          "typical_range": 0.6, "day_start_utc": start})
    assert st["window"] == "24h" and st["dir"] == 1 and "24 h" in st["text"]


# --- alertas ------------------------------------------------------------------------------------
CLK = {"fx_closed": False, "rollover": False, "events": []}


def test_alerta_de_viés_forte_e_de_virada():
    row = {"symbol": "USTEC", "key": "USTEC", "spread_stop": 0.06,
           "bias": {"strong": True, "dir": 1, "label": "compra", "n_for": 3, "n_against": 0, "nogo": None, "dxy": None,
                    "cols": {"change_day": {"dir": 1, "w": 1.0}, "vwap_flip_min": {"dir": 1, "w": 0.5}, "rvol": {"dir": 1, "w": 0.5}}}}
    now = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
    al = lm.build_alerts([row], CLK, now=now)
    b = next(a for a in al if a["kind"] == "bias")
    assert "viés de COMPRA" in b["text"] and "dia de tendência" in b["text"] and b["tone"] == "positive"
    flips = [("XAUUSD", {"from": "venda", "to": "neutro", "at": now - timedelta(minutes=3), "price": 2650.0, "symbol": "XAUUSD"})]
    al = lm.build_alerts([], CLK, now=now, flips=flips)
    f = next(a for a in al if a["kind"] == "bias")
    assert "virou de VENDA para neutro" in f["text"] and "vendido" in f["text"] and f["level"] == "serious"


def test_alerta_do_dxy_e_da_faixa_de_pico():
    now = datetime(2026, 12, 22, 7, 55, tzinfo=UTC)
    dxy = {"state": {"dir": 1, "confirm": 2, "word": "FORTE", "text": "+0.40% no dia", "turning": False},
           "assets": [{"key": "EURUSD", "push": -1, "r": -0.95}, {"key": "USDJPY", "push": 1, "r": 0.6}]}
    clk = {**CLK, "sessions": [{"key": "london", "label": "Londres"}],
           "bands": {"london": {"band_utc": ["2026-12-22T08:00:00Z", "2026-12-22T10:00:00Z"], "ratio": 1.6, "assets": ["EURUSD"],
                                "active": False, "minutes_to_start": 5}}}
    al = lm.build_alerts([], clk, now=now, dxy=dxy)
    d = next(a for a in al if a["kind"] == "dxy")
    assert "Pressão de venda: EURUSD" in d["text"] and "Pressão de compra: USDJPY" in d["text"]
    assert any("faixa mais volátil de Londres" in a["text"] for a in al)


# --- engine ---------------------------------------------------------------------------------------
def test_engine_entrega_viés_dxy_faixas_e_calibracao():
    eng = Engine(DemoSource(), ["XAUUSD", "EURUSD", "GBPUSD", "USDJPY", "DXY", "USTEC"])
    snap = eng.snapshot()
    rows = {r["key"]: r for r in snap["rows"]}
    assert all("bias" in r for r in rows.values() if "error" not in r)
    assert set(rows["XAUUSD"]["bias"]["cols"]) == {"change_day", "exhaustion_pct", "vwap_flip_min", "near_atr", "rvol",
                                                   "flow_imbalance", "move_5m_atr", "spread_atr", "hit"}
    assert snap["dxy"]["state"]["word"] in ("FORTE", "FRACO", "NEUTRO") and snap["dxy"]["assets"]
    assert "bands" in snap["clock"] and snap["studies"]["calibration"]["pool"]
    assert {s["key"] for s in snap["clock"]["sessions"]} >= {"forex", "china", "tokyo", "london", "ny_cash"}


def test_engine_avisa_quando_viés_forte_vira():
    eng = Engine(DemoSource(), ["XAUUSD"])
    now = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
    strong = {"key": "XAUUSD", "symbol": "XAUUSD", "price": 2650.0, "move_x": 1.5, "vwap_side": 1, "vwap_flip_min": 200, "rvol": 2.0,
              "mom15": 1, "spread_stop": 0.05, "hit": {"verdict": "favorável", "side": "compra", "p": 0.6, "need": 0.52}}
    eng._calib = {eng.stop_k: {"XAUUSD": _cal(0.05)}}
    eng._bias([dict(strong)], now)
    assert not eng._flips
    eng._bias([{"key": "XAUUSD", "symbol": "XAUUSD", "price": 2645.0, "spread_stop": 0.05}], now + timedelta(minutes=1))
    assert eng._flips["XAUUSD"]["from"] == "compra" and eng._flips["XAUUSD"]["to"] == "neutro"
    eng._bias([{"key": "XAUUSD", "symbol": "XAUUSD", "price": 2645.0, "spread_stop": 0.05}], now + timedelta(minutes=12))
    assert not eng._flips                       # o aviso de saída some depois de 10 min


def test_cotacao_parada_na_pausa_da_cme_nao_vira_alerta():
    rows = [{"symbol": "USTEC", "key": "USTEC", "asset_class": "índice", "quote_age_s": 600},
            {"symbol": "EURUSD", "key": "EURUSD", "asset_class": "moeda", "quote_age_s": 600}]
    clk = {**CLK, "sessions": [{"key": "cme_break", "state": "open"}]}
    al = lm.build_alerts(rows, clk)
    stale = [a["symbol"] for a in al if "cotação parada" in a["text"]]
    assert stale == ["EURUSD"]


# --- índices da Ásia ---------------------------------------------------------------------------
def test_indices_da_asia_na_lista_com_fonte_e_moeda_do_ponto():
    from src.live_assets import usd_per_quote
    from src.live_engine import session_closed
    from src.live_assets import OPTIONAL_ASSETS
    assert {"JP225", "HK50"} <= set(DEFAULT_WATCHLIST) and "CHINA50" in OPTIONAL_ASSETS
    assert ps.FEEDS["JP225"] == ("mexc", "JP225_USDT") and ps.FEEDS["HK50"] == ("mexc", "HK50_USDT") and ps.FEEDS["US30"][0] == "mexc"
    assert not {"US30", "JP225", "HK50"} & set(ps.FEED_DELAY_S)
    assert ps.FEEDS["CHINA50"][1] == "2823.HK" and ps.SCALE_REF["CHINA50"][0] == "XIN9.FGI"
    assert usd_per_quote("JP225", 61000, {"USDJPY": 152.0}) == pytest.approx(1 / 152)
    assert usd_per_quote("JP225m", 61000) == pytest.approx(1 / 150)          # sem USDJPY ao vivo: reserva
    assert usd_per_quote("HK50", 22000) == pytest.approx(1 / 7.8)
    assert usd_per_quote("CHINA50", 12700) == 1.0 and usd_per_quote("USDJPY", 150) == pytest.approx(1 / 150)
    hk = profile_for("HK50")
    # HK50 (MEXC) segue o dia e a noite de HK: 09:15–03:00. Segunda 03:00 UTC = 11:00 e 10:00 UTC = 18:00: abertos;
    # 20:00 UTC = terça 04:00 em HK: fechado até 09:15 (01:15 UTC)
    assert session_closed(hk, datetime(2026, 12, 21, 3, 0, tzinfo=UTC)) == (False, None)
    assert session_closed(hk, datetime(2026, 12, 21, 10, 0, tzinfo=UTC)) == (False, None)
    assert session_closed(hk, datetime(2026, 12, 21, 18, 30, tzinfo=UTC)) == (False, None)
    assert session_closed(hk, datetime(2026, 12, 21, 20, 0, tzinfo=UTC)) == (True, 5 * 60 + 15)
    # A50 continua só no pregão diurno: 10:00 UTC fechado até terça 09:30 (01:30 UTC)
    assert session_closed(profile_for("CHINA50"), datetime(2026, 12, 21, 10, 0, tzinfo=UTC)) == (True, 15 * 60 + 30)
    # sábado 12:00 UTC: HK50 fechado (a noite de sexta acabou às 03:00 de sábado em HK)
    assert session_closed(hk, datetime(2026, 12, 26, 12, 0, tzinfo=UTC))[0] is True
    # sábado: abre segunda
    assert session_closed(profile_for("CHINA50"), datetime(2026, 12, 26, 12, 0, tzinfo=UTC))[0] is True
    assert session_closed(profile_for("JP225"), datetime(2026, 12, 21, 10, 0, tzinfo=UTC)) == (False, None)


def test_indice_fechado_nao_alerta_e_nao_opera():
    row = {"symbol": "HK50", "key": "HK50", "asset_class": "índice", "quote_age_s": 30000, "market_closed": True, "spread_stop": 0.4}
    assert not [a for a in lm.build_alerts([row], CLK) if "parada" in a["text"]]
    assert cb.row_bias(row, _cal(0.03))["nogo"] == "mercado fechado"


def test_ativo_atrasado_vira_nao_operar_e_nao_alerta():
    from src import column_bias as cb
    from src.live_metrics import build_alerts
    row = {"symbol": "US30", "key": "US30", "asset_class": "índice", "quote_age_s": 620, "feed_delay_s": 600,
           "spread_stop": 0.05, "change_day": 1.5, "vwap_side": 1, "vwap_flip_min": 90}
    b = cb.row_bias(row, None, None)
    assert b["nogo"] and "atrasada" in b["nogo"]
    row["bias"] = dict(b, strong=True, dir=1, cols={}, n_for=3, n_against=0)
    alerts = build_alerts([row], clock={})
    assert not [a for a in alerts if a.get("kind") == "bias"]


def test_brent_em_tempo_real_pela_okx():
    from src import public_source as ps
    assert ps.FEEDS["UKOIL"] == ("okx", "BZ-USDT-SWAP") and "UKOIL" not in ps.FEED_DELAY_S
    assert ps.LONG_FEED["UKOIL"] == "BZ=F"


def test_mexc_candles_do_indice_com_volume_dos_negocios(monkeypatch):
    src = ps.PublicSource(log=lambda *a: None)
    t = [1797800000, 1797800060]
    def fake(path, params=None):
        if "index_price" in path:
            return {"time": t, "open": [1, 2], "high": [2, 3], "low": [0.5, 1.5], "close": [2, 2.5]}
        return {"time": t, "amount": [100.0, 250.0]}
    monkeypatch.setattr(src, "_mexc", fake)
    df = src._mexc_kline("US30_USDT", "M1")
    assert list(df["close"]) == [2, 2.5] and list(df["tick_volume"]) == [100.0, 250.0]
    # cotação: índice parado mantém a hora da última mudança (para o painel saber que parou)
    calls = iter([{"indexPrice": 61000.0, "timestamp": 1797800000000}, {"indexPrice": 61000.0, "timestamp": 1797800100000}])  # /index_price
    src.keys = ["JP225"]
    monkeypatch.setattr(src, "_mexc", lambda path, params=None: next(calls))
    src._poll_mexc(); src._poll_mexc()
    assert src.tick("JP225")["time_utc"].timestamp() == 1797800000
