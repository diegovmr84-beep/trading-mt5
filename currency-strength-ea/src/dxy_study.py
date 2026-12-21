"""Força do dólar (DXY) e o efeito nos ativos do painel.

Duas camadas:
1. Teoria (texto fixo): por que cada ativo costuma reagir ao dólar.
2. Medição (recalculada a cada minuto): correlação e beta dos retornos de 15 min de cada ativo
   contra o DXY nos últimos 10 dias. Beta = quanto o ativo anda, em %, para cada 1% do DXY.

E a leitura de hoje: o DXY está forte, fraco ou neutro (quanto andou desde a abertura do dia em
múltiplos do dia típico) e, para cada ativo, se ele está seguindo o dólar como de costume ou
andando por conta própria (descolado / contra).
"""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd

DXY_KEY = "DXY"
MIN_OBS = 80
DIR_X = 0.3          # DXY "forte/fraco" quando andou ≥ 0,3× o dia típico
FRESH_DAY_MIN = 120  # nas 2 primeiras horas do dia FX, a leitura usa as últimas 24 h


def day_age_min(row: dict) -> float:
    from datetime import timezone
    t = row.get("day_start_utc")
    if t is None:
        return 0.0
    if isinstance(t, str):
        t = datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - t).total_seconds() / 60
STRONG_R = 0.5
WEAK_R = 0.25

THEORY = {
    "EURUSD": ("inverso", "o euro é 58% do DXY: dólar forte = EURUSD caindo, quase espelho"),
    "GBPUSD": ("inverso", "libra contra o dólar: dólar forte pressiona para baixo; notícias do Reino Unido podem descolar"),
    "USDJPY": ("direto", "o dólar está na frente: DXY forte costuma subir o USDJPY; em pânico o iene sobe e quebra a regra"),
    "AUDUSD": ("inverso", "moeda de risco cotada contra o dólar"),
    "USDCAD": ("direto", "dólar na frente; o petróleo também mexe no CAD"),
    "USDCHF": ("direto", "dólar na frente; franco é porto seguro"),
    "XAUUSD": ("inverso", "ouro é cotado em dólar e compete como reserva: dólar forte costuma pesar; em crise os dois podem subir juntos"),
    "XAGUSD": ("inverso", "como o ouro, mais volátil e mais ligado à indústria"),
    "UKOIL": ("inverso fraco", "cotado em dólar, mas oferta, OPEP e geopolítica costumam mandar mais"),
    "USOIL": ("inverso fraco", "cotado em dólar, mas oferta e estoques costumam mandar mais"),
    "BTCUSD": ("inverso fraco", "dólar forte (juros altos, aversão a risco) costuma pesar; muitas vezes anda descolado"),
    "ETHUSD": ("inverso fraco", "segue o BTC; dólar forte costuma pesar em dias de aversão a risco"),
    "USTEC": ("inverso", "dólar subindo por juros dos EUA aperta as condições financeiras e pesa na tecnologia"),
    "US500": ("inverso", "dólar forte por juros ou aversão a risco costuma pesar; resultado de empresas pode descolar"),
    "US30": ("inverso fraco", "empresas maiores e mais defensivas: reage menos que o Nasdaq"),
    "JP225": ("direto", "iene fraco (USDJPY alto) ajuda os exportadores japoneses"),
    "HK50": ("inverso", "o dólar de HK é atrelado ao dólar: dólar forte aperta a liquidez em HK; tecnologia chinesa pesa muito"),
    "CHINA50": ("inverso fraco", "mercado mais fechado: yuan, estímulos de Pequim e fluxo local mandam mais que o dólar"),
}


def relations(closes: dict[str, pd.Series], now: datetime, days: int = 10, rule: str = "15min") -> dict[str, dict]:
    """Correlação e beta (% do ativo por 1% do DXY) dos retornos de `rule` nos últimos `days`."""
    dxy = closes.get(DXY_KEY)
    if dxy is None or dxy.empty:
        return {}
    start = pd.Timestamp(now - timedelta(days=days))
    rd = dxy[dxy.index >= start].resample(rule).last().pct_change()
    out = {}
    for k, s in closes.items():
        if k == DXY_KEY or s is None or s.empty:
            continue
        ra = s[s.index >= start].resample(rule).last().pct_change()
        j = pd.concat([ra.rename("a"), rd.rename("d")], axis=1, sort=True).dropna()
        j = j[(j["a"] != 0) | (j["d"] != 0)]
        if len(j) < MIN_OBS or j["d"].var() <= 0:
            out[k] = {"r": None, "beta": None, "n": len(j)}
            continue
        r = float(j["a"].corr(j["d"]))
        beta = float(j["a"].cov(j["d"]) / j["d"].var())
        out[k] = {"r": r, "beta": beta, "n": len(j)}
    return out


def _strength_word(r: float | None) -> str:
    if r is None:
        return "sem dado"
    a = abs(r)
    return "forte" if a >= STRONG_R else "moderada" if a >= WEAK_R else "fraca"


def state(dxy_row: dict | None) -> dict | None:
    """Leitura do DXY agora: direção do dia e confirmação pelo VWAP e pelos últimos 15 min."""
    if not dxy_row or dxy_row.get("price") is None:
        return None
    mx, ch, window = dxy_row.get("move_x"), dxy_row.get("change_day"), "dia"
    if ch is None or mx is None or day_age_min(dxy_row) < FRESH_DAY_MIN:
        # o dia FX acabou de virar (17h de NY): as últimas 24 h dizem mais que 10 minutos de dia
        ch, window = dxy_row.get("change_24h"), "24h"
        tr, p = dxy_row.get("typical_range"), dxy_row.get("price")
        mx = (ch / 100 * p / tr) if (ch is not None and tr and p) else None
    d = 0
    if mx is not None and abs(mx) >= DIR_X:
        d = 1 if mx > 0 else -1
    side, mom = dxy_row.get("vwap_side"), dxy_row.get("mom15")
    confirm = sum(1 for x in (side, mom) if x and d and x == d)
    word = {1: "FORTE", -1: "FRACO", 0: "NEUTRO"}[d]
    parts = []
    if ch is not None:
        parts.append(f"{ch:+.2f}% " + ("no dia" if window == "dia" else "em 24 h (o dia FX acabou de virar)"))
    if mx is not None:
        parts.append(f"{abs(mx):.1f}× o dia típico")
    if side:
        fm = dxy_row.get("vwap_flip_min")
        parts.append(f"{'acima' if side > 0 else 'abaixo'} do VWAP " + ("o dia todo" if fm is None else f"há {fm:.0f} min"))
    if mom:
        parts.append(f"15 min {'subindo' if mom > 0 else 'caindo'}")
    turning = bool(d and mom and mom == -d and side == -d)
    return {"dir": d, "word": word, "change_day": ch, "window": window, "move_x": mx, "price": dxy_row.get("price"), "vwap_side": side,
            "mom15": mom, "confirm": confirm, "turning": turning, "text": " · ".join(parts)}


def view(rows: list[dict], rel: dict[str, dict]) -> dict | None:
    """Painel do DXY: estado de hoje, efeito esperado em cada ativo e o que cada um está fazendo."""
    by = {r["key"]: r for r in rows if "error" not in r}
    st = state(by.get(DXY_KEY))
    if st is None:
        return None
    assets = []
    for k, r in by.items():
        if k == DXY_KEY:
            continue
        m = rel.get(k) or {}
        rr, beta = m.get("r"), m.get("beta")
        th = THEORY.get(k, ("?", ""))
        exp = beta * st["change_day"] if (beta is not None and st["change_day"] is not None) else None
        act = r.get("change_day") if st["window"] == "dia" else r.get("change_24h")
        status, status_txt = "sem dado", "sem medição suficiente"
        if rr is not None and abs(rr) < WEAK_R:
            status, status_txt = "descolado", "não costuma seguir o dólar (correlação fraca nos últimos 10 dias)"
        elif exp is not None and act is not None:
            if abs(exp) < 0.05:
                status, status_txt = "neutro", "o dólar quase não andou: pouco efeito esperado"
            elif act * exp > 0 and abs(act) >= 0.4 * abs(exp):
                status, status_txt = "segue", f"segue o dólar como de costume (esperado {exp:+.2f}%, fez {act:+.2f}%)"
            elif act * exp < 0 and abs(act) >= 0.15:
                status, status_txt = "contra", f"anda CONTRA o dólar hoje (esperado {exp:+.2f}%, fez {act:+.2f}%): força própria, notícia ou fluxo do ativo"
            else:
                status, status_txt = "fraco", f"segue pouco (esperado {exp:+.2f}%, fez {act:+.2f}%)"
        push = None
        if st["dir"] and rr is not None and abs(rr) >= WEAK_R:
            push = st["dir"] * (1 if rr > 0 else -1)
        if beta is not None:
            up_txt = f"DXY +0,10% → {k} ≈ {beta * 0.1:+.2f}%"
        else:
            up_txt = "sem medição"
        assets.append({"key": k, "r": rr, "beta": beta, "n": m.get("n"), "link": _strength_word(rr), "theory_dir": th[0],
                       "theory": th[1], "expected_today": exp, "change_day": act, "status": status, "status_txt": status_txt,
                       "push": push, "up_txt": up_txt,
                       "mismatch": bool(rr is not None and abs(rr) >= WEAK_R and th[0].startswith("inverso") and rr > 0
                                        or rr is not None and abs(rr) >= WEAK_R and th[0] == "direto" and rr < 0)})
    assets.sort(key=lambda a: -abs(a["r"] or 0))
    return {"state": st, "assets": assets, "opinion": opinion(st, assets)}


def opinion(st: dict, assets: list[dict]) -> list[str]:
    """Frases curtas: o que o dólar de hoje sugere para cada grupo de ativos."""
    out = []
    if st["dir"] == 0:
        out.append(f"Dólar NEUTRO hoje ({st['text']}). Sem empurrão do DXY: cada ativo anda pelo próprio motivo; "
                   "se o DXY romper para um lado, os ativos de correlação forte devem acompanhar.")
    else:
        forte = st["dir"] > 0
        conf = {2: "confirmado pelo VWAP e pelos últimos 15 min", 1: "confirmação parcial", 0: "sem confirmação no curto prazo"}[st["confirm"]]
        out.append(f"Dólar {'FORTE' if forte else 'FRACO'} hoje ({st['text']}; {conf}).")
        if st["turning"]:
            out.append("Atenção: o DXY voltou para o outro lado do VWAP e os últimos 15 min vão contra o dia. Pode estar virando: o empurrão perde força.")
        strong = [a for a in assets if a["r"] is not None and abs(a["r"]) >= STRONG_R]
        mid = [a for a in assets if a["r"] is not None and WEAK_R <= abs(a["r"]) < STRONG_R]
        weak = [a for a in assets if a["r"] is not None and abs(a["r"]) < WEAK_R]

        def lst(xs, d):
            return ", ".join(f"{a['key']} (r {a['r']:+.2f})" for a in xs if a["push"] == d)

        for xs, nome in ((strong, "ligação forte"), (mid, "ligação moderada")):
            v, c = lst(xs, -1), lst(xs, 1)
            if v or c:
                txt = f"Pressão de {'venda' if v else 'compra'} ({nome}): {v or c}."
                if v and c:
                    txt = f"Pressão de venda ({nome}): {v}. Pressão de compra: {c}."
                out.append(txt)
        if weak:
            out.append(f"Pouca ligação com o dólar nos últimos 10 dias: {', '.join(a['key'] for a in weak)}. O DXY explica pouco o movimento deles hoje.")
        contra = [a for a in assets if a["status"] == "contra"]
        if contra:
            out.append("Contra o dólar hoje (força própria): " + ", ".join(f"{a['key']} ({a['change_day']:+.2f}%)" for a in contra)
                       + ". Quando o ativo vence o dólar, o movimento costuma ter motivo próprio; não opere contra ele só por causa do DXY.")
    mism = [a for a in assets if a["mismatch"]]
    if mism:
        out.append("Diferente da teoria nos últimos 10 dias: " + ", ".join(f"{a['key']} (r {a['r']:+.2f}, esperado {a['theory_dir']})" for a in mism)
                   + ". Vale a medição recente.")
    return out
