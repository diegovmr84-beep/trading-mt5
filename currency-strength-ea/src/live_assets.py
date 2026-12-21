"""Perfis dos ativos do dashboard (metais, Brent, cripto, pares de moedas e índices dos EUA).

Cada perfil diz:
- `anchor`: quando começa o "dia" do ativo, para Δ do dia, máxima/mínima do
  dia anterior (PDH/PDL/PDC) e VWAP do dia. Índices, ouro e petróleo seguem o
  dia do CME (abre 18:00 de NY). Pares de moedas seguem o dia FX (17:00 de NY).
  JP225 segue o dia da bolsa de Osaka, que começa na sessão noturna (17:00 de
  Tóquio). Cripto não fecha: dia = 00:00 UTC.
- `cash`: o pregão principal (à vista/pit). Dá a "faixa de abertura" (máxima e
  mínima dos primeiros `or_minutes` minutos) e, para quem tem `overnight`, a
  máxima/mínima overnight (do início do dia até a abertura do pregão). Nos
  pares europeus isso é a faixa da Ásia antes da abertura de Londres.
- `api`: se a Trader API da Exness entrega cotação desse ativo. A documentação
  oficial diz que a cobertura atual EXCLUI índices e ações: USTEC, US30, US500
  e JP225 chegam pelo MT5 ou, aproximados, pela fonte pública (`src/public_source.py`).
"""

from __future__ import annotations

from dataclasses import dataclass

from datetime import datetime, timedelta

from src.live_clock import EVERY_DAY, local_now, local_to_utc


@dataclass(frozen=True)
class AssetProfile:
    key: str
    label: str
    asset_class: str
    anchor: tuple[str, tuple[int, int], tuple[int, ...]]   # (fuso, hora, dias da semana do início)
    cash: tuple[str, tuple[int, int], tuple[int, int]] | None  # (fuso, abre, fecha)
    overnight: bool
    or_minutes: int
    api: bool
    trades_weekend: bool = False
    session_only: bool = False     # a fonte só cota no pregão (`cash`): fora dele, mercado fechado, não "parado"
    quote_ccy: str = "USD"         # moeda em que o ponto do índice é cotado (lucro em JPY/HKD é convertido)
    quote_hours: tuple | None = None  # (fuso, abre, fecha) em que a fonte cota, se diferente de `cash`; fecha < abre = vira a noite


CME_DAY = ("NY", (18, 0), (6, 0, 1, 2, 3))  # domingo a quinta, 18:00 NY
FX_DAY = ("NY", (17, 0), (6, 0, 1, 2, 3))   # domingo a quinta, 17:00 NY (rollover)
CRYPTO_DAY = ("UTC", (0, 0), EVERY_DAY)
LON_CASH = ("LON", (8, 0), (16, 30))
TKY_CASH = ("TKY", (9, 0), (15, 30))

PROFILES: dict[str, AssetProfile] = {p.key: p for p in [
    AssetProfile("USTEC", "Nasdaq 100", "índice", CME_DAY, ("NY", (9, 30), (16, 0)), True, 15, api=False),
    AssetProfile("US30", "Dow Jones 30", "índice", CME_DAY, ("NY", (9, 30), (16, 0)), True, 15, api=False),
    AssetProfile("US500", "S&P 500", "índice", CME_DAY, ("NY", (9, 30), (16, 0)), True, 15, api=False),
    AssetProfile("JP225", "Nikkei 225", "índice", ("TKY", (17, 0), (0, 1, 2, 3, 4)), ("TKY", (9, 0), (15, 30)), True, 15, api=False,
                 quote_ccy="JPY"),
    # Hang Seng: o preço de índice da MEXC segue o pregão diurno e o noturno de Hong Kong (09:15–03:00)
    AssetProfile("HK50", "Hang Seng (Hong Kong)", "índice", ("SHA", (9, 30), (0, 1, 2, 3, 4)), ("SHA", (9, 30), (16, 0)), False, 15,
                 api=False, session_only=True, quote_ccy="HKD", quote_hours=("SHA", (9, 15), (3, 0))),
    # A50: na fonte pública só há o ETF à vista em HK (sem futuro gratuito), então só cota no pregão
    AssetProfile("CHINA50", "FTSE China A50", "índice", ("SHA", (9, 30), (0, 1, 2, 3, 4)), ("SHA", (9, 30), (15, 0)), False, 15,
                 api=False, session_only=True),
    AssetProfile("XAUUSD", "Ouro", "metal", CME_DAY, ("NY", (8, 20), (13, 30)), True, 15, api=True),
    AssetProfile("USOIL", "Petróleo WTI", "energia", CME_DAY, ("NY", (9, 0), (14, 30)), True, 15, api=True),
    AssetProfile("UKOIL", "Petróleo Brent", "energia", CME_DAY, ("LON", (8, 0), (19, 30)), True, 15, api=True),
    AssetProfile("XAGUSD", "Prata", "metal", CME_DAY, ("NY", (8, 25), (13, 25)), True, 15, api=True),
    AssetProfile("BTCUSD", "Bitcoin", "cripto", CRYPTO_DAY, ("NY", (9, 30), (16, 0)), False, 15, api=True, trades_weekend=True),
    AssetProfile("ETHUSD", "Ethereum", "cripto", CRYPTO_DAY, ("NY", (9, 30), (16, 0)), False, 15, api=True, trades_weekend=True),
    # pares: faixa de abertura = abertura da sessão que mais move o par
    AssetProfile("EURUSD", "Euro / Dólar", "moeda", FX_DAY, LON_CASH, True, 15, api=True),
    AssetProfile("GBPUSD", "Libra / Dólar", "moeda", FX_DAY, LON_CASH, True, 15, api=True),
    AssetProfile("USDCHF", "Dólar / Franco", "moeda", FX_DAY, LON_CASH, True, 15, api=True),
    AssetProfile("USDJPY", "Dólar / Iene", "moeda", FX_DAY, TKY_CASH, True, 15, api=True),
    AssetProfile("AUDUSD", "Dólar australiano", "moeda", FX_DAY, TKY_CASH, True, 15, api=True),
    AssetProfile("USDCAD", "Dólar / Canadense", "moeda", FX_DAY, ("NY", (8, 0), (12, 0)), True, 15, api=True),
    # índice do dólar: referência de força do dólar (dia FX; ~58% do peso é o euro, por isso a faixa de Londres)
    AssetProfile("DXY", "Índice do dólar", "índice dólar", FX_DAY, LON_CASH, True, 15, api=False),
]}

FX_MAJORS = ("EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF")
# pares no painel: AUDUSD, USDCAD e USDCHF saíram (spread alto para scalping na conta Standard);
# o DXY entra como termômetro do dólar. Os três continuam disponíveis com --assets.
FX_PANEL = ("EURUSD", "GBPUSD", "USDJPY")

# Padrão. Índices dos EUA: fonte pública (aproximados) ou MT5; a Trader API da Exness não os tem.
# Só o que chega em TEMPO REAL pela fonte pública. Fora do padrão (voltam com --assets, ex. pelo MT5):
# os pares de moedas (o DXY continua, calculado com eles em segundo plano) e o CHINA50, que na fonte
# pública chega com ~15 min de atraso.
DEFAULT_WATCHLIST = ["XAUUSD", "XAGUSD", "UKOIL", "BTCUSD", "ETHUSD", "DXY", "USTEC", "US500", "US30", "JP225", "HK50"]
OPTIONAL_ASSETS = [*FX_PANEL, "CHINA50"]

# Nomes alternativos usados por corretoras para o mesmo ativo.
ALIASES = {
    "USTEC": ["USTEC", "NAS100", "US100", "NDX100"],
    "US30": ["US30", "DJ30", "WS30"],
    "US500": ["US500", "SPX500", "SP500"],
    "JP225": ["JP225", "JPN225", "NIKKEI225", "N225"],
    "HK50": ["HK50", "HSI", "HK50Cash", "HKG33", "HSI50"],
    "CHINA50": ["CHINA50", "CN50", "CHINAA50", "A50", "CHN50", "CHINA A50"],
    "XAUUSD": ["XAUUSD", "GOLD"],
    "USOIL": ["USOIL", "WTI", "XTIUSD"],
    "UKOIL": ["UKOIL", "BRENT", "XBRUSD"],
    "XAGUSD": ["XAGUSD", "SILVER"],
    "BTCUSD": ["BTCUSD"],
    "ETHUSD": ["ETHUSD"],
    "DXY": ["DXY", "USDX", "USDINDEX", "DX"],
}

SUFFIXES = ["", "m", "c", "z", ".r", ".a", "_i"]


def resolve_symbol(key: str, available: list[str], suffix: str = "") -> str | None:
    """Acha o nome do ativo na corretora: primeiro o sufixo configurado,
    depois os sufixos usuais da Exness (m = Standard, c = Cent, z = Zero)."""
    by_upper = {a.upper(): a for a in available}
    names = ALIASES.get(key, [key])
    tries = ([suffix] if suffix else []) + SUFFIXES
    for name in names:
        for sfx in tries:
            hit = by_upper.get((name + sfx).upper())
            if hit:
                return hit
    return None


def profile_for(key: str) -> AssetProfile:
    if key in PROFILES:
        return PROFILES[key]
    # fora da lista: par de moedas (6 letras) no dia FX; o resto como CFD do dia CME
    if len(key) == 6 and key.isalpha():
        return AssetProfile(key, key, "moeda", FX_DAY, None, False, 15, api=True)
    return AssetProfile(key, key, "outro", CME_DAY, None, False, 15, api=True)


FX_FALLBACK = {"USDJPY": 150.0, "USDHKD": 7.8}


def usd_per_quote(symbol: str, price: float | None, fx: dict | None = None) -> float:
    """Quantos US$ vale 1 unidade da moeda COTADA do ativo. Pares com o dólar na
    frente (USDJPY, USDCAD, USDCHF) cotam em outra moeda: 1 JPY = 1/preço US$.
    Índices cotados em iene (JP225) ou dólar de HK (HK50) usam o USDJPY ao vivo (`fx`)
    ou um valor de reserva. Os demais cotam em US$ (fator 1). Assume conta em USD."""
    key = next((k for k, names in ALIASES.items() if any(symbol.upper().startswith(n.upper()) for n in names)), symbol)
    ccy = PROFILES[key].quote_ccy if key in PROFILES else "USD"
    if ccy != "USD":
        pair = "USD" + ccy
        rate = (fx or {}).get(pair) or FX_FALLBACK.get(pair)
        return 1.0 / rate if rate else 1.0
    name = "".join(ch for ch in symbol.upper() if ch.isalpha())
    if name.startswith("USD") and len(name) >= 6 and name[3:6] != "USD" and price:
        return 1.0 / price
    return 1.0


def session_closed(profile, now: datetime) -> tuple[bool, int | None]:
    """Para ativos que a fonte só cota no pregão (`session_only`): (fechado agora?, minutos até abrir)."""
    hours = getattr(profile, "quote_hours", None) or profile.cash
    if not getattr(profile, "session_only", False) or not hours:
        return False, None
    tz, (oh, om), (ch, cm) = hours
    overnight = (ch, cm) <= (oh, om)
    d0 = local_now(tz, now).date()
    for k in range(-1, 8):
        day = d0 + timedelta(days=k)
        if day.weekday() >= 5:
            continue
        o, c = local_to_utc(tz, day, oh, om), local_to_utc(tz, day + timedelta(days=1 if overnight else 0), ch, cm)
        if now < c:
            return (now < o), (round((o - now).total_seconds() / 60) if now < o else None)
    return True, None
