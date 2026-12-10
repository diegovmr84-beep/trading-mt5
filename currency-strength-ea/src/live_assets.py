"""Perfis dos ativos operados no dashboard (índices EUA, Japão, ouro, petróleo, BTC).

Cada perfil diz:
- `anchor`: quando começa o "dia" do ativo, para Δ do dia, máxima/mínima do
  dia anterior (PDH/PDL/PDC) e VWAP do dia. Índices, ouro e petróleo seguem o
  dia do CME (abre 18:00 de NY). JP225 segue o dia da bolsa de Osaka, que começa
  na sessão noturna (17:00 de Tóquio). BTC não fecha: dia = 00:00 UTC.
- `cash`: o pregão principal (à vista/pit). Dá a "faixa de abertura" (máxima e
  mínima dos primeiros `or_minutes` minutos) e, para quem tem `overnight`, a
  máxima/mínima overnight (do início do dia até a abertura do pregão).
- `api`: se a Trader API da Exness entrega cotação desse ativo. A documentação
  oficial diz que a cobertura atual EXCLUI índices e ações: USTEC, US30, US500
  e JP225 só chegam pelo MT5.
"""

from __future__ import annotations

from dataclasses import dataclass

from src.live_clock import EVERY_DAY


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


CME_DAY = ("NY", (18, 0), (6, 0, 1, 2, 3))  # domingo a quinta, 18:00 NY

PROFILES: dict[str, AssetProfile] = {p.key: p for p in [
    AssetProfile("USTEC", "Nasdaq 100", "índice", CME_DAY, ("NY", (9, 30), (16, 0)), True, 15, api=False),
    AssetProfile("US30", "Dow Jones 30", "índice", CME_DAY, ("NY", (9, 30), (16, 0)), True, 15, api=False),
    AssetProfile("US500", "S&P 500", "índice", CME_DAY, ("NY", (9, 30), (16, 0)), True, 15, api=False),
    AssetProfile("JP225", "Nikkei 225", "índice", ("TKY", (17, 0), (0, 1, 2, 3, 4)), ("TKY", (9, 0), (15, 30)), True, 15, api=False),
    AssetProfile("XAUUSD", "Ouro", "metal", CME_DAY, ("NY", (8, 20), (13, 30)), True, 15, api=True),
    AssetProfile("USOIL", "Petróleo WTI", "energia", CME_DAY, ("NY", (9, 0), (14, 30)), True, 15, api=True),
    AssetProfile("UKOIL", "Petróleo Brent", "energia", CME_DAY, ("LON", (8, 0), (19, 30)), True, 15, api=True),
    AssetProfile("BTCUSD", "Bitcoin", "cripto", ("UTC", (0, 0), EVERY_DAY), ("NY", (9, 30), (16, 0)), False, 15, api=True, trades_weekend=True),
]}

DEFAULT_WATCHLIST = ["USTEC", "US500", "US30", "JP225", "XAUUSD", "BTCUSD", "UKOIL"]  # USOIL disponível via --assets

# Nomes alternativos usados por corretoras para o mesmo ativo.
ALIASES = {
    "USTEC": ["USTEC", "NAS100", "US100", "NDX100"],
    "US30": ["US30", "DJ30", "WS30"],
    "US500": ["US500", "SPX500", "SP500"],
    "JP225": ["JP225", "JPN225", "NIKKEI225", "N225"],
    "XAUUSD": ["XAUUSD", "GOLD"],
    "USOIL": ["USOIL", "WTI", "XTIUSD"],
    "UKOIL": ["UKOIL", "BRENT", "XBRUSD"],
    "BTCUSD": ["BTCUSD"],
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
    # ativo fora da lista: trata como CFD do dia CME, sem pregão principal
    return AssetProfile(key, key, "outro", CME_DAY, None, False, 15, api=True)
