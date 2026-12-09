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
    assert st["london"]["state"] == "open" and st["london"]["minutes_to_change"] == 180  # fecha 17:00 UTC
    assert st["ny"]["state"] == "open" and st["ny"]["minutes_to_change"] == 480  # fecha 22:00 UTC
    assert st["tokyo"]["state"] == "closed"
    assert lc.overlap_london_ny(now)


def test_sessao_no_fim_de_semana_abre_na_segunda():
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)  # sábado
    st = {s["key"]: s for s in lc.session_status(now)}
    # Londres reabre segunda 08:00 UTC = 44h depois
    assert st["london"]["state"] == "closed" and st["london"]["minutes_to_change"] == 44 * 60


def test_fx_fechado_e_rollover():
    assert lc.fx_market_closed(datetime(2026, 12, 12, 12, tzinfo=UTC))  # sábado
    assert lc.fx_market_closed(datetime(2026, 12, 11, 22, 30, tzinfo=UTC))  # sexta 17:30 NY
    assert not lc.fx_market_closed(datetime(2026, 12, 13, 22, 30, tzinfo=UTC))  # domingo 17:30 NY
    assert lc.in_rollover(datetime(2026, 12, 9, 22, 0, tzinfo=UTC))  # 17:00 NY no inverno
    assert not lc.in_rollover(datetime(2026, 12, 9, 14, 0, tzinfo=UTC))


def test_eventos_ordenados_e_so_em_dias_uteis():
    now = datetime(2026, 12, 9, 13, 0, tzinfo=UTC)
    ev = lc.upcoming_events(now)
    mins = [e["minutes_from_now"] for e in ev]
    assert mins == sorted(mins)
    us = next(e for e in ev if e["key"] == "us_data")
    assert us["utc"] == "2026-12-09T13:30:00Z" and us["minutes_from_now"] == 30
    sat = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    assert lc.upcoming_events(sat, horizon_hours=24) == []  # sábado -> domingo: nenhum evento
