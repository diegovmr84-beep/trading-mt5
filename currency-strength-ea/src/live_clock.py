"""Relógio de mercado para o dashboard ao vivo: sessões e janelas de horário.

Diferente de `src/sessions.py` (aproximação em UTC fixo, usada só no relatório
descritivo da Fase 1), aqui o horário de verão É considerado: o dashboard é
usado para decidir na hora, e errar a abertura de Londres ou o rollover em uma
hora durante metade do ano é inaceitável.

Regras de horário de verão implementadas à mão (mesma escolha de
`src/market_hours.py`: sem `zoneinfo`/`tzdata`, que o Windows não traz):

- EUA: 2º domingo de março 02:00 local (07:00 UTC) até 1º domingo de novembro
  02:00 local (06:00 UTC).
- Reino Unido/UE: último domingo de março 01:00 UTC até último domingo de
  outubro 01:00 UTC.
- Japão e Brasil: sem horário de verão (Brasil desde 2019): UTC+9 e UTC-3.

Os horários das janelas são convenções de mercado amplamente usadas, não
dados de mercado. Ficam todos em `SESSIONS` / `EVENTS` para serem fáceis de
conferir e ajustar.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

UTC = timezone.utc


def _nth_sunday(year: int, month: int, n: int) -> int:
    first_weekday = calendar.weekday(year, month, 1)  # 0 = segunda
    first_sunday = 1 + (6 - first_weekday) % 7
    return first_sunday + 7 * (n - 1)


def _last_sunday(year: int, month: int) -> int:
    last_day = calendar.monthrange(year, month)[1]
    return last_day - (calendar.weekday(year, month, last_day) + 1) % 7


def us_dst(dt_utc: datetime) -> bool:
    y = dt_utc.year
    start = datetime(y, 3, _nth_sunday(y, 3, 2), 7, tzinfo=UTC)
    end = datetime(y, 11, _nth_sunday(y, 11, 1), 6, tzinfo=UTC)
    return start <= dt_utc < end


def uk_dst(dt_utc: datetime) -> bool:
    y = dt_utc.year
    start = datetime(y, 3, _last_sunday(y, 3), 1, tzinfo=UTC)
    end = datetime(y, 10, _last_sunday(y, 10), 1, tzinfo=UTC)
    return start <= dt_utc < end


# Deslocamento (horas) de cada praça em relação ao UTC, em função do instante.
def utc_offset_hours(tz: str, dt_utc: datetime) -> int:
    if tz == "NY":
        return -4 if us_dst(dt_utc) else -5
    if tz == "LON":
        return 1 if uk_dst(dt_utc) else 0
    if tz == "TKY":
        return 9
    if tz == "BRT":
        return -3
    if tz == "UTC":
        return 0
    raise ValueError(f"fuso desconhecido: {tz}")


def local_to_utc(tz: str, day: date, hour: int, minute: int = 0) -> datetime:
    """Converte uma hora local de uma praça num instante UTC. O deslocamento é
    avaliado ao meio-dia UTC do mesmo dia, o que basta para horários de
    pregão (nenhuma janela aqui cai na madrugada da troca de horário)."""
    probe = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
    off = utc_offset_hours(tz, probe)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC) - timedelta(hours=off)


def local_now(tz: str, dt_utc: datetime) -> datetime:
    return dt_utc + timedelta(hours=utc_offset_hours(tz, dt_utc))


def fx_market_closed(dt_utc: datetime) -> bool:
    """FX fechado de sexta 17:00 a domingo 17:00, hora de Nova York."""
    ny = local_now("NY", dt_utc)
    dow, hour = ny.weekday(), ny.hour
    return dow == 5 or (dow == 4 and hour >= 17) or (dow == 6 and hour < 17)


def in_rollover(dt_utc: datetime) -> bool:
    """16:00-18:59 de NY: spread costuma abrir muito em volta do rollover."""
    return local_now("NY", dt_utc).hour in (16, 17, 18)


@dataclass(frozen=True)
class Session:
    key: str
    label: str
    tz: str
    open_hm: tuple[int, int]
    close_hm: tuple[int, int]
    weekdays_only: bool = True


SESSIONS: list[Session] = [
    Session("tokyo", "Tóquio", "TKY", (9, 0), (18, 0)),
    Session("london", "Londres", "LON", (8, 0), (17, 0)),
    Session("ny", "Nova York", "NY", (8, 0), (17, 0)),
    Session("b3", "B3 (futuros)", "BRT", (9, 0), (18, 0)),
]


@dataclass(frozen=True)
class Event:
    key: str
    label: str
    tz: str
    hm: tuple[int, int]
    note: str


EVENTS: list[Event] = [
    Event("tokyo_fix", "Fix de Tóquio", "TKY", (9, 55), "referência de câmbio no Japão; fluxo em JPY"),
    Event("frankfurt_open", "Abertura Frankfurt", "LON", (7, 0), "início da liquidez europeia"),
    Event("london_open", "Abertura Londres", "LON", (8, 0), "maior aumento de volume do dia em FX"),
    Event("b3_open", "Abertura B3 (futuros)", "BRT", (9, 0), "WIN/WDO"),
    Event("us_data", "Dados EUA 08:30 ET", "NY", (8, 30), "horário típico de payroll, CPI, etc."),
    Event("nyse_open", "Abertura NYSE", "NY", (9, 30), "ações dos EUA abrem; índices e USD se mexem"),
    Event("us_data_10", "Dados EUA 10:00 ET", "NY", (10, 0), "ISM, confiança etc."),
    Event("london_fix", "Fix de Londres (WM/R)", "LON", (16, 0), "fluxo de rebalanceamento de grandes players"),
    Event("rollover", "Rollover 17:00 ET", "NY", (17, 0), "spread abre; evite operar"),
]


def _is_weekday(day: date) -> bool:
    return day.weekday() < 5


def session_status(now: datetime) -> list[dict]:
    """Estado de cada sessão: aberta/fechada e minutos até a próxima troca."""
    out = []
    for s in SESSIONS:
        state, minutes_to_change = None, None
        local_day = local_now(s.tz, now).date()
        # Varre do dia local anterior até 7 dias à frente: acha a janela
        # atual (se houver) ou a próxima abertura.
        for d in range(-1, 8):
            day = local_day + timedelta(days=d)
            if s.weekdays_only and not _is_weekday(day):
                continue
            o = local_to_utc(s.tz, day, *s.open_hm)
            c = local_to_utc(s.tz, day, *s.close_hm)
            if o <= now < c:
                state, minutes_to_change = "open", (c - now).total_seconds() / 60
                break
            if now < o:
                state, minutes_to_change = "closed", (o - now).total_seconds() / 60
                break
        out.append(
            {
                "key": s.key,
                "label": s.label,
                "state": state,
                "minutes_to_change": round(minutes_to_change) if minutes_to_change is not None else None,
                "local_time": local_now(s.tz, now).strftime("%H:%M"),
            }
        )
    return out


def upcoming_events(now: datetime, horizon_hours: float = 24.0, lookback_minutes: float = 15.0) -> list[dict]:
    """Eventos de horário de hoje/amanhã: os que acabaram de passar (até
    `lookback_minutes`) e os próximos até `horizon_hours`. Só dias úteis."""
    rows = []
    for e in EVENTS:
        local_day = local_now(e.tz, now).date()
        for d in (-1, 0, 1, 2, 3):
            day = local_day + timedelta(days=d)
            if not _is_weekday(day):
                continue
            t = local_to_utc(e.tz, day, *e.hm)
            delta_min = (t - now).total_seconds() / 60
            if -lookback_minutes <= delta_min <= horizon_hours * 60:
                rows.append(
                    {
                        "key": e.key,
                        "label": e.label,
                        "note": e.note,
                        "utc": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "minutes_from_now": round(delta_min),
                    }
                )
    rows.sort(key=lambda r: r["minutes_from_now"])
    return rows


def overlap_london_ny(now: datetime) -> bool:
    st = {s["key"]: s["state"] for s in session_status(now)}
    return st.get("london") == "open" and st.get("ny") == "open"


def clock_snapshot(now: datetime) -> dict:
    return {
        "utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sessions": session_status(now),
        "events": upcoming_events(now),
        "overlap_london_ny": overlap_london_ny(now),
        "fx_closed": fx_market_closed(now),
        "rollover": in_rollover(now),
    }
