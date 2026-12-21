"""Agenda econômica: o que sai, quando, e quais ativos do painel mexe.

Fontes públicas, sem chave:
- ForexFactory (feed semanal JSON): todos os dados e discursos da semana, com impacto,
  projeção e valor anterior. Não traz o valor divulgado. O feed só tem a semana atual,
  então cada leitura é guardada no banco local: a agenda passada vai se acumulando e
  alimenta o estudo de reação (`src/news_study.py`).
- Federal Reserve (página oficial do calendário do FOMC): datas das reuniões desde 2021
  e as já marcadas. Usada também para estudar reuniões passadas.

Os eventos que saem no mesmo minuto da mesma moeda (ex.: CPI m/m, CPI y/y e núcleo às
08:30) viram um único "release", com a categoria mais importante entre eles.
"""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import requests

from src import live_clock as clock

UTC = timezone.utc
FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FED_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
FF_REFRESH_S = 3600        # o feed é atualizado de hora em hora e bloqueia (429) quem pede demais
FED_REFRESH_S = 24 * 3600

COUNTRY_PT = {"USD": "EUA", "EUR": "Zona do Euro", "GBP": "Reino Unido", "JPY": "Japão", "AUD": "Austrália",
              "NZD": "Nova Zelândia", "CAD": "Canadá", "CHF": "Suíça", "CNY": "China", "ALL": "Global"}
ALL_ASSETS = ("XAUUSD", "XAGUSD", "UKOIL", "USOIL", "BTCUSD", "ETHUSD",
              "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "DXY", "USTEC", "US500", "US30", "JP225", "HK50", "CHINA50")
DIRECT = {
    "USD": ALL_ASSETS,
    # o DXY é uma cesta: euro 57,6%, iene 13,6%, libra 11,9%, dólar canadense 9,1%, coroa sueca 4,2%, franco 3,6%
    "EUR": ("EURUSD", "USDCHF", "DXY"),
    "GBP": ("GBPUSD", "DXY"),
    "JPY": ("USDJPY", "DXY", "JP225"),
    "AUD": ("AUDUSD",),
    "NZD": ("AUDUSD",),
    "CAD": ("USDCAD", "DXY"),
    "CHF": ("USDCHF", "DXY"),
    "CNY": ("AUDUSD", "XAUUSD", "XAGUSD", "UKOIL", "USOIL", "HK50", "CHINA50"),
}
OIL_ASSETS = ("UKOIL", "USOIL", "USDCAD")

# (categoria, padrão no título, rótulo em português). A ordem é a prioridade quando
# vários saem juntos: o release recebe a categoria da primeira que casar.
CATEGORIES: list[tuple[str, str, str]] = [
    ("juros", r"Federal Funds Rate|Main Refinancing Rate|Official Bank Rate|BOJ Policy Rate|Cash Rate|Overnight Rate|SNB Policy Rate|Official Cash Rate|Loan Prime Rate", "Decisão de juros"),
    ("payroll", r"^Non-Farm Employment Change", "Payroll (empregos fora do agro)"),
    ("cpi", r"\bCPI\b|Consumer Price", "Inflação ao consumidor (CPI)"),
    ("pce", r"\bPCE\b", "Inflação PCE"),
    ("ppi", r"\bPPI\b|Producer Price", "Inflação ao produtor (PPI)"),
    ("adp", r"\bADP\b", "ADP (empregos privados)"),
    ("emprego", r"Unemployment Rate|Employment Change|Claimant Count|Average Hourly Earnings|Average Earnings", "Emprego e salários"),
    ("pib", r"\bGDP\b", "PIB"),
    ("varejo", r"Retail Sales", "Vendas no varejo"),
    ("ism_pmi", r"\bISM\b|\bPMI\b", "ISM / PMI (atividade)"),
    ("seguro_desemprego", r"Unemployment Claims", "Pedidos de seguro-desemprego"),
    ("jolts", r"JOLTS", "Vagas JOLTS"),
    ("banco_central", r"FOMC|Press Conference|Monetary Policy|Rate Statement|Policy Statement|Minutes|Economic Projections", "Banco central (comunicado, ata, coletiva)"),
    ("petroleo", r"Crude Oil Inventories|Natural Gas Storage", "Estoques de petróleo (EIA)"),
    ("confianca", r"Sentiment|Confidence", "Confiança / sentimento"),
    ("discurso", r"Speaks|Testifies|Testimony", "Discurso de autoridade"),
]
CATEGORY_PT = {c: pt for c, _, pt in CATEGORIES}
CATEGORY_PT.update({
    "outros": "Outros dados",
    "fomc": "Decisão do Fed (FOMC)",
    "fomc_coletiva": "Coletiva do presidente do Fed",
    "fomc_ata": "Ata do FOMC",
    "us_0830": "Dado forte dos EUA 08:30 (detectado)",
    "us_1000": "Dado forte dos EUA 10:00 (detectado)",
    "payroll_provavel": "Provável payroll (detectado)",
})
TITLE_PT = [
    (r"^Non-Farm Employment Change", "Payroll"), (r"^ADP Non-Farm Employment Change", "ADP empregos"),
    (r"^Core CPI m/m", "CPI núcleo m/m"), (r"^Core CPI y/y", "CPI núcleo a/a"), (r"^CPI m/m", "CPI m/m"), (r"^CPI y/y", "CPI a/a"),
    (r"^Core PPI m/m", "PPI núcleo m/m"), (r"^PPI m/m", "PPI m/m"), (r"^Core PCE Price Index m/m", "PCE núcleo m/m"),
    (r"^Unemployment Claims", "Seguro-desemprego"), (r"^Unemployment Rate", "Taxa de desemprego"),
    (r"^Average Hourly Earnings m/m", "Salário por hora m/m"), (r"^Federal Funds Rate", "Juros do Fed"),
    (r"^FOMC Statement", "Comunicado do FOMC"), (r"^FOMC Press Conference", "Coletiva do Fed"),
    (r"^FOMC Economic Projections", "Projeções do Fed"), (r"^FOMC Meeting Minutes", "Ata do FOMC"),
    (r"^Retail Sales m/m", "Vendas no varejo m/m"), (r"^Core Retail Sales m/m", "Varejo núcleo m/m"),
    (r"GDP", "PIB"), (r"^ISM Manufacturing PMI", "ISM indústria"), (r"^ISM Services PMI", "ISM serviços"),
    (r"^JOLTS Job Openings", "Vagas JOLTS"), (r"^Crude Oil Inventories", "Estoques de petróleo EIA"),
    (r"^Main Refinancing Rate", "Juros do BCE"), (r"^Official Bank Rate", "Juros do BoE"), (r"^BOJ Policy Rate", "Juros do BoJ"),
    (r"^Cash Rate", "Juros do RBA"), (r"^Overnight Rate", "Juros do BoC"), (r"^SNB Policy Rate", "Juros do SNB"),
    (r"^Official Cash Rate", "Juros do RBNZ"), (r"Speaks", "discurso"),
]
IMPACT_RANK = {"Holiday": 0, "Low": 1, "Medium": 2, "High": 3}
SHORT = {"fomc": "FOMC", "fomc_coletiva": "coletiva Fed", "fomc_ata": "ata FOMC", "juros": "juros", "payroll": "payroll",
         "cpi": "CPI", "ppi": "PPI", "pce": "PCE", "emprego": "emprego", "pib": "PIB", "varejo": "varejo", "ism_pmi": "ISM/PMI",
         "seguro_desemprego": "seguro-desemp.", "adp": "ADP", "jolts": "JOLTS", "banco_central": "banco central",
         "petroleo": "estoques EIA", "confianca": "confiança", "discurso": "discurso", "outros": "dado"}


def classify(title: str) -> str:
    if re.search(r"Speaks|Testifies|Testimony", title, re.I):
        return "discurso"   # "FOMC Member X Speaks" é discurso, não comunicado
    for cat, pat, _ in CATEGORIES:
        if re.search(pat, title, re.I):
            return cat
    return "outros"


def title_pt(title: str) -> str:
    for pat, pt in TITLE_PT:
        if re.search(pat, title, re.I):
            return title.replace(re.search(pat, title, re.I).group(0), pt) if pt == "discurso" else pt
    return title


def affected_assets(currency: str, category: str) -> tuple[str, ...]:
    if category == "petroleo":
        return OIL_ASSETS
    return DIRECT.get(currency, ())


def parse_ff(items: list[dict], fetched_utc: datetime) -> list[dict]:
    """Itens do feed → eventos normalizados (um por linha do feed)."""
    out = []
    for it in items:
        try:
            t = datetime.fromisoformat(it["date"]).astimezone(UTC)
        except (KeyError, ValueError):
            continue
        cur = (it.get("country") or "").upper()
        title = (it.get("title") or "").strip()
        out.append({
            "id": f"ff:{cur}:{t:%Y%m%dT%H%M}:{title}",
            "utc": t, "currency": cur, "title": title, "impact": it.get("impact") or "Low",
            "forecast": it.get("forecast") or None, "previous": it.get("previous") or None,
            "category": classify(title), "source": "ForexFactory", "fetched_utc": fetched_utc,
        })
    return out


_MONTHS = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July", "August",
                                       "September", "October", "November", "December"], 1)}


def parse_fomc_page(html: str) -> list[dict]:
    """Datas de decisão do FOMC (14:00 de NY do último dia da reunião)."""
    out = []
    years = [(int(m.group(1)), m.start()) for m in re.finditer(r"(\d{4}) FOMC Meetings", html)]
    years.sort(key=lambda x: x[1])
    for i, (year, start) in enumerate(years):
        end = years[i + 1][1] if i + 1 < len(years) else len(html)
        blk = html[start:end]
        for mon, days in re.findall(r'fomc-meeting__month[^>]*>\s*<strong>([^<]+)</strong>.*?fomc-meeting__date[^>]*>([^<]+)<', blk, re.S):
            mon, days = mon.strip(), days.strip()
            if "notation" in days.lower() or "unscheduled" in days.lower():
                continue
            m = re.match(r"(\d{1,2})(?:-(\d{1,2}))?", days)
            if not m:
                continue
            last_day = int(m.group(2) or m.group(1))
            months = [x for x in re.split(r"[/-]", mon) if x.strip()]
            month_name = months[-1].strip() if m.group(2) and int(m.group(2)) < int(m.group(1)) else months[0].strip()
            month = _MONTHS.get(month_name) or next((v for k, v in _MONTHS.items() if k.startswith(month_name[:3])), None)
            if not month:
                continue
            try:
                t = clock.local_to_utc("NY", datetime(year, month, last_day).date(), 14, 0)
            except ValueError:
                continue
            out.append({
                "id": f"fed:USD:{t:%Y%m%dT%H%M}:FOMC", "utc": t, "currency": "USD", "title": "Federal Funds Rate",
                "impact": "High", "forecast": None, "previous": None, "category": "juros", "source": "Federal Reserve",
                "fetched_utc": None, "projections": days.endswith("*"),
            })
    return out


def group_releases(events: list[dict]) -> list[dict]:
    """Junta eventos da mesma moeda no mesmo minuto num release."""
    rank = {c: i for i, (c, _, _) in enumerate(CATEGORIES)}
    rank["outros"] = len(rank)
    groups: dict[tuple, list[dict]] = {}
    for e in events:
        if e["impact"] == "Holiday":
            continue
        groups.setdefault((e["currency"], e["utc"]), []).append(e)
    out = []
    for (cur, t), evs in groups.items():
        # o FOMC oficial e o do ForexFactory caem no mesmo minuto: fica um só
        seen, uniq = set(), []
        for e in sorted(evs, key=lambda e: (e["source"] != "ForexFactory", rank.get(e["category"], 99))):
            k = "FOMC" if e["category"] == "juros" and cur == "USD" else e["title"]
            if k not in seen:
                seen.add(k)
                uniq.append(e)
        evs = uniq
        main = min(evs, key=lambda e: (rank.get(e["category"], 99), -IMPACT_RANK.get(e["impact"], 0)))
        cat = main["category"]
        if cur == "USD" and cat == "juros":
            cat = "fomc"
        elif cur == "USD" and cat == "banco_central":
            titles = " ".join(e["title"] for e in evs)
            cat = "fomc_ata" if "Minutes" in titles else ("fomc_coletiva" if "Press Conference" in titles else cat)
        impact = max(evs, key=lambda e: IMPACT_RANK.get(e["impact"], 0))["impact"]
        assets = set()
        for e in evs:
            assets.update(affected_assets(cur, e["category"]))
        out.append({
            "id": f"{cur}:{t:%Y%m%dT%H%M}", "utc": t, "currency": cur, "country": COUNTRY_PT.get(cur, cur),
            "category": cat, "category_pt": CATEGORY_PT.get(cat, cat), "impact": impact,
            "short": (SHORT.get(cat, cat) if cur == "USD" else f"{cur} {SHORT.get(cat, cat)}"),
            "label": f"{COUNTRY_PT.get(cur, cur)} · " + (CATEGORY_PT[cat] if cat not in ("outros", "discurso", "banco_central") else title_pt(main["title"])),
            "items": [{"title": e["title"], "title_pt": title_pt(e["title"]), "impact": e["impact"], "forecast": e["forecast"],
                       "previous": e["previous"]} for e in sorted(evs, key=lambda e: -IMPACT_RANK.get(e["impact"], 0))],
            "assets": sorted(assets), "source": main["source"],
        })
    out.sort(key=lambda r: r["utc"])
    return out


@dataclass
class _Fetch:
    at: float = 0.0
    ok: bool = False
    error: str | None = None


class EconCalendar:
    """Busca a agenda em segundo plano e guarda tudo no banco (via `store`)."""

    def __init__(self, store=None, session: requests.Session | None = None, log=print, fetch: bool = True):
        self.store = store
        self.http = session or requests.Session()
        self.http.headers.update({"User-Agent": "Mozilla/5.0"})
        self.log = log
        self.lock = threading.Lock()
        self.events: dict[str, dict] = {}
        self.ff = _Fetch()
        self.fed = _Fetch()
        self._stop = threading.Event()
        self.fetch_enabled = fetch
        if store is not None:
            for e in store.load_events():
                self.events[e["id"]] = e

    # -- coleta ---------------------------------------------------------------------
    def _merge(self, evs: list[dict]) -> None:
        with self.lock:
            for e in evs:
                self.events[e["id"]] = e
        if self.store is not None:
            self.store.save_events(evs)

    def fetch_ff(self) -> None:
        try:
            r = self.http.get(FF_URL, timeout=20)
            if r.status_code == 429:
                raise RuntimeError("ForexFactory pediu para esperar (429)")
            r.raise_for_status()
            evs = parse_ff(r.json(), datetime.now(UTC))
            self._merge(evs)
            self.ff = _Fetch(time.time(), True, None)
        except Exception as e:  # noqa: BLE001 - rede: mostra e tenta de novo depois
            self.ff = _Fetch(time.time(), False, f"agenda (ForexFactory): {e}")

    def fetch_fed(self) -> None:
        try:
            r = self.http.get(FED_URL, timeout=30)
            r.raise_for_status()
            evs = parse_fomc_page(r.text)
            if not evs:
                raise RuntimeError("página do Fed mudou de formato")
            self._merge(evs)
            self.fed = _Fetch(time.time(), True, None)
        except Exception as e:  # noqa: BLE001
            self.fed = _Fetch(time.time(), False, f"calendário do Fed: {e}")

    def _run(self) -> None:
        last_ff = self.store.meta_get("ff_fetched_at") if self.store is not None else None
        next_ff = next_fed = time.time()
        if last_ff and time.time() - float(last_ff) < 1800:
            # leu há menos de 30 min (execução anterior): usa o que está no banco e não insiste agora
            self.ff = _Fetch(float(last_ff), True, None)
            next_ff = float(last_ff) + FF_REFRESH_S
        while not self._stop.is_set():
            now = time.time()
            if now >= next_fed:
                self.fetch_fed()
                next_fed = now + (FED_REFRESH_S if self.fed.ok else 1800)
            if now >= next_ff:
                self.fetch_ff()
                if self.ff.ok and self.store is not None:
                    self.store.meta_set("ff_fetched_at", str(self.ff.at))
                next_ff = now + (FF_REFRESH_S if self.ff.ok else 900)
            self._stop.wait(30)

    def start(self) -> "EconCalendar":
        if self.fetch_enabled:
            threading.Thread(target=self._run, daemon=True, name="econ-calendar").start()
        return self

    def stop(self) -> None:
        self._stop.set()

    # -- leitura --------------------------------------------------------------------
    def releases(self, start: datetime | None = None, end: datetime | None = None) -> list[dict]:
        with self.lock:
            evs = list(self.events.values())
        if start is not None:
            evs = [e for e in evs if e["utc"] >= start]
        if end is not None:
            evs = [e for e in evs if e["utc"] <= end]
        return group_releases(evs)

    def has_live_week(self, now: datetime) -> bool:
        """A agenda cobre a semana atual? (senão o painel usa os horários genéricos)."""
        with self.lock:
            return any(e["source"] == "ForexFactory" and abs((e["utc"] - now).total_seconds()) < 4 * 86400
                       for e in self.events.values())

    def status(self) -> dict:
        errs = [f.error for f in (self.ff, self.fed) if f.error]
        with self.lock:
            n = len(self.events)
        return {"events_stored": n, "ff_ok": self.ff.ok, "fed_ok": self.fed.ok, "errors": errs}


def event_to_json(e: dict) -> str:
    d = {**e, "utc": e["utc"].strftime("%Y-%m-%dT%H:%M:%SZ"),
         "fetched_utc": e["fetched_utc"].strftime("%Y-%m-%dT%H:%M:%SZ") if e.get("fetched_utc") else None}
    return json.dumps(d, ensure_ascii=False)


def event_from_json(s: str) -> dict:
    d = json.loads(s)
    d["utc"] = datetime.strptime(d["utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    if d.get("fetched_utc"):
        d["fetched_utc"] = datetime.strptime(d["fetched_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return d


def release_view(r: dict, now: datetime, study_summary: dict | None = None) -> dict:
    """Release pronto para a tela (datas em texto, minutos até)."""
    return {**{k: v for k, v in r.items() if k != "utc"}, "utc": r["utc"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "minutes_from_now": round((r["utc"] - now).total_seconds() / 60), "typical": study_summary}
