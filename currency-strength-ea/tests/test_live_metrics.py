import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import live_metrics as lm

UTC = timezone.utc
NOW = datetime(2026, 12, 9, 14, 0, tzinfo=UTC)


def candles(closes, end=NOW, freq="1min", vols=None):
    idx = pd.date_range(end=end - pd.Timedelta(freq), periods=len(closes), freq=freq, tz=UTC)
    c = np.asarray(closes, dtype=float)
    o = np.concatenate([[c[0]], c[:-1]])
    return pd.DataFrame({"open": o, "high": np.maximum(o, c), "low": np.minimum(o, c), "close": c,
                         "tick_volume": np.ones(len(c)) if vols is None else np.asarray(vols, float)}, index=idx)


def test_pip_size():
    assert lm.pip_size(5, 0.00001) == (pytest.approx(0.0001), "pips")
    assert lm.pip_size(3, 0.001) == (pytest.approx(0.01), "pips")
    assert lm.pip_size(2, 0.01) == (0.01, "pts")
    assert lm.pip_size(2, 0.01, fx=False) == (1.0, "pts")  # índices/ouro/BTC: 1 ponto = 1,00 do preço


def test_preco_de_24h_atras_usa_candle_ja_fechado():
    df = candles(np.arange(1, 1501))  # último candle abre 13:59 e fecha 14:00
    ref = lm.price_at_or_before(df, NOW - timedelta(hours=24))
    # candle fechado em 14:00 de ontem é o que abriu 13:59 de ontem: 1500 - 1440 = 60
    assert ref == 60
    assert lm.pct_change(120.0, 60.0) == pytest.approx(100.0)
    assert lm.pct_change(1.0, None) is None


def test_vwap_pondera_por_volume():
    df = candles([10, 20], vols=[3, 1])
    # típico = (h+l+c)/3: barra1 (10,10,10)=10, barra2 (20,10,20)=16.67
    assert lm.vwap(df) == pytest.approx((10 * 3 + 50 / 3) / 4)


def test_polaridade_e_tempo_desde_o_cruzamento():
    df = candles([1, 1, 1, 3, 3])  # cruzou acima de 2 nos 2 últimos minutos
    pol = lm.polarity(df, 2.0, 3.0, NOW)
    assert pol["side"] == 1 and pol["flip_minutes"] == pytest.approx(2.0)
    pol = lm.polarity(candles([3, 3, 3]), 2.0, 3.0, NOW)
    assert pol["flip_minutes"] is None  # nunca esteve do outro lado


def test_posicao_na_faixa():
    r = lm.range_position(candles([10, 20]), 15.0)
    assert (r["low"], r["high"], r["position"]) == (10, 20, 0.5)


def test_volume_relativo_compara_mesmo_horario():
    idx = pd.date_range(end=NOW - timedelta(minutes=5), periods=12 * 24 * 10, freq="5min", tz=UTC)
    vol = np.where(idx.hour == 13, 100.0, 10.0)
    df = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "tick_volume": vol}, index=idx)
    df.loc[df.index[-3:], "tick_volume"] = 300.0  # últimos 15 min: 3x o normal das 13h
    rv = lm.relative_volume(df, NOW, n_bars=3)
    assert rv["rvol"] == pytest.approx(3.0) and rv["days"] == 9


def test_volume_relativo_sem_historico_devolve_none():
    df = candles([1.0] * 30, freq="5min")
    assert lm.relative_volume(df, NOW)["rvol"] is None


def test_exaustao_percentil_e_z():
    rng = np.random.default_rng(0)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, 3000)))
    h1 = candles(c, freq="1h")
    hist = (h1["close"] / h1["close"].shift(24) - 1).dropna() * 100
    big = float(np.abs(hist).quantile(0.99)) * 1.5
    ex = lm.exhaustion(h1, big)
    assert ex["percentile"] > 99 and ex["z"] > 0
    assert lm.exhaustion(h1, 0.0)["percentile"] == 0
    assert lm.exhaustion(h1.iloc[:100], 1.0)["percentile"] is None


def _ticks(rows):
    return pd.DataFrame(rows, columns=["time_msc", "bid", "ask", "last", "volume_real", "flags"])


def test_fluxo_proxy_conta_ticks_de_mid():
    now_ms = 1_000_000
    mids = [1.0, 1.1, 1.2, 1.1, 1.2, 1.3]
    t = _ticks([(now_ms - 10_000 + i, m - 0.05, m + 0.05, 0.0, 0.0, 6) for i, m in enumerate(mids)])
    f = lm.order_flow(t, now_ms)
    assert f["mode"] == "proxy" and f["delta"] == 3 and f["n"] == 5  # 4 sobe, 1 desce
    assert f["imbalance"] == pytest.approx(0.6)


def test_fluxo_real_usa_agressor_e_lotes_grandes():
    now_ms = 10_000_000
    rows = []
    for i in range(200):  # histórico de 30 min: lote 1
        rows.append((now_ms - 1_700_000 + i, 0, 0, 100, 1.0, lm.TICK_FLAG_BUY | 8))
    rows += [(now_ms - 1000, 0, 0, 100, 1.0, lm.TICK_FLAG_SELL | 8),
             (now_ms - 900, 0, 0, 100, 50.0, lm.TICK_FLAG_BUY | 8),
             (now_ms - 800, 0, 0, 100, 2.0, lm.TICK_FLAG_SELL | 8)]
    f = lm.order_flow(_ticks(rows), now_ms, window_s=300)
    assert f["mode"] == "real"
    assert f["delta"] == pytest.approx(50 - 3) and f["n"] == 3
    assert f["big_buy"] == 1 and f["big_sell"] == 1  # p99 = 1 lote; 2 e 50 estão acima


def test_acerto_minimo_para_empatar():
    assert lm.breakeven_hit_rate(10, 0) == pytest.approx(0.5)
    assert lm.breakeven_hit_rate(10, 2) == pytest.approx(0.6)
    assert lm.breakeven_hit_rate(0, 1) is None


def test_lote_arredonda_para_baixo_e_respeita_minimo():
    # EURUSD: stop 10 pips = 0.0010; tick 0.00001 vale 1 USD/lote -> 100 USD por lote
    r = lm.lot_size(55, 0.0010, 0.00001, 1.0, 0.01, 0.01, 100)
    assert r["risk_per_lot"] == pytest.approx(100) and r["lots"] == pytest.approx(0.55)
    r = lm.lot_size(57.9, 0.0010, 0.00001, 1.0, 0.01, 0.01, 100)
    assert r["lots"] == pytest.approx(0.57)
    r = lm.lot_size(0.5, 0.0010, 0.00001, 1.0, 0.01, 0.01, 100)
    assert r["lots"] is None and r["below_min"]


def test_forca_das_moedas_sinal_pela_convencao_base_cotada():
    s = lm.currency_strength({"EURUSD": 1.0, "USDJPY": 0.5, "EURJPY": None})
    assert s["EUR"]["strength"] == 1.0 and s["EUR"]["pairs"] == 1
    assert s["USD"]["strength"] == pytest.approx((-1.0 + 0.5) / 2)
    assert s["JPY"]["strength"] == -0.5
    assert s["CHF"]["strength"] is None


def test_alertas_de_coluna_isolada_viram_viés_e_nao_repetem_a_tabela():
    # volume, exaustão, VWAP e fluxo já aparecem com cor na tabela: sozinhos não geram alerta
    rows = [{"symbol": "EURUSD", "rvol": 2.5, "exhaustion_pct": 95, "change_24h": 1.2, "vwap_flip_min": 3, "vwap_side": 1,
             "spread_atr": 0.3, "flow_imbalance": -0.5, "flow_n": 100, "flow_mode": "proxy"}]
    clock = {"fx_closed": False, "rollover": False, "events": [{"label": "Abertura NYSE", "note": "x", "minutes_from_now": 5}]}
    al = lm.build_alerts(rows, clock)
    kinds = {a["kind"] for a in al}
    assert {"cost", "clock"} <= kinds and not ({"volume", "exhaustion", "polarity", "level"} & kinds)
    text = " ".join(a["text"].lower() for a in al)
    assert "compre" not in text and "venda agora" not in text
    assert al[0]["level"] == "serious"  # ordenado por gravidade


def test_niveis_do_dia_anterior_overnight_e_faixa_de_abertura():
    # dia anterior: 10:00-11:00; dia atual começa 11:00, pregão abre 12:00
    idx = pd.date_range("2026-12-09 10:00", "2026-12-09 12:55", freq="5min", tz=UTC)
    price = np.concatenate([np.linspace(100, 110, 12), np.linspace(108, 104, 12), [120, 121, 119, 118] + [115] * 8])
    m5 = pd.DataFrame({"open": price, "high": price + 0.5, "low": price - 0.5, "close": price, "tick_volume": 1.0}, index=idx)
    day0 = datetime(2026, 12, 9, 11, 0, tzinfo=UTC)
    now = datetime(2026, 12, 9, 13, 0, tzinfo=UTC)
    kl = lm.key_levels(m5, now, day0, datetime(2026, 12, 9, 10, 0, tzinfo=UTC), datetime(2026, 12, 9, 12, 0, tzinfo=UTC), 15, True, 115.0)
    lv = {l["name"]: l["price"] for l in kl["levels"]}
    assert lv["PDH"] == 110.5 and lv["PDL"] == 99.5 and lv["PDC"] == 110
    assert lv["ONH"] == pytest.approx(108.5) and lv["ONL"] == pytest.approx(103.5)
    assert lv["ORH"] == 121.5 and lv["ORL"] == 118.5  # 3 candles de 5 min a partir das 12:00
    assert kl["day_open"] == 108
    near = lm.nearest_levels(kl["levels"], 115.0, 2.0)
    assert near["above"]["name"] == "ORL" and near["above"]["dist_atr"] == pytest.approx(1.75)
    assert near["below"]["name"] in ("VWAP dia", "PDH")


def test_faixa_de_abertura_so_aparece_depois_de_formada():
    idx = pd.date_range("2026-12-09 11:00", "2026-12-09 12:05", freq="5min", tz=UTC)
    m5 = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "tick_volume": 1.0}, index=idx)
    kl = lm.key_levels(m5, datetime(2026, 12, 9, 12, 10, tzinfo=UTC), datetime(2026, 12, 9, 11, tzinfo=UTC),
                       datetime(2026, 12, 8, 11, tzinfo=UTC), datetime(2026, 12, 9, 12, tzinfo=UTC), 15, True, 1.0)
    assert "ORH" not in {l["name"] for l in kl["levels"]}


def test_estatistica_do_dia_e_limite_de_perda():
    closed = [{"pnl": 20}, {"pnl": -10}, {"pnl": -15}, {"pnl": -12}]
    st = lm.account_day_stats(closed, floating=-5, daily_loss_limit=20, max_trades=4)
    assert st["trades"] == 4 and st["wins"] == 1 and st["losses"] == 3
    assert st["net"] == -17 and st["net_with_floating"] == -22
    assert st["loss_streak"] == 3 and st["max_drawdown"] == -37
    assert st["limit_hit"] and st["max_trades_hit"]
    assert st["payoff"] == pytest.approx(20 / (37 / 3))
    vazio = lm.account_day_stats([], floating=None)
    assert vazio["win_rate"] is None and not vazio["limit_hit"]


def test_alerta_critico_quando_estoura_o_limite():
    acc = {"day": lm.account_day_stats([{"pnl": -60}], 0.0, daily_loss_limit=50)}
    al = lm.build_alerts([], {"events": []}, account=acc)
    assert al[0]["level"] == "critical" and al[0]["kind"] == "account"


def test_periodo_hmr_absoluto_e_semanal():
    now = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)  # quinta
    assert lm.hmr_window({"event_type": "regular", "start_time": "2026-12-10 13:25:00", "end_time": "2026-12-10 13:40:00"}, now) == (
        datetime(2026, 12, 10, 13, 25, tzinfo=UTC), datetime(2026, 12, 10, 13, 40, tzinfo=UTC))
    assert lm.hmr_window({"event_type": "regular", "start_time": "2026-12-09 13:25:00", "end_time": "2026-12-09 13:40:00"}, now) is None
    st, en = lm.hmr_window({"event_type": "periodic", "start_time": "Fri, 13:20:00", "end_time": "Fri, 13:45:00"}, now)
    assert st == datetime(2026, 12, 11, 13, 20, tzinfo=UTC)
    st, en = lm.hmr_window({"event_type": "periodic", "start_time": "Thu, 12:50:00", "end_time": "Thu, 13:10:00"}, now)
    assert st <= now < en
    al = lm.build_alerts([], {"events": []}, hmr=[{"event_type": "periodic", "start_time": "Thu, 12:50:00", "end_time": "Thu, 13:10:00",
                                                    "instruments": ["XAUUSD"], "leverage": "1:200"}], now=now)
    assert al[0]["level"] == "critical" and al[0]["kind"] == "news"
