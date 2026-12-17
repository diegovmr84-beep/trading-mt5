"""Memória dos estudos: agenda econômica, reações a notícias e validação ao vivo.

Fica no mesmo SQLite do diário (`data/currency_strength.db`, fora do git). É o que faz
os motores "aprenderem" com o tempo: cada semana de agenda, cada notícia medida e cada
veredito conferido ficam guardados e entram nas próximas contas.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone

from src import econ_calendar as ec

UTC = timezone.utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS econ_events (
    id TEXT PRIMARY KEY, utc TEXT NOT NULL, currency TEXT, category TEXT, impact TEXT, source TEXT, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS econ_events_utc ON econ_events(utc);
CREATE TABLE IF NOT EXISTS news_reactions (
    release_id TEXT NOT NULL, asset TEXT NOT NULL, utc TEXT NOT NULL, category TEXT NOT NULL, currency TEXT,
    label TEXT, origin TEXT, res TEXT NOT NULL,
    move_5 REAL, move_15 REAL, move_60 REAL, range_5 REAL, range_15 REAL, range_60 REAL, range_ratio_60 REAL,
    spike_dir INTEGER, follow_hit REAL, fade_hit REAL, retrace REAL, measured_utc TEXT,
    PRIMARY KEY (release_id, asset)
);
CREATE TABLE IF NOT EXISTS hit_forward (
    asset TEXT NOT NULL, ts_utc TEXT NOT NULL, side TEXT, p REAL, lo REAL, need REAL, n_eff REAL, verdict TEXT,
    condition TEXT, entry REAL, atr REAL, outcome REAL, resolved_utc TEXT, near_news INTEGER DEFAULT 0,
    PRIMARY KEY (asset, ts_utc)
);
CREATE TABLE IF NOT EXISTS hit_forward_k (
    asset TEXT NOT NULL, ts_utc TEXT NOT NULL, k INTEGER NOT NULL, side TEXT, p REAL, lo REAL, need REAL, n_eff REAL,
    verdict TEXT, condition TEXT, entry REAL, atr REAL, outcome REAL, resolved_utc TEXT, near_news INTEGER DEFAULT 0,
    PRIMARY KEY (asset, ts_utc, k)
);
CREATE TABLE IF NOT EXISTS econ_actuals (
    release_id TEXT NOT NULL, title TEXT NOT NULL, utc TEXT NOT NULL, currency TEXT, category TEXT,
    actual TEXT NOT NULL, value REAL, forecast TEXT, previous TEXT, surprise REAL, sign INTEGER, basis TEXT, entered_utc TEXT,
    PRIMARY KEY (release_id, title)
);
CREATE TABLE IF NOT EXISTS study_meta (k TEXT PRIMARY KEY, v TEXT);
"""

REACTION_COLS = ["move_5", "move_15", "move_60", "range_5", "range_15", "range_60", "range_ratio_60",
                 "spike_dir", "follow_hit", "fade_hit", "retrace", "up_15", "dn_15"]
ACTUAL_COLS = ["release_id", "title", "utc", "currency", "category", "actual", "value", "forecast", "previous",
               "surprise", "sign", "basis", "entered_utc"]


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dt(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


class StudyStore:
    def __init__(self, db_path: str):
        if db_path != ":memory:":
            os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self.conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            have = {r[1] for r in self.conn.execute("PRAGMA table_info(news_reactions)")}
            for c in ("up_15", "dn_15"):   # bancos de versões anteriores
                if c not in have:
                    self.conn.execute(f"ALTER TABLE news_reactions ADD COLUMN {c} REAL")
            # validação antiga (só stop de 1 ATR) passa para a tabela com o tamanho do stop
            self.conn.execute("INSERT OR IGNORE INTO hit_forward_k (asset, ts_utc, k, side, p, lo, need, n_eff, verdict, condition, "
                              "entry, atr, outcome, resolved_utc, near_news) SELECT asset, ts_utc, 1, side, p, lo, need, n_eff, verdict, "
                              "condition, entry, atr, outcome, resolved_utc, near_news FROM hit_forward")
            self.conn.commit()

    # -- meta -----------------------------------------------------------------------
    def meta_get(self, k: str) -> str | None:
        with self.lock:
            r = self.conn.execute("SELECT v FROM study_meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else None

    def meta_set(self, k: str, v: str) -> None:
        with self.lock:
            self.conn.execute("INSERT OR REPLACE INTO study_meta (k, v) VALUES (?, ?)", (k, v))
            self.conn.commit()

    # -- agenda ---------------------------------------------------------------------
    def save_events(self, evs: list[dict]) -> None:
        with self.lock:
            self.conn.executemany(
                "INSERT OR REPLACE INTO econ_events (id, utc, currency, category, impact, source, data) VALUES (?,?,?,?,?,?,?)",
                [(e["id"], _iso(e["utc"]), e["currency"], e["category"], e["impact"], e["source"], ec.event_to_json(e)) for e in evs])
            self.conn.commit()

    def load_events(self) -> list[dict]:
        with self.lock:
            rows = self.conn.execute("SELECT data FROM econ_events").fetchall()
        out = []
        for (d,) in rows:
            try:
                out.append(ec.event_from_json(d))
            except (ValueError, KeyError):
                continue
        return out

    # -- reações ----------------------------------------------------------------------
    def measured_ids(self) -> dict[tuple[str, str], str]:
        """(release, ativo) -> resolução. "M5-" = medida no M5 por versão antiga, sem o recuo por lado:
        é medida de novo se o M5 daquela hora ainda estiver disponível."""
        with self.lock:
            rows = self.conn.execute("SELECT release_id, asset, res, up_15 FROM news_reactions").fetchall()
        return {(r, a): ("M5-" if res == "M5" and up is None else res) for r, a, res, up in rows}

    def save_reaction(self, rel: dict, asset: str, origin: str, res: str, m: dict) -> None:
        with self.lock:
            self.conn.execute(
                f"INSERT OR REPLACE INTO news_reactions (release_id, asset, utc, category, currency, label, origin, res, "
                f"{', '.join(REACTION_COLS)}, measured_utc) VALUES ({', '.join(['?'] * (9 + len(REACTION_COLS)))})",
                (rel["id"], asset, _iso(rel["utc"]), rel["category"], rel["currency"], rel.get("label"), origin, res,
                 *[m.get(c) for c in REACTION_COLS], _iso(datetime.now(UTC))))
            self.conn.commit()

    def reactions(self) -> list[dict]:
        with self.lock:
            cur = self.conn.execute(f"SELECT release_id, asset, utc, category, currency, label, origin, res, "
                                    f"{', '.join(REACTION_COLS)} FROM news_reactions")
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

    # -- validação ao vivo --------------------------------------------------------------
    def log_hit(self, asset: str, ts: datetime, k: int, hit: dict, entry: float, atr: float, near_news: bool) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO hit_forward_k (asset, ts_utc, k, side, p, lo, need, n_eff, verdict, condition, entry, atr, near_news) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (asset, _iso(ts), int(k), hit["side"], hit["p"], hit["lo"], hit["need"], hit["n_eff"], hit["verdict"],
                 hit.get("condition"), entry, atr, int(bool(near_news))))
            self.conn.commit()

    def pending_hits(self, asset: str) -> list[dict]:
        with self.lock:
            cur = self.conn.execute("SELECT ts_utc, k, side, entry, atr FROM hit_forward_k WHERE asset=? AND outcome IS NULL "
                                    "AND resolved_utc IS NULL", (asset,))
            return [{"ts": _dt(t), "k": k, "side": s, "entry": e, "atr": a} for t, k, s, e, a in cur.fetchall()]

    def resolve_hit(self, asset: str, ts: datetime, k: int, outcome: float | None) -> None:
        with self.lock:
            self.conn.execute("UPDATE hit_forward_k SET outcome=?, resolved_utc=? WHERE asset=? AND ts_utc=? AND k=?",
                              (outcome, _iso(datetime.now(UTC)), asset, _iso(ts), int(k)))
            self.conn.commit()

    def hit_rows(self) -> list[dict]:
        with self.lock:
            cur = self.conn.execute("SELECT asset, ts_utc, k, side, p, need, verdict, outcome, near_news FROM hit_forward_k")
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

    # -- valores divulgados (digitados no painel) ------------------------------------------
    def save_actual(self, row: dict) -> None:
        with self.lock:
            self.conn.execute(f"INSERT OR REPLACE INTO econ_actuals ({', '.join(ACTUAL_COLS)}) VALUES ({', '.join(['?'] * len(ACTUAL_COLS))})",
                              tuple(_iso(row[c]) if c in ("utc", "entered_utc") else row.get(c) for c in ACTUAL_COLS))
            self.conn.commit()

    def delete_actual(self, release_id: str, title: str) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM econ_actuals WHERE release_id=? AND title=?", (release_id, title))
            self.conn.commit()

    def actuals(self) -> list[dict]:
        with self.lock:
            cur = self.conn.execute(f"SELECT {', '.join(ACTUAL_COLS)} FROM econ_actuals")
            return [dict(zip(ACTUAL_COLS, r)) for r in cur.fetchall()]
