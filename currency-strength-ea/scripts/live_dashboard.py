"""Dashboard ao vivo para scalping: servidor local (http://127.0.0.1:8765).

Uso (Windows, terminal MT5 aberto e logado):

    set MT5_SYMBOL_SUFFIX=m
    python -m scripts.live_dashboard --symbols EURUSD,GBPUSD,USDJPY,XAUUSD

Sem MT5 (qualquer SO), para ver a tela com dado SINTÉTICO:

    python -m scripts.live_dashboard --demo

Só depende da biblioteca padrão + numpy/pandas (já no requirements). Escuta
só em 127.0.0.1 por padrão: o dashboard não fica exposto na rede.

Endpoints:
    GET  /                 a página
    GET  /api/snapshot     último snapshot (JSON)
    GET  /api/stream       Server-Sent Events, um snapshot por ciclo
    GET  /api/journal      últimos registros do diário
    POST /api/journal      registra uma entrada com o estado do mercado no momento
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
from src.live_source import DEMO_INDEX, DemoSource, MT5Source  # noqa: E402

PAGE = ROOT / "dashboard" / "index.html"
DEFAULT_SYMBOLS = "EURUSD,GBPUSD,USDJPY,AUDJPY,GBPJPY,EURJPY,AUDUSD,USDCAD,XAUUSD"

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


def make_handler(state: State, db_path: str):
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

        def do_POST(self):
            if self.path.split("?")[0] != "/api/journal":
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
                    "row": {k: v for k, v in row.items() if k not in ("spark", "hourly_profile")},
                    "alerts": [a for a in snap.get("alerts", []) if a.get("symbol") in (None, symbol)],
                    "clock": snap.get("clock"),
                    "strength": snap.get("strength"),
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
    ap.add_argument("--demo", action="store_true", help="dado sintético, sem MT5 (só para ver a tela)")
    ap.add_argument("--symbols", default=os.environ.get("LIVE_SYMBOLS", DEFAULT_SYMBOLS), help="lista separada por vírgula, SEM sufixo (o sufixo vem de MT5_SYMBOL_SUFFIX)")
    ap.add_argument("--raw-symbols", default="", help="símbolos usados exatamente como escritos (ex.: WIN$N,WDO$N numa corretora da B3)")
    ap.add_argument("--interval", type=float, default=2.0, help="segundos entre atualizações")
    ap.add_argument("--slow-every", type=float, default=60.0, help="segundos entre recálculos pesados (volume relativo, exaustão, força)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    suffix = "" if args.demo else config.MT5_SYMBOL_SUFFIX
    symbols = [s.strip().upper() + suffix for s in args.symbols.split(",") if s.strip()]
    symbols += [s.strip() for s in args.raw_symbols.split(",") if s.strip()]

    state = State()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state, config.DB_PATH))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://{args.host}:{args.port}"

    if args.demo:
        symbols = [s for s in symbols if s != "XAUUSD"] + [DEMO_INDEX]
        engine = Engine(DemoSource(), symbols, suffix="", slow_every_s=args.slow_every)
        print(f"[DEMO] dados SINTÉTICOS — não use para operar. Dashboard em {url}")
        run_loop(engine, state, args.interval)
        return

    from src.mt5_connector import connect

    with connect() as mt5:
        engine = Engine(MT5Source(mt5), symbols, suffix=suffix, slow_every_s=args.slow_every)
        if engine.missing:
            print(f"Aviso: símbolos não encontrados na corretora: {', '.join(engine.missing)} (confira MT5_SYMBOL_SUFFIX / list_symbols)")
        print(f"MT5 conectado ({engine.src.account.get('server')}). Dashboard em {url}")
        run_loop(engine, state, args.interval)


if __name__ == "__main__":
    main()
