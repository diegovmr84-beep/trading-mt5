"""Valor divulgado x projeção ("surpresa") e a direção que cada ativo tomou depois.

O feed da agenda (ForexFactory) traz projeção e valor anterior, mas não o valor que saiu.
Você digita o valor no painel; aqui ele é comparado com a projeção:

- acima da projeção  (sinal +1)
- em linha           (sinal  0)
- abaixo da projeção (sinal −1)

Sem projeção, compara com o valor anterior (e marca isso).

O estudo junta esses sinais com a reação já medida de cada ativo (`news_reactions`) e
responde, por dado (título do item, ex. "CPI m/m") e ativo: quando veio acima, quantas
vezes o preço subiu ou caiu nos 15 min seguintes e quanto (mediana, em ATRs do M5).
A amostra cresce uma notícia por vez: os números aparecem como "3 de 4", não como %.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

import numpy as np

from src import econ_calendar as ec

UTC = timezone.utc
_MULT = {"": 1.0, "%": 1.0, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}
_NUM = re.compile(r"^[<>]?\s*([+\-−]?)\s*(\d+(?:[.,]\d+)?|[.,]\d+)\s*([KMBT%]?)$", re.I)
SIGN_PT = {1: "acima", 0: "em linha", -1: "abaixo"}


def parse_value(s: str | None, like: str | None = None) -> float | None:
    """'0.3%' -> 0.3 · '227K' -> 227000 · '-1,2' -> -1.2. Sem sufixo, herda o de `like`
    (a projeção): digitar '250' para uma projeção '227K' vale 250K."""
    if s is None:
        return None
    t = str(s).strip().replace(" ", "")
    if not t:
        return None
    if "." in t and "," in t:          # 1,234.5 -> separador de milhar
        t = t.replace(",", "")
    m = _NUM.match(t)
    if not m:
        return None
    sign, num, suf = m.group(1), m.group(2).replace(",", "."), m.group(3).upper()
    if not suf and like:
        lm = _NUM.match(str(like).strip().replace(" ", ""))
        suf = lm.group(3).upper() if lm else ""
    v = float(num) * _MULT[suf]
    return -v if sign in ("-", "−") else v


def surprise(actual: str, forecast: str | None, previous: str | None) -> dict | None:
    """Valor numérico, surpresa e sinal. None se o valor digitado não for número."""
    ref, basis = (forecast, "projeção") if parse_value(forecast) is not None else (previous, "anterior")
    a = parse_value(actual, like=ref)
    if a is None:
        return None
    r = parse_value(ref)
    if r is None:
        return {"value": a, "surprise": None, "sign": None, "basis": None}
    d = a - r
    tol = 1e-9 * max(1.0, abs(r))
    return {"value": a, "surprise": d, "sign": 0 if abs(d) <= tol else (1 if d > 0 else -1), "basis": basis}


def make_row(release: dict, title: str, actual: str, now: datetime | None = None) -> dict | None:
    item = next((i for i in release["items"] if i["title"] == title), None)
    if item is None:
        return None
    s = surprise(actual, item.get("forecast"), item.get("previous"))
    if s is None:
        return None
    return {"release_id": release["id"], "title": title, "utc": release["utc"], "currency": release["currency"],
            "category": release["category"], "actual": str(actual).strip(), "forecast": item.get("forecast"),
            "previous": item.get("previous"), **s, "entered_utc": now or datetime.now(UTC)}


def _dir(r: dict) -> tuple[int | None, float | None]:
    """Direção do preço depois da notícia: 15 min no M5; a hora no H1 (medições antigas)."""
    mv = r.get("move_15")
    if mv is not None:
        return int(np.sign(mv)), float(mv)
    sd = r.get("spike_dir")
    return (int(sd), None) if sd is not None and r.get("res") == "H1" else (None, None)


def build(actuals: list[dict], reactions: list[dict]) -> dict:
    """{(moeda, título): {"events": {sinal: n}, "assets": {ativo: {sinal: {n, up, down, median}}}}}"""
    react = {(r["release_id"], r["asset"]): r for r in reactions}
    by_rel: dict[str, list] = {}
    for (rid, asset), r in react.items():
        by_rel.setdefault(rid, []).append((asset, r))
    out: dict = {}
    for a in actuals:
        if a.get("sign") is None:
            continue
        key = (a["currency"], a["title"])
        d = out.setdefault(key, {"events": {1: 0, 0: 0, -1: 0}, "assets": {}, "title_pt": ec.title_pt(a["title"])})
        d["events"][a["sign"]] += 1
        for asset, r in by_rel.get(a["release_id"], []):
            sd, mv = _dir(r)
            if sd is None:
                continue
            cell = d["assets"].setdefault(asset, {}).setdefault(a["sign"], {"n": 0, "up": 0, "down": 0, "moves": []})
            cell["n"] += 1
            cell["up"] += sd > 0
            cell["down"] += sd < 0
            if mv is not None:
                cell["moves"].append(mv)
    for d in out.values():
        for cells in d["assets"].values():
            for c in cells.values():
                mv = c.pop("moves")
                c["median"] = float(np.median(mv)) if mv else None
    return out


def outlook(study: dict, currency: str, title: str, sign: int, assets: list[str], limit: int = 4) -> list[dict]:
    """O que cada ativo fez nas vezes em que esse dado veio com esse sinal (mais casos primeiro)."""
    d = study.get((currency, title))
    if not d:
        return []
    out = []
    for a in assets:
        c = (d["assets"].get(a) or {}).get(sign)
        if c and c["n"]:
            main = "sobe" if c["up"] > c["down"] else ("cai" if c["down"] > c["up"] else "dividido")
            out.append({"asset": a, "n": c["n"], "up": c["up"], "down": c["down"], "median": c["median"], "main": main})
    out.sort(key=lambda x: (-x["n"], -abs(x["up"] - x["down"])))
    return out[:limit]


def outlook_text(lines: list[dict]) -> str:
    """'XAUUSD caiu 3 de 4 (−1,2 ATR) · EURUSD caiu 4 de 4'"""
    parts = []
    for x in lines:
        k = x["down"] if x["main"] == "cai" else x["up"]
        verb = {"sobe": "subiu", "cai": "caiu", "dividido": "dividido"}[x["main"]]
        med = f" ({x['median']:+.1f} ATR)".replace("-", "−") if x["median"] is not None else ""
        parts.append(f"{x['asset']} {verb} {k} de {x['n']}{med}" if x["main"] != "dividido" else f"{x['asset']} dividido em {x['n']}")
    return " · ".join(parts)


def view(study: dict, watch: list[str]) -> list[dict]:
    """Tabela do painel: um bloco por dado com valor lançado."""
    rows = []
    for (cur, title), d in study.items():
        n = sum(d["events"].values())
        per = {s: outlook(study, cur, title, s, watch, limit=6) for s in (1, 0, -1)}
        rows.append({"currency": cur, "title": title, "title_pt": d["title_pt"], "events": d["events"], "n": n,
                     "by_sign": {SIGN_PT[s]: {"n": d["events"][s], "lines": per[s], "text": outlook_text(per[s])} for s in (1, 0, -1)}})
    rows.sort(key=lambda r: -r["n"])
    return rows
