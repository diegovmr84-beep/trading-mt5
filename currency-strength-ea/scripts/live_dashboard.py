"""Dashboard ao vivo para scalping: servidor local (http://127.0.0.1:8765).

Uso:

    python -m scripts.live_dashboard                   # Trader API da Exness (padrão) + conta
    python -m scripts.live_dashboard --source mt5      # MT5 aberto (Windows): inclui índices
    python -m scripts.live_dashboard --demo            # dado SINTÉTICO, só para ver a tela

Ativos padrão (todos em tempo real na fonte pública): XAUUSD, XAGUSD, UKOIL, BTCUSD, ETHUSD, DXY,
USTEC, US500, US30, JP225, HK50 (o nome na corretora, com ou sem sufixo "m", é descoberto sozinho).
Pares de moedas e CHINA50 via --assets.
Índices (USTEC, US30, US500, JP225) e USOIL via --assets, só com --source mt5.
BTC e ETH ganham fluxo real (agressão, baleias, funding, open interest) da OKX, dado público.

Depende de numpy/pandas/requests; a fonte Exness também de cryptography e websocket-client. Escuta
só em 127.0.0.1 por padrão: o dashboard não fica exposto na rede.

Endpoints:
    GET  /                 a página
    GET  /api/snapshot     último snapshot (JSON)
    GET  /api/stream       Server-Sent Events, um snapshot por ciclo
    GET  /api/journal      últimos registros do diário
    POST /api/journal      registra uma entrada com o estado do mercado no momento
    POST /api/actual       valor divulgado de uma notícia {release_id, title, actual} (vazio apaga)
    POST /api/settings     preferências do painel {stop_k: 1|2|3}
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from src.live_engine import Engine  # noqa: E402
from src.live_assets import DEFAULT_WATCHLIST  # noqa: E402
from src.live_source import DemoSource, ExnessSource, MT5Source  # noqa: E402

PAGE = ROOT / "dashboard" / "index.html"

JOURNAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    note TEXT,
    demo INTEGER NOT NULL,
    market_state TEXT NOT NULL,   -- JSON: a linha do símbolo + alertas no instante
    result_r REAL                 -- preencher depois (resultado em R: +1, -1, ...)
);
"""


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.snapshot: dict | None = None
        self.payload: bytes = b"{}"
        self.seq = 0
        self.error: str | None = None

    def publish(self, snap: dict) -> None:
        data = json.dumps(snap, ensure_ascii=False).encode("utf-8")
        with self.cond:
            self.snapshot, self.payload, self.error = snap, data, None
            self.seq += 1
            self.cond.notify_all()


def journal_conn(db_path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.executescript(JOURNAL_SCHEMA)
    return conn


def make_handler(state: State, db_path: str, ctx: dict | None = None):
    """ctx["engine"] é preenchido depois que o motor sobe (o servidor sobe antes)."""
    ctx = ctx if ctx is not None else {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # silencioso: o SSE gera muita linha
            return

        def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/snapshot":
                with state.lock:
                    body = state.payload
                self._send(200, body)
            elif path == "/api/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                seen = -1
                try:
                    while True:
                        with state.cond:
                            state.cond.wait_for(lambda: state.seq != seen, timeout=15)
                            payload, seq = state.payload, state.seq
                        if seq == seen:
                            self.wfile.write(b": ping\n\n")
                        else:
                            self.wfile.write(b"data: " + payload + b"\n\n")
                            seen = seq
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
            elif path == "/api/journal":
                conn = journal_conn(db_path)
                rows = conn.execute("SELECT id, ts_utc, symbol, side, note, demo, result_r FROM live_journal ORDER BY id DESC LIMIT 50").fetchall()
                conn.close()
                keys = ["id", "ts_utc", "symbol", "side", "note", "demo", "result_r"]
                self._send(200, json.dumps([dict(zip(keys, r)) for r in rows]).encode())
            else:
                self._send(404, b'{"error":"not found"}')

        def _engine_post(self, path: str):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(n) or b"{}")
                engine = ctx.get("engine")
                if engine is None:
                    raise ValueError("painel ainda iniciando, tente de novo em instantes")
                if path == "/api/actual":
                    res = engine.set_actual(str(req["release_id"]), str(req["title"]), str(req.get("actual") or "")[:40])
                else:
                    engine.set_stop_k(int(req["stop_k"]))
                    res = {"stop_k": engine.stop_k}
                self._send(200, json.dumps({"ok": True, **res}, ensure_ascii=False).encode())
            except (KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
                self._send(400, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode())

        def do_POST(self):
            path = self.path.split("?")[0]
            if path in ("/api/actual", "/api/settings"):
                self._engine_post(path)
                return
            if path != "/api/journal":
                self._send(404, b'{"error":"not found"}')
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(n) or b"{}")
                symbol, side = str(req["symbol"]), str(req["side"])
                if side not in ("buy", "sell"):
                    raise ValueError("side deve ser buy ou sell")
                with state.lock:
                    snap = state.snapshot or {}
                row = next((r for r in snap.get("rows", []) if r.get("symbol") == symbol), None)
                if row is None:
                    raise ValueError(f"símbolo fora do snapshot: {symbol}")
                market = {
                    "row": {k: v for k, v in row.items() if k not in ("spark", "hourly_profile", "cvd_30m")},
                    "alerts": [a for a in snap.get("alerts", []) if a.get("symbol") in (None, symbol)],
                    "clock": snap.get("clock"),
                    "account_day": (snap.get("account") or {}).get("day"),
                }
                conn = journal_conn(db_path)
                with conn:
                    cur = conn.execute(
                        "INSERT INTO live_journal (ts_utc, symbol, side, note, demo, market_state) VALUES (?, ?, ?, ?, ?, ?)",
                        (snap.get("generated_utc"), symbol, side, str(req.get("note") or "")[:500], int(bool(snap.get("demo"))), json.dumps(market, ensure_ascii=False)),
                    )
                conn.close()
                self._send(200, json.dumps({"ok": True, "id": cur.lastrowid}).encode())
            except (KeyError, ValueError, json.JSONDecodeError) as exc:
                self._send(400, json.dumps({"ok": False, "error": str(exc)}).encode())

    return Handler


def run_loop(engine: Engine, state: State, interval: float) -> None:
    while True:
        t0 = time.monotonic()
        try:
            state.publish(engine.snapshot())
        except Exception:
            state.error = traceback.format_exc()
            print(state.error, file=sys.stderr)
        time.sleep(max(0.2, interval - (time.monotonic() - t0)))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", choices=["auto", "public", "mt5", "exness", "demo"], default=os.environ.get("LIVE_SOURCE", "auto"),
                    help="auto (padrão): exness se as variáveis EXNESS_* existirem, senão public. public: OKX + Yahoo, sem conta e sem chave. exness: Trader API. mt5: terminal no Windows (inclui índices). demo: sintético")
    ap.add_argument("--demo", action="store_true", help="atalho para --source demo")
    ap.add_argument("--spreads", default=os.environ.get("LIVE_SPREADS", ""),
                    help="fonte pública: spread da sua conta por ativo, ex. EURUSD=0.9,XAUUSD=0.25 (pips nas moedas; preço nos demais)")
    ap.add_argument("--assets", default=os.environ.get("LIVE_ASSETS", ",".join(DEFAULT_WATCHLIST)),
                    help="ativos separados por vírgula, SEM sufixo (o nome na corretora é descoberto sozinho)")
    ap.add_argument("--no-okx", action="store_true", help="não buscar o fluxo real de BTC/ETH na OKX")
    ap.add_argument("--daily-loss", type=float, default=float(os.environ.get("LIVE_DAILY_LOSS", "0") or 0),
                    help="limite de perda do dia, na moeda da conta (0 = sem limite)")
    ap.add_argument("--max-trades", type=int, default=int(os.environ.get("LIVE_MAX_TRADES", "0") or 0), help="máximo de trades por dia (0 = sem limite)")
    ap.add_argument("--account-day-tz", default=os.environ.get("LIVE_ACCOUNT_DAY_TZ", "BRT"), choices=["BRT", "UTC", "NY", "LON", "TKY"],
                    help="fuso em que o 'dia' da conta começa à meia-noite (padrão: Brasília)")
    ap.add_argument("--interval", type=float, default=2.0, help="segundos entre atualizações")
    ap.add_argument("--slow-every", type=float, default=60.0, help="segundos entre recálculos pesados")
    ap.add_argument("--no-calendar", action="store_true", help="não busca a agenda econômica nem grava estudos")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    source = "demo" if args.demo else args.source
    if source == "auto":
        source = "exness" if all(os.environ.get(k) for k in ("EXNESS_API_KEY", "EXNESS_PRIVATE_KEY_FILE", "EXNESS_GATEWAY", "EXNESS_ACCOUNT_ID")) else "public"
    keys = [k.strip().upper() for k in args.assets.split(",") if k.strip()]

    state = State()
    ctx: dict = {}
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state, config.DB_PATH, ctx))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://{args.host}:{args.port}"

    crypto = {}
    if not args.no_okx and source != "demo":
        from src.crypto_flow import okx_flows_for

        crypto = okx_flows_for(keys)
        for f in crypto.values():
            f.start()
    # agenda econômica + estudos que acumulam no banco local (no demo nada é gravado)
    from src.econ_calendar import EconCalendar
    from src.news_study import NewsStudy, backfill_long
    from src.study_store import StudyStore

    store = None if source == "demo" or args.no_calendar else StudyStore(config.DB_PATH)
    calendar = None if args.no_calendar else EconCalendar(store=store).start()
    news = None if source == "demo" or args.no_calendar else NewsStudy(store=store, watch=keys)
    opts = dict(slow_every_s=args.slow_every, crypto_flow=crypto, daily_loss_limit=args.daily_loss or None,
                max_trades=args.max_trades or None, account_day_tz=args.account_day_tz,
                calendar=calendar, news=news, store=store)

    def start_backfill(engine: Engine) -> None:
        if news is None:
            return
        keys_ok = [k for k, _ in engine.watch]
        threading.Thread(target=lambda: (time.sleep(90), backfill_long(news, calendar, engine.src, keys_ok, store)),
                         daemon=True, name="news-backfill").start()

    def report(engine: Engine) -> None:
        ctx["engine"] = engine
        if engine.missing:
            print(f"Aviso: não encontrados nesta fonte: {', '.join(engine.missing)}")
        print("Ativos: " + ", ".join(f"{k}={s}" for k, s in engine.watch))
        print(f"Dashboard em {url}")

    if source == "demo":
        engine = Engine(DemoSource(), keys, **opts)
        print("[DEMO] dados SINTÉTICOS — não use para operar.")
        report(engine)
        run_loop(engine, state, args.interval)
        return

    if source == "public":
        from src.public_source import PublicSource, parse_spreads

        print("Fonte pública: OKX (ouro, prata, cripto, WTI) + Yahoo (moedas, Brent). Sem dados da conta; spread estimado.")
        src = PublicSource(spreads=parse_spreads(args.spreads))
        engine = Engine(src, keys, **opts)
        report(engine)
        start_backfill(engine)
        run_loop(engine, state, args.interval)
        return

    if source == "exness":
        from src.exness_api import ExnessClient

        client = ExnessClient.from_env(cache_dir=os.path.dirname(config.DB_PATH))
        engine = Engine(ExnessSource(client), keys, **opts)
        no_api = [k for k in engine.missing if k in ("USTEC", "US30", "US500", "JP225")]
        if no_api:
            print(f"A Trader API da Exness não cobre índices ({', '.join(no_api)}): para eles use --source mt5.")
        report(engine)
        start_backfill(engine)
        run_loop(engine, state, args.interval)
        return

    from src.mt5_connector import connect

    with connect() as mt5:
        engine = Engine(MT5Source(mt5), keys, suffix=config.MT5_SYMBOL_SUFFIX, **opts)
        print(f"MT5 conectado ({engine.src.account.get('server')}).")
        report(engine)
        run_loop(engine, state, args.interval)


if __name__ == "__main__":
    main()
