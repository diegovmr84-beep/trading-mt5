import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import live_clock as lc

UTC = timezone.utc


def test_horario_de_verao_eua_e_reino_unido_2026():
    # EUA: 8 mar a 1 nov 2026; Reino Unido: 29 mar a 25 out 2026
    assert not lc.us_dst(datetime(2026, 3, 8, 6, 59, tzinfo=UTC))
    assert lc.us_dst(datetime(2026, 3, 8, 7, 0, tzinfo=UTC))
    assert not lc.us_dst(datetime(2026, 11, 1, 6, 0, tzinfo=UTC))
    assert not lc.uk_dst(datetime(2026, 3, 29, 0, 59, tzinfo=UTC))
    assert lc.uk_dst(datetime(2026, 3, 29, 1, 0, tzinfo=UTC))
    assert not lc.uk_dst(datetime(2026, 10, 25, 1, 0, tzinfo=UTC))


def test_abertura_de_londres_muda_com_horario_de_verao():
    assert lc.local_to_utc("LON", datetime(2026, 7, 1).date(), 8).hour == 7
    assert lc.local_to_utc("LON", datetime(2026, 12, 1).date(), 8).hour == 8


def test_semanas_em_que_eua_e_europa_estao_desalinhados():
    # 10/mar/2026: EUA já em verão, Londres ainda não -> NY abre 12:00 UTC, Londres 08:00 UTC
    day = datetime(2026, 3, 10).date()
    assert lc.local_to_utc("NY", day, 8).hour == 12
    assert lc.local_to_utc("LON", day, 8).hour == 8


def test_sessao_aberta_e_contagem_regressiva():
    now = datetime(2026, 12, 9, 14, 0, tzinfo=UTC)  # quarta, inverno
    st = {s["key"]: s for s in lc.session_status(now)}
    assert st["london"]["state"] == "open" and st["london"]["minutes_to_change"] == 150  # fecha 16:30 UTC
    assert st["ny_cash"]["state"] == "closed" and st["ny_cash"]["minutes_to_change"] == 30  # abre 14:30 UTC
    assert st["ny_cash"]["window_utc"] == ["2026-12-09T14:30:00Z", "2026-12-09T21:00:00Z"]
    assert st["tokyo"]["state"] == "closed"


def test_pausa_cme_so_de_segunda_a_quinta():
    st = {s["key"]: s for s in lc.session_status(datetime(2026, 12, 9, 22, 30, tzinfo=UTC))}  # quarta 17:30 NY
    assert st["cme_break"]["state"] == "open" and st["cme_break"]["minutes_to_change"] == 30
    st = {s["key"]: s for s in lc.session_status(datetime(2026, 12, 11, 22, 30, tzinfo=UTC))}  # sexta: não há pausa
    assert st["cme_break"]["state"] == "closed"


def test_sessao_no_fim_de_semana_abre_na_segunda():
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)  # sábado
    st = {s["key"]: s for s in lc.session_status(now)}
    assert st["london"]["state"] == "closed" and st["london"]["minutes_to_change"] == 44 * 60


def test_ancora_do_dia_cme_e_do_btc():
    seg = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)  # segunda 10:00 NY
    cme = ("NY", (18, 0), (6, 0, 1, 2, 3))
    assert lc.last_anchor(seg, cme[0], cme[1], cme[2]) == datetime(2026, 12, 13, 23, 0, tzinfo=UTC)  # domingo 18:00 NY
    assert lc.last_anchor(seg, cme[0], cme[1], cme[2], back=1) == datetime(2026, 12, 10, 23, 0, tzinfo=UTC)  # quinta
    assert lc.last_anchor(seg, "UTC", (0, 0)) == datetime(2026, 12, 14, 0, 0, tzinfo=UTC)


def test_fx_fechado_e_rollover():
    assert lc.fx_market_closed(datetime(2026, 12, 12, 12, tzinfo=UTC))  # sábado
    assert lc.fx_market_closed(datetime(2026, 12, 11, 22, 30, tzinfo=UTC))  # sexta 17:30 NY
    assert not lc.fx_market_closed(datetime(2026, 12, 13, 22, 30, tzinfo=UTC))  # domingo 17:30 NY
    assert lc.in_rollover(datetime(2026, 12, 9, 22, 0, tzinfo=UTC))
    assert not lc.in_rollover(datetime(2026, 12, 9, 14, 0, tzinfo=UTC))


def test_eventos_filtrados_por_ativo_e_dia_da_semana():
    now = datetime(2026, 12, 9, 13, 0, tzinfo=UTC)  # quarta
    ev = lc.upcoming_events(now, ["USOIL"])
    keys = [e["key"] for e in ev]
    assert "eia" in keys and "api" not in keys  # EIA é quarta; API só terça
    assert "lbma_am" not in keys and "nyse_close" not in keys
    us = next(e for e in ev if e["key"] == "us_data")
    assert us["utc"] == "2026-12-09T13:30:00Z" and us["minutes_from_now"] == 30
    mins = [e["minutes_from_now"] for e in ev]
    assert mins == sorted(mins)


def test_fim_de_semana_so_o_btc_tem_eventos():
    sat = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    assert lc.upcoming_events(sat, ["USTEC", "XAUUSD"]) == []
    assert {e["key"] for e in lc.upcoming_events(sat, ["BTCUSD"])} == {"funding_16", "funding_00", "funding_08"}
