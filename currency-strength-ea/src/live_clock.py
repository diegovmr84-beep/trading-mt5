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
- Japão: UTC+9, China (Xangai/Hong Kong): UTC+8; nenhum dos dois tem horário
  de verão. Brasil: UTC-3, sem horário de verão.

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
    if tz == "SHA":
        return 8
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
    # Forex: 24 h de domingo 17:00 a sexta 17:00 de NY (tratado à parte em session_status)
    Session("forex", "Forex (24 h)", "NY", (17, 0), (17, 0), weekdays=(6,), note="moedas e DXY: do domingo 17:00 à sexta 17:00 de NY, sem pausa"),
    Session("china", "China (Xangai/HK)", "SHA", (9, 30), (16, 0), note="Xangai 09:30–15:00 e Hong Kong até 16:00 (almoço 11:30–13:00); ouro e prata de Xangai, iene"),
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
ASIA_IDX = ("JP225", "HK50", "CHINA50")
ENERGY = ("USOIL", "UKOIL")
METALS = ("XAUUSD", "XAGUSD")
CRYPTO = ("BTCUSD", "ETHUSD")
FX = ("EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "DXY")
FX_EU = ("EURUSD", "GBPUSD", "USDCHF", "DXY")

EVENTS: list[Event] = [
    Event("cn_open", "Abertura Xangai/Hong Kong", "SHA", (9, 30), "ações da China abrem; ouro e prata de Xangai ganham volume", METALS + ("USDJPY", "AUDUSD", "BTCUSD") + ASIA_IDX),
    Event("cn_lunch", "Almoço China/HK", "SHA", (11, 30), "A50 para 11:30–13:00, Hong Kong 12:00–13:00: liquidez some", ("HK50", "CHINA50")),
    Event("cn_close", "Fechamento Xangai", "SHA", (15, 0), "fim do pregão da China (A50); Hong Kong vai até 16:00", ("CHINA50", "HK50")),
    Event("hk_close", "Fechamento Hong Kong", "SHA", (16, 0), "fim do pregão de Hong Kong", ("HK50",)),
    Event("cn_fix", "Fixing do yuan (PBoC)", "SHA", (9, 15), "banco central da China fixa a referência do yuan; sinaliza apetite por risco na Ásia", ("USDJPY", "AUDUSD", "DXY") + METALS),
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


def _forex_window(now: datetime) -> tuple[datetime, datetime]:
    """Semana do forex que contém `now` (ou a próxima, se fechado): domingo 17:00 a sexta 17:00 de NY."""
    ny = local_now("NY", now).date()
    sunday = ny - timedelta(days=(ny.weekday() + 1) % 7)
    o = local_to_utc("NY", sunday, 17, 0)
    c = local_to_utc("NY", sunday + timedelta(days=5), 17, 0)
    if now >= c:
        o = local_to_utc("NY", sunday + timedelta(days=7), 17, 0)
        c = local_to_utc("NY", sunday + timedelta(days=12), 17, 0)
    return o, c


def session_status(now: datetime) -> list[dict]:
    out = []
    for s in SESSIONS:
        state, minutes, win = None, None, None
        if s.key == "forex":
            o, c = _forex_window(now)
            state = "open" if o <= now < c else "closed"
            minutes, win = ((c if state == "open" else o) - now).total_seconds() / 60, (o, c)
            out.append({"key": s.key, "label": s.label, "note": s.note, "state": state, "minutes_to_change": round(minutes),
                        "window_utc": [w.strftime("%Y-%m-%dT%H:%M:%SZ") for w in win], "local_time": local_now("NY", now).strftime("%H:%M")})
            continue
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


# Faixa de maior volatilidade de cada mercado: medida no "movimento típico por hora" (perfil
# horário do M5, ~30 dias) dos ativos do painel que mais negociam naquela sessão.
SESSION_ASSETS = {
    "forex": ("EURUSD", "GBPUSD", "USDJPY", "DXY", "AUDUSD", "USDCAD", "USDCHF"),
    "china": ("HK50", "CHINA50", "XAUUSD", "XAGUSD", "USDJPY", "AUDUSD"),
    "tokyo": ("USDJPY", "JP225", "XAUUSD", "AUDUSD"),
    "london": ("EURUSD", "GBPUSD", "DXY", "XAUUSD", "XAGUSD", "UKOIL"),
    "ny_cash": ("USTEC", "US500", "US30", "BTCUSD", "ETHUSD", "XAUUSD"),
}
BAND_FRAC = 0.85   # horas com pelo menos 85% do pico entram na faixa


def _hour_score(profiles: dict[str, list], keys) -> tuple[list[float | None], list[str]]:
    """Média, entre os ativos, do movimento típico de cada hora UTC ÷ a mediana do próprio ativo
    (1 = hora normal; 2 = o dobro do normal)."""
    used, cols = [], []
    for k in keys:
        p = profiles.get(k)
        vals = [v for v in (p or []) if v]
        if not p or len(vals) < 4:          # índices da Ásia só têm as horas do pregão
            continue
        med = sorted(vals)[len(vals) // 2]
        cols.append([(v / med) if v else None for v in p])
        used.append(k)
    if not cols:
        return [None] * 24, []
    score = []
    for h in range(24):
        xs = [c[h] for c in cols if c[h] is not None]
        score.append(sum(xs) / len(xs) if xs else None)
    return score, used


def vol_bands(sessions: list[dict], profiles: dict[str, list], now: datetime) -> dict[str, dict]:
    """Para cada sessão com janela: a faixa contínua de horas (dentro da janela, ou nas próximas
    ~24 h para o forex) em que os ativos daquele mercado mais se movem."""
    out = {}
    t_lo, t_hi = now - timedelta(hours=2), now + timedelta(hours=22)
    for s in sessions:
        keys = SESSION_ASSETS.get(s["key"])
        if not keys or not s.get("window_utc"):
            continue
        score, used = _hour_score(profiles, keys)
        if not used:
            continue
        o = datetime.strptime(s["window_utc"][0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        c = datetime.strptime(s["window_utc"][1], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        lo, hi = max(o, t_lo) if s["key"] == "forex" else o, min(c, t_hi) if s["key"] == "forex" else c
        slots = []
        t = lo.replace(minute=0, second=0, microsecond=0)
        while t < hi:
            if t + timedelta(hours=1) > lo and score[t.hour] is not None:
                slots.append((t, score[t.hour]))
            t += timedelta(hours=1)
        if not slots:
            continue
        i_pk = max(range(len(slots)), key=lambda i: slots[i][1])
        pk = slots[i_pk][1]
        a = b = i_pk
        while a > 0 and slots[a - 1][1] >= BAND_FRAC * pk and slots[a - 1][0] == slots[a][0] - timedelta(hours=1):
            a -= 1
        while b < len(slots) - 1 and slots[b + 1][1] >= BAND_FRAC * pk and slots[b + 1][0] == slots[b][0] + timedelta(hours=1):
            b += 1
        start, end = max(slots[a][0], lo), min(slots[b][0] + timedelta(hours=1), hi)
        mean_in = sum(x for _, x in slots[a:b + 1]) / (b - a + 1)
        out[s["key"]] = {"band_utc": [start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ")],
                         "peak_hour_utc": slots[i_pk][0].hour, "ratio": round(mean_in, 2), "assets": used,
                         "active": start <= now < end, "minutes_to_start": round((start - now).total_seconds() / 60),
                         "hours": [{"utc_hour": tt.hour, "x": round(v, 2)} for tt, v in slots]}
    return out


def clock_snapshot(now: datetime, assets: list[str] | None = None) -> dict:
    return {
        "utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sessions": session_status(now),
        "events": upcoming_events(now, assets),
        "fx_closed": fx_market_closed(now),
        "rollover": in_rollover(now),
    }
