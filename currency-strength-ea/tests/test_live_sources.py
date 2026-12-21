import numpy as np
import time
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import crypto_flow as cf
from src.live_assets import PROFILES, resolve_symbol
from src.live_engine import day_bounds

UTC = timezone.utc


def test_resolve_nomes_da_exness_com_e_sem_sufixo():
    disponiveis = ["USTECm", "US30m", "US500m", "JP225m", "XAUUSDm", "BTCUSDm", "USOILm", "UKOILm", "EURUSDm"]
    assert resolve_symbol("USTEC", disponiveis) == "USTECm"
    assert resolve_symbol("UKOIL", ["UKOIL", "XBRUSD"]) == "UKOIL"
    assert resolve_symbol("USTEC", ["NAS100"]) == "NAS100"
    assert resolve_symbol("JP225", ["US30"]) is None


def test_dia_dos_indices_comeca_18h_ny_e_pregao_abre_930():
    seg = datetime(2026, 12, 14, 16, 0, tzinfo=UTC)  # segunda 11:00 NY
    start, prev, cash = day_bounds(PROFILES["USTEC"], seg)
    assert start == datetime(2026, 12, 13, 23, 0, tzinfo=UTC)
    assert prev == datetime(2026, 12, 10, 23, 0, tzinfo=UTC)  # dia de sexta começou quinta 18h
    assert cash == datetime(2026, 12, 14, 14, 30, tzinfo=UTC)


def test_dia_do_jp225_comeca_na_sessao_noturna_de_osaka():
    now = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)  # quinta 12:00 em Tóquio
    start, _, cash = day_bounds(PROFILES["JP225"], now)
    assert start == datetime(2026, 12, 9, 8, 0, tzinfo=UTC)   # quarta 17:00 JST
    assert cash == datetime(2026, 12, 10, 0, 0, tzinfo=UTC)   # quinta 09:00 JST


def test_btc_dia_utc_e_faixa_de_abertura_em_ny():
    now = datetime(2026, 12, 12, 20, 0, tzinfo=UTC)  # sábado
    start, prev, cash = day_bounds(PROFILES["BTCUSD"], now)
    assert start == datetime(2026, 12, 12, 0, 0, tzinfo=UTC) and prev == datetime(2026, 12, 11, 0, 0, tzinfo=UTC)
    assert cash == datetime(2026, 12, 12, 14, 30, tzinfo=UTC)


def test_fluxo_okx_por_valor_e_baleias():
    now = 1_000_000
    trades = [(now - 10_000, "buy", 300_000.0), (now - 9_000, "sell", 50_000.0), (now - 8_000, "sell", 150_000.0), (now - 400_000, "buy", 1e6)]
    f = cf.flow_from_trades(trades, now, 300, big_threshold=100_000)
    assert f["delta_usd"] == 100_000 and f["n"] == 3
    assert f["imbalance"] == pytest.approx(100_000 / 500_000)
    assert (f["big_buy"], f["big_sell"]) == (1, 1)


def test_livro_so_conta_perto_do_preco():
    bids = [["99.9", "5"], ["90", "100"]]
    asks = [["100.1", "1"], ["120", "100"]]
    assert cf.book_imbalance(bids, asks, 100.0) == pytest.approx((5 - 1) / 6)


def test_volume_relativo_em_dolar_mesmo_horario():
    day = 86_400_000
    c = [(t * day, 100.0) for t in range(0, 6)] + [(6 * day, 300.0)]
    r = cf.rvol_by_slot(c)
    assert r["rvol"] == pytest.approx(3.0) and r["days"] == 6
    assert cf.rvol_by_slot(c[-3:])["rvol"] is None


def test_assinatura_exness_confere_com_a_chave_publica():
    pytest.importorskip("cryptography")
    import base64
    import json

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    from src.exness_api import EMPTY_BODY_HASH, Signer, body_hash, load_private_key

    assert body_hash(b"") == EMPTY_BODY_HASH  # valor publicado na documentação
    k = Ed25519PrivateKey.generate()
    seed = k.private_bytes_raw() if hasattr(k, "private_bytes_raw") else None
    pub = k.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    hexkey = (seed + pub).hex()
    key = load_private_key(hexkey)
    h = Signer("exnsk-teste", key).headers("GET", "/v1/trading/access-point?account_id=123", ts_ms=1773656070123)
    pad = lambda s: s + "=" * (-len(s) % 4)
    data = base64.urlsafe_b64decode(pad(h["EXN-DATA"]))
    payload = json.loads(data)
    assert payload == {"api_key": "exnsk-teste", "idempotency_key": "", "timestamp": 1773656070123, "sign_version": 1,
                       "method": "GET", "path": "/v1/trading/access-point?account_id=123", "body_hash": EMPTY_BODY_HASH}
    assert h["EXN-TIMESTAMP"] == "1773656070123" and h["EXN-IDEMPOTENCY-KEY"] == "" and "=" not in h["EXN-SIGN"]
    k.public_key().verify(base64.urlsafe_b64decode(pad(h["EXN-SIGN"])), data)  # levanta exceção se inválida
    with pytest.raises(ValueError):
        load_private_key((seed + bytes(32)).hex())  # metade pública não bate


class FakeExness:
    """Responde no formato do contrato oficial (trading.public.yaml)."""

    def __init__(self):
        self.calls = []  # instantes, como no cliente real
        self.log = []
        self.now = datetime.now(UTC).replace(second=0, microsecond=0)

    def account(self):
        return {"account_id": "123", "create_date": "2024-01-01", "settings": {"currency": "USD", "leverage": "1:500"}}

    def limits(self):
        return {"limits": {"rest": {"methods": [{"api_operation_id": "getCandleHistory", "limits": {"max_candles_per_request": 500}}]}}}

    def instruments(self):
        return ["XAUUSDm", "BTCUSDm", "USOILm", "UKOILm", "EURUSDm"]

    def conditions(self, inst):
        return {"instrument": inst, "description": "Gold", "point_digits": 3, "contract_size": "100", "volume_min": "0.01", "volume_step": "0.01", "volume_max": "200"}

    def candles(self, inst, tf, frm, count=None, to=None, price_type="bid"):
        from datetime import timedelta
        self.log.append((tf, count))
        step = {"M1": 60, "M5": 300, "H1": 3600, "S5": 5}[tf]
        n = abs(count or 1)
        if count and count < 0:
            end = frm.replace(second=0, microsecond=0)
            times = [end - timedelta(seconds=step * (n - i)) for i in range(n)]
        else:
            times = [frm + timedelta(seconds=step * i) for i in range(min(n, 3))]
        if price_type == "both":
            return [{"time": t.isoformat(), "bid": {"close": 2650.0}, "ask": {"close": 2650.2}} for t in times]
        return [{"time": t.isoformat(), "open": 2650.0, "high": 2651.0, "low": 2649.0, "close": 2650.5, "volume": 10} for t in times]

    def snapshot(self):
        return {"orders": [], "positions": [{"position_id": "9", "direction": "buy", "instrument": "XAUUSDm", "volume": "0.10", "open_price": "2649.00",
                                             "state": "open", "create_time": "2026-12-10T10:00:00+00:00", "commission": "-0.70", "swap": "0"}],
                "account_state": {"balance": "1000.00", "equity": "1012.00", "used_margin": "53.00"}}

    def deals(self, frm, to=None):
        t = datetime.now(UTC).isoformat()
        return [{"event_time": t, "deal": {"deal_id": "1", "position_id": "5", "type": "open", "instrument": "XAUUSDm", "create_time": t, "commission": "-0.70", "profit": {"amount": "0"}}},
                {"event_time": t, "deal": {"deal_id": "2", "position_id": "5", "type": "close", "instrument": "XAUUSDm", "create_time": t, "commission": "-0.70", "profit": {"amount": "25.40"}}},
                {"event_time": t, "deal": {"deal_id": "3", "type": "balance", "create_time": t, "profit": {"amount": "500"}}}]


def test_fonte_exness_monta_snapshot_com_o_contrato_oficial():
    from src.live_engine import Engine
    from src.live_source import ExnessSource

    src = ExnessSource(FakeExness())
    src.resolve = lambda keys, suffix="": {k: resolve_symbol(k, src.client.instruments()) for k in keys}  # sem WebSocket no teste
    eng = Engine(src, ["XAUUSD", "USTEC"])
    assert eng.missing == ["USTEC"]  # API não cobre índices
    snap = eng.snapshot()
    row = snap["rows"][0]
    assert row["key"] == "XAUUSD" and "error" not in row
    assert row["bid"] == 2650.0 and row["ask"] == 2650.2 and row["unit"] == "pts"
    assert src.max_candles == 500 and all(abs(c or 0) <= 500 for _, c in src.client.log)
    acc = snap["account"]
    assert acc["state"]["floating"] == pytest.approx(12.0)
    assert acc["day"]["trades"] == 1 and acc["day"]["net"] == pytest.approx(25.40 - 1.40)  # comissão de entrada e saída
    assert acc["positions"][0]["profit"] == pytest.approx((2650.0 - 2649.0) * 0.10 * 100 - 0.70)


# --- metais, cripto e moedas (fonte padrão: Trader API, sem índices) ----------------

def test_watchlist_padrao_com_indices_dos_eua_e_moedas():
    from src.live_assets import DEFAULT_WATCHLIST
    assert {"USTEC", "US500", "XAGUSD", "ETHUSD", "UKOIL", "DXY"} <= set(DEFAULT_WATCHLIST)
    # fora do padrão: pares (só alimentam o DXY) e índices atrasados na fonte pública
    assert not {"EURUSD", "GBPUSD", "USDJPY", "US30", "JP225", "HK50", "CHINA50"} & set(DEFAULT_WATCHLIST)


def test_moedas_usam_dia_fx_e_pips():
    from src.live_assets import profile_for
    from src import live_metrics as lm
    p = profile_for("EURUSD")
    assert p.asset_class == "moeda" and p.anchor[1] == (17, 0)
    assert profile_for("EURGBP").asset_class == "moeda"  # par fora da lista
    assert lm.pip_size(5, 0.00001, fx=True) == (0.0001, "pips")


def test_conversao_da_moeda_cotada_para_usd():
    from src.live_assets import usd_per_quote
    assert usd_per_quote("USDJPYm", 150.0) == 1 / 150.0
    assert usd_per_quote("EURUSDm", 1.08) == 1.0
    assert usd_per_quote("XAUUSDm", 2600.0) == 1.0


def test_okx_um_coletor_por_cripto():
    from src.crypto_flow import okx_flows_for
    f = okx_flows_for(["XAUUSD", "BTCUSD", "ETHUSD", "EURUSD"])
    assert set(f) == {"BTCUSD", "ETHUSD", "XAUUSD"}
    assert f["XAUUSD"].inst == "XAU-USDT-SWAP" and not f["XAUUSD"].stats and f["BTCUSD"].stats
    assert f["ETHUSD"].inst == "ETH-USDT-SWAP" and f["ETHUSD"].ct_val == 0.1
    assert f["BTCUSD"].ct_val == 0.01


def test_engine_aplica_fluxo_real_no_eth():
    from src.live_source import DemoSource
    from src.live_engine import Engine

    class FakeFlow:
        def snapshot(self):
            return {"source": "OKX perp ETH", "flow_imbalance": 0.4, "flow_imbalance_1m": 0.1, "flow_delta": 1e6, "flow_n": 50,
                    "big_buy": 2, "big_sell": 0, "big_threshold": 5e4, "big_buy_usd": 2e5, "big_sell_usd": 0.0,
                    "cvd_30m": [0.0] * 30, "derivatives": {}, "status": "ok", "errors": [], "missed_trades": 0,
                    "rvol": 1.7, "vol_15m_usd": 3e7}

    e = Engine(DemoSource(), ["ETHUSD", "USDJPY"], crypto_flow={"ETHUSD": FakeFlow()})
    rows = {r["key"]: r for r in e.snapshot()["rows"]}
    assert rows["ETHUSD"]["flow_mode"] == "real" and rows["ETHUSD"]["rvol_kind"] == "real"
    assert rows["USDJPY"]["unit"] == "pips"
    # valor do tick do USDJPY convertido de JPY para USD
    lot = rows["USDJPY"]["lot"]
    assert abs(lot["tick_value"] - 100000 * 0.001 / rows["USDJPY"]["price"]) < 1e-6


def test_eventos_de_moedas_filtrados():
    from datetime import datetime, timezone
    from src import live_clock as lc
    now = datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)  # quarta
    keys = {e["key"] for e in lc.upcoming_events(now, ["EURUSD"])}
    assert {"frankfurt_open", "london_open", "ny_cut", "wm_fix"} <= keys
    assert "eia" not in keys and "tokyo_fix" not in keys



# --- fonte pública (OKX + Yahoo), sem rede ------------------------------------------

def test_spreads_em_pips_e_preco():
    from src.public_source import parse_spreads
    sp = parse_spreads("EURUSD=0.9, USDJPY=1.2, XAUUSD=0.25, lixo")
    assert abs(sp["EURUSD"] - 0.00009) < 1e-12 and abs(sp["USDJPY"] - 0.012) < 1e-12 and sp["XAUUSD"] == 0.25


def _fake_public():
    import pandas as pd
    from datetime import datetime, timezone, timedelta
    from src.public_source import PublicSource

    src = PublicSource(log=lambda *a: None)
    src.keys = ["XAUUSD", "EURUSD"]
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    for k, p0 in (("XAUUSD", 3700.0), ("EURUSD", 1.08)):
        for tf, step, n in (("M1", 1, 1600), ("M5", 5, 2400), ("H1", 60, 2000)):
            idx = pd.date_range(end=now - timedelta(minutes=step), periods=n, freq=f"{step}min", tz=timezone.utc)
            c = p0 * (1 + 0.0001 * np.sin(np.arange(n) / 7))
            src.cache[(k, tf)] = pd.DataFrame({"open": c, "high": c * 1.0002, "low": c * 0.9998, "close": c, "tick_volume": 100.0}, index=idx)
            src.fetched_at[(k, tf)] = time.monotonic()
        src._set_tick(k, p0, datetime.now(timezone.utc))
    return src


def test_fonte_publica_monta_linhas_com_spread_estimado():
    from src.live_engine import Engine

    src = _fake_public()
    src.resolve = lambda keys, suffix="": {k: (k if k in src.keys else None) for k in keys}  # sem threads de rede
    e = Engine(src, ["XAUUSD", "EURUSD", "USTEC"])
    snap = e.snapshot()
    rows = {r["key"]: r for r in snap["rows"]}
    assert e.missing == ["USTEC"]
    assert rows["XAUUSD"]["spread_estimated"] and abs(rows["XAUUSD"]["spread"] - 0.20) < 1e-9
    assert rows["EURUSD"]["unit"] == "pips" and abs(rows["EURUSD"]["spread_pips"] - 1.0) < 1e-6
    assert snap["account"] is None


def test_m1_ganha_minutos_novos_pelos_ticks():
    from datetime import datetime, timezone, timedelta

    src = _fake_public()
    m1 = src.cache[("EURUSD", "M1")]
    last = m1.index[-1]
    for sec, px in ((65, 1.0810), (70, 1.0815), (130, 1.0805)):
        src._set_tick("EURUSD", px, (last + timedelta(seconds=sec)).to_pydatetime())
    out = src.rates("EURUSD", "M1")
    assert len(out) >= len(m1) + 2
    assert abs(out["close"].iloc[-1] - 1.0805) < 1e-9


def test_fonte_publica_carregando_sem_cache():
    from src.public_source import PublicSource
    src = PublicSource(log=lambda *a: None)
    assert src.rates("XAUUSD", "M1").empty and src.loading("XAUUSD")


def test_yahoo_candle_em_andamento_alinhado():
    from src.public_source import _yahoo_to_df
    res = {"timestamp": [1796943300, 1796943600, 1796943741],  # 22:55, 23:00 e 23:02:21 (em andamento)
           "indicators": {"quote": [{"open": [1.0, 1.1, 1.12], "high": [1.2, 1.15, 1.13], "low": [0.9, 1.05, 1.11],
                                     "close": [1.1, 1.12, 1.125], "volume": [0, 0, 0]}]}}
    df = _yahoo_to_df(res, "5min")
    assert len(df) == 2 and df.index[-1].minute == 0 and df.index[-1].second == 0
    assert df["close"].iloc[-1] == 1.125 and df["high"].iloc[-1] == 1.15


def test_indices_horario_da_cme_e_escala_do_etf():
    import pandas as pd
    from src.public_source import PublicSource, cme_open

    idx = pd.DatetimeIndex(pd.to_datetime([
        "2026-12-16 15:00", "2026-12-16 22:30",   # quarta: aberto; 17:30 de NY = pausa diária
        "2026-12-18 22:30", "2026-12-19 15:00",   # sexta depois das 17:00 de NY e sábado: fechado
        "2026-12-20 22:00", "2026-12-20 23:30",   # domingo 17:00 fechado; 18:30 de NY aberto
        "2026-07-15 21:30",                       # verão: 17:30 de NY = pausa
    ], utc=True))
    assert list(cme_open(idx)) == [True, False, False, False, False, True, False]
    src = PublicSource.__new__(PublicSource)
    src.scale = {"USTEC": (41.0, 1e18, "teste")}
    df = pd.DataFrame({"open": 600.0, "high": 601.0, "low": 599.0, "close": 600.5, "tick_volume": 5.0}, index=idx)
    out = src._index_df("USTEC", df)
    assert len(out) == 2 and out["close"].iloc[0] == 600.5 * 41.0 and out["tick_volume"].iloc[0] == 5.0


def test_futuro_atrasado_nao_vira_cotacao_parada():
    from src import live_metrics as lm

    row = {"symbol": "US30", "key": "US30", "quote_age_s": 640, "feed_delay_s": 600}
    assert not [a for a in lm.build_alerts([row], {"events": []}) if "parada" in a["text"]]
    row["quote_age_s"] = 900
    assert [a for a in lm.build_alerts([row], {"events": []}) if "parada" in a["text"]]
