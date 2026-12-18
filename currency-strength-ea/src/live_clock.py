"""Relógio de mercado do dashboard: sessões, janelas de horário e âncoras de dia.

O horário de verão É considerado (diferente de `src/sessions.py`, que usa UTC
fixo só para o relatório descritivo da Fase 1): errar a abertura de NY em uma
hora durante metade do ano é inaceitável para quem decide na hora.

Regras implementadas à mão (mesma escolha de `src/market_hours.py`: sem
`zoneinfo`/`tzdata`, que o Windows não traz):

- EUA: 2º domingo de março 02:00 local (07:00 UTC) até 1º domingo de novembro
  02:00 local (06:00 UTC).
- Reino Unido: último domingo de março 01:00 UTC até último domingo de
  outubro 01:00 UTC.
- Japão: UTC+9, sem horário de verão. Brasil: UTC-3, sem horário de verão.

Os horários são convenções de mercado amplamente divulgadas (aberturas,
fixings, liquidações, estoques de petróleo), não dados de mercado. Ficam
todos em `SESSIONS` / `EVENTS` para serem fáceis de conferir e ajustar.
Não há calendário econômico aqui: CPI, payroll e FOMC caem nos horários
"Dados EUA", mas o painel não sabe QUAIS dias têm divulgação relevante. Para
isso a fonte da Exness traz os períodos de margem elevada (HMR), que a
corretora marca em volta das notícias fortes.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

UTC = timezone.utc
WEEKDAYS = (0, 1, 2, 3, 4)
EVERY_DAY = (0, 1, 2, 3, 4, 5, 6)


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
    """Hora local de uma praça -> instante UTC. O deslocamento é avaliado ao
    meio-dia UTC do mesmo dia (nenhuma janela aqui cai na madrugada da troca
    de horário)."""
    probe = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
    off = utc_offset_hours(tz, probe)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC) - timedelta(hours=off)


def local_now(tz: str, dt_utc: datetime) -> datetime:
    return dt_utc + timedelta(hours=utc_offset_hours(tz, dt_utc))


def last_anchor(now: datetime, tz: str, hm: tuple[int, int], weekdays=EVERY_DAY, back: int = 0) -> datetime:
    """Último instante `hm` local (em dia da semana permitido) <= now.
    `back=1` devolve o anterior a esse, e assim por diante."""
    day = local_now(tz, now).date() + timedelta(days=1)
    found = 0
    for _ in range(30):
        if day.weekday() in weekdays:
            t = local_to_utc(tz, day, *hm)
            if t <= now:
                if found == back:
                    return t
                found += 1
        day -= timedelta(days=1)
    raise RuntimeError("âncora não encontrada em 30 dias")


def fx_market_closed(dt_utc: datetime) -> bool:
    """FX/CFDs de índices, metais e energia: fechados de sexta 17:00 a domingo
    17:00/18:00 de NY. (Cripto não fecha — usar só para os outros.)"""
    ny = local_now("NY", dt_utc)
    dow, hour = ny.weekday(), ny.hour
    return dow == 5 or (dow == 4 and hour >= 17) or (dow == 6 and hour < 17)


def in_rollover(dt_utc: datetime) -> bool:
    """16:00-18:59 de NY: spread costuma abrir em volta do rollover/pausa CME."""
    return local_now("NY", dt_utc).hour in (16, 17, 18)


@dataclass(frozen=True)
class Session:
    key: str
    label: str
    tz: str
    open_hm: tuple[int, int]
    close_hm: tuple[int, int]          # se <= open, fecha no dia seguinte
    weekdays: tuple[int, ...] = WEEKDAYS  # dias da semana em que a sessão ABRE
    note: str = ""


SESSIONS: list[Session] = [
    Session("tokyo", "Tóquio (ações)", "TKY", (9, 0), (15, 30), note="iene e dólar australiano; Nikkei à vista"),
    Session("london", "Londres", "LON", (8, 0), (16, 30), note="moedas europeias, metais (LBMA), Brent"),
    Session("ny_cash", "NY à vista", "NY", (9, 30), (16, 0), note="ações dos EUA; sobreposição com Londres até 16:30 de Londres"),
    Session("cme_break", "Pausa CME", "NY", (17, 0), (18, 0), weekdays=(0, 1, 2, 3), note="metais, petróleo e índices param; spread abre"),
]


@dataclass(frozen=True)
class Event:
    key: str
    label: str
    tz: str
    hm: tuple[int, int]
    note: str
    assets: tuple[str, ...] = ("*",)     # perfis afetados ("*" = todos)
    weekdays: tuple[int, ...] = WEEKDAYS


INDICES = ("USTEC", "US30", "US500")
ENERGY = ("USOIL", "UKOIL")
METALS = ("XAUUSD", "XAGUSD")
CRYPTO = ("BTCUSD", "ETHUSD")
FX = ("EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF")
FX_EU = ("EURUSD", "GBPUSD", "USDCHF")

EVENTS: list[Event] = [
    Event("jp_open", "Abertura Tóquio", "TKY", (9, 0), "Nikkei à vista abre; iene e AUD ganham liquidez", ("JP225", "USDJPY", "AUDUSD")),
    Event("tokyo_fix", "Fix de Tóquio 09:55", "TKY", (9, 55), "fix dos bancos japoneses; fluxo de importadores no USDJPY", ("USDJPY",)),
    Event("jp_close", "Fechamento Tóquio", "TKY", (15, 30), "fim do pregão à vista", ("JP225",)),
    Event("frankfurt_open", "Abertura Frankfurt", "LON", (7, 0), "primeira liquidez europeia; começa a sair da faixa da Ásia", FX_EU),
    Event("london_open", "Abertura Londres", "LON", (8, 0), "liquidez europeia entra", METALS + ("UKOIL", "JP225") + INDICES + FX),
    Event("lbma_am", "Fixing do ouro (LBMA AM)", "LON", (10, 30), "leilão de referência do ouro", ("XAUUSD",)),
    Event("lbma_silver", "Fixing da prata (LBMA)", "LON", (12, 0), "leilão de referência da prata", ("XAGUSD",)),
    Event("comex_open", "Abertura COMEX (metais)", "NY", (8, 20), "pregão principal do ouro (08:20) e da prata (08:25)", METALS),
    Event("us_data", "Dados EUA/Canadá 08:30 ET", "NY", (8, 30), "payroll, CPI, PPI, pedidos de seguro; dados do Canadá", ("*",)),
    Event("nymex_open", "Abertura NYMEX (WTI)", "NY", (9, 0), "pregão principal do petróleo", ENERGY),
    Event("nyse_open", "Abertura NYSE", "NY", (9, 30), "maior volume do dia nas ações e índices; cripto reage", INDICES + CRYPTO + METALS),
    Event("us_data_10", "Dados EUA 10:00 ET", "NY", (10, 0), "ISM, confiança, JOLTS", ("*",)),
    Event("ny_cut", "Vencimento de opções FX (NY cut)", "NY", (10, 0), "opções de moeda vencem; preço pode grudar nos strikes", FX),
    Event("eia", "Estoques EIA (petróleo)", "NY", (10, 30), "estoques oficiais de petróleo, quartas", ENERGY, (2,)),
    Event("lbma_pm", "Fixing do ouro (LBMA PM)", "LON", (15, 0), "leilão de referência do ouro", ("XAUUSD",)),
    Event("wm_fix", "Fix WM/Reuters 16:00 Londres", "LON", (16, 0), "referência de fundos; picos de volume em moedas", FX + METALS),
    Event("london_close", "Fechamento Londres", "LON", (16, 30), "liquidez europeia sai; moedas costumam perder ritmo", FX_EU),
    Event("fomc", "Horário FOMC 14:00 ET", "NY", (14, 0), "só em dia de reunião do Fed (8 por ano)", INDICES + METALS + CRYPTO + FX, (2,)),
    Event("wti_settle", "Liquidação WTI", "NY", (14, 30), "preço de ajuste do petróleo", ENERGY),
    Event("nyse_close", "Fechamento NYSE", "NY", (16, 0), "fim do pregão à vista", INDICES),
    Event("api", "Estoques API (petróleo)", "NY", (16, 30), "estimativa privada de estoques, terças", ENERGY, (1,)),
    Event("cme_break", "Pausa CME 17:00 ET", "NY", (17, 0), "índices/metais/petróleo param 1h; spread abre", INDICES + ENERGY + METALS, (0, 1, 2, 3, 4)),
    Event("fx_rollover", "Rollover FX 17:00 ET", "NY", (17, 0), "virada do dia FX: swap cobrado, spread alarga por alguns minutos", FX, (0, 1, 2, 3, 4)),
    Event("brent_settle", "Liquidação Brent", "LON", (19, 30), "preço de ajuste do Brent (ICE)", ("UKOIL",)),
    Event("funding_00", "Funding cripto 00:00 UTC", "UTC", (0, 0), "pagamento de funding dos perpétuos", CRYPTO, EVERY_DAY),
    Event("funding_08", "Funding cripto 08:00 UTC", "UTC", (8, 0), "pagamento de funding dos perpétuos", CRYPTO, EVERY_DAY),
    Event("funding_16", "Funding cripto 16:00 UTC", "UTC", (16, 0), "pagamento de funding dos perpétuos", CRYPTO, EVERY_DAY),
]


def _session_window(s: Session, day: date) -> tuple[datetime, datetime]:
    o = local_to_utc(s.tz, day, *s.open_hm)
    close_day = day + timedelta(days=1) if s.close_hm <= s.open_hm else day
    return o, local_to_utc(s.tz, close_day, *s.close_hm)


def session_status(now: datetime) -> list[dict]:
    out = []
    for s in SESSIONS:
        state, minutes, win = None, None, None
        local_day = local_now(s.tz, now).date()
        for d in range(-2, 9):
            day = local_day + timedelta(days=d)
            if day.weekday() not in s.weekdays:
                continue
            o, c = _session_window(s, day)
            if o <= now < c:
                state, minutes, win = "open", (c - now).total_seconds() / 60, (o, c)
                break
            if now < o:
                state, minutes, win = "closed", (o - now).total_seconds() / 60, (o, c)
                break
        out.append({
            "key": s.key, "label": s.label, "note": s.note, "state": state,
            "minutes_to_change": round(minutes) if minutes is not None else None,
            "window_utc": [w.strftime("%Y-%m-%dT%H:%M:%SZ") for w in win] if win else None,
            "local_time": local_now(s.tz, now).strftime("%H:%M"),
        })
    return out


def upcoming_events(now: datetime, assets: list[str] | None = None, horizon_hours: float = 24.0, lookback_minutes: float = 15.0) -> list[dict]:
    """Eventos que acabaram de passar (até `lookback_minutes`) e os próximos
    até `horizon_hours`, só dos perfis em `assets` (None = todos)."""
    wanted = set(assets) if assets else None
    rows = []
    for e in EVENTS:
        affected = list(e.assets) if e.assets != ("*",) else ["*"]
        if wanted is not None and "*" not in affected and not (wanted & set(affected)):
            continue
        local_day = local_now(e.tz, now).date()
        for d in (-1, 0, 1, 2, 3):
            day = local_day + timedelta(days=d)
            if day.weekday() not in e.weekdays:
                continue
            t = local_to_utc(e.tz, day, *e.hm)
            delta_min = (t - now).total_seconds() / 60
            if -lookback_minutes <= delta_min <= horizon_hours * 60:
                shown = sorted(wanted & set(affected)) if (wanted and "*" not in affected) else (["todos"] if "*" in affected else affected)
                rows.append({
                    "key": e.key, "label": e.label, "note": e.note, "assets": shown,
                    "utc": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "minutes_from_now": round(delta_min),
                })
    rows.sort(key=lambda r: r["minutes_from_now"])
    return rows


def clock_snapshot(now: datetime, assets: list[str] | None = None) -> dict:
    return {
        "utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sessions": session_status(now),
        "events": upcoming_events(now, assets),
        "fx_closed": fx_market_closed(now),
        "rollover": in_rollover(now),
    }
