"""Cliente da Exness Trader API (somente leitura), conforme a documentação oficial
em https://www.exness-api.com (contrato `trading.public.yaml`).

Credenciais vêm SÓ do ambiente da sua máquina, nunca de arquivo versionado:

    EXNESS_API_KEY           identificador público da chave (começa com "exnsk")
    EXNESS_PRIVATE_KEY_FILE  caminho de um arquivo com a chave de assinatura:
                             - a string hex de 128 caracteres gerada pela Exness, ou
                             - um PEM PKCS#8 Ed25519 sem senha, se você gerou a sua
    EXNESS_GATEWAY           host do Gateway mostrado no widget DNS do Key Management
                             (ex.: https://api.exness.com)
    EXNESS_ACCOUNT_ID        número da conta de trading

Use uma chave **Trading Read-only**: o dashboard só lê. Com ela, mesmo que o
código tivesse um bug, a chave não consegue abrir nem fechar posição.

Assinatura (Authentication / request-signing): JSON com api_key,
idempotency_key, timestamp, sign_version, method, path (com query, sem host) e
body_hash (SHA-256 do corpo, base64url sem padding). EXN-DATA = esse JSON em
base64url; EXN-SIGN = assinatura Ed25519 dos MESMOS bytes, em base64url.

Cobertura: a documentação diz que market data e trading EXCLUEM índices e
ações. USTEC, US30, US500 e JP225 precisam do MT5.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import requests

UTC = timezone.utc
EMPTY_BODY_HASH = "47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU"


class ExnessAPIError(RuntimeError):
    def __init__(self, status: int, code: str | None, message: str):
        super().__init__(f"HTTP {status} {code or ''}: {message}")
        self.status, self.code = status, code


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def body_hash(body: bytes) -> str:
    return b64u(hashlib.sha256(body).digest())


_HEX = set("0123456789abcdefABCDEF")


def _describe_key_text(text: str, api_key: str | None) -> str:
    """Diagnóstico do arquivo da chave SEM revelar o conteúdo: só tamanho e formato."""
    t = text.strip()
    if t.startswith("{\\rtf"):
        return ("o arquivo foi salvo como texto formatado (RTF) pelo TextEdit. Abra-o, use "
                "Formatar > Converter em Texto Simples, cole só a chave e salve")
    if api_key and api_key.strip() and api_key.strip() in t:
        return "o arquivo contém o IDENTIFICADOR da API key; ele precisa conter a CHAVE PRIVADA (128 caracteres)"
    non_hex = sum(1 for ch in t if ch not in _HEX and not ch.isspace())
    parts = [f"{len(t)} caracteres (esperados 128 em hexadecimal: 0-9 e a-f)", f"{non_hex} caracteres fora de 0-9/a-f"]
    if ":" in t or "=" in t[:-2]:
        parts.append("parece ter um rótulo ou texto além da chave (ex.: 'Private key:'); deixe só a chave")
    if any(ord(ch) > 127 for ch in t):
        parts.append("há caracteres especiais (aspas curvas, acentos ou invisíveis) — cole como texto simples")
    return "; ".join(parts)


def _clean_hex(text: str) -> str:
    t = text.strip().lstrip("\ufeff")
    for ch in ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff"):
        t = t.replace(ch, "")
    t = t.strip().strip("'\"\u201c\u201d\u2018\u2019`").strip()
    if t[:2].lower() == "0x":
        t = t[2:]
    return "".join(t.split())  # quebras de linha/espaços no meio


def load_private_key(text: str, api_key: str | None = None):
    """Aceita a string hex de 128 caracteres da Exness (32 bytes de seed +
    32 bytes de chave pública), com ou sem `0x`, aspas ou quebras de linha,
    ou um PEM PKCS#8 Ed25519 sem senha. Erros descrevem o formato, nunca o conteúdo."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_private_key

    stripped = text.strip()
    if "-----BEGIN" in stripped:
        pem = stripped[stripped.index("-----BEGIN"):]
        key = load_pem_private_key(pem.encode(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("o PEM não é uma chave Ed25519")
        return key
    if not stripped:
        raise ValueError("o arquivo da chave está vazio: cole a chave privada e salve")
    t = _clean_hex(stripped)
    if not t or any(ch not in _HEX for ch in t):
        raise ValueError("chave privada em formato inesperado: " + _describe_key_text(text, api_key))
    if len(t) == 64:
        raw = bytes.fromhex(t)  # só a seed (32 bytes)
        return Ed25519PrivateKey.from_private_bytes(raw)
    if len(t) != 128:
        raise ValueError(f"chave hex com {len(t)} caracteres; a da Exness tem 128 (copie a chave inteira)")
    raw = bytes.fromhex(t)
    key = Ed25519PrivateKey.from_private_bytes(raw[:32])
    pub = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    if pub != raw[32:]:
        raise ValueError("os 64 caracteres finais não batem com a chave pública derivada dos 64 iniciais — chave incompleta ou alterada?")
    return key


class Signer:
    def __init__(self, api_key: str, private_key):
        self.api_key = api_key
        self.key = private_key

    def headers(self, method: str, path_with_query: str, body: bytes = b"", idempotency_key: str = "", ts_ms: int | None = None) -> dict:
        ts = int(time.time() * 1000) if ts_ms is None else ts_ms
        payload = {
            "api_key": self.api_key,
            "idempotency_key": idempotency_key,
            "timestamp": ts,
            "sign_version": 1,
            "method": method.upper(),
            "path": path_with_query,
            "body_hash": body_hash(body),
        }
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return {
            "EXN-API-KEY": self.api_key,
            "EXN-IDEMPOTENCY-KEY": idempotency_key,
            "EXN-TIMESTAMP": str(ts),
            "EXN-SIGN-VERSION": "1",
            "EXN-DATA": b64u(data),
            "EXN-SIGN": b64u(self.key.sign(data)),
        }


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class ExnessClient:
    def __init__(self, api_key: str, private_key, gateway: str, account_id: str, cache_dir: str | None = None, timeout: float = 10.0):
        self.signer = Signer(api_key, private_key)
        self.gateway = gateway.rstrip("/")
        if not self.gateway.startswith("http"):
            self.gateway = "https://" + self.gateway
        self.account_id = str(int(account_id))
        self.timeout = timeout
        self.http = requests.Session()
        self.cache_file = Path(cache_dir) / f"exness_access_point_{self.account_id}.json" if cache_dir else None
        self._ap: str | None = None
        self.calls = deque(maxlen=2000)  # instantes das chamadas, para medir consumo

    @classmethod
    def from_env(cls, cache_dir: str | None = None) -> "ExnessClient":
        missing = [k for k in ("EXNESS_API_KEY", "EXNESS_GATEWAY", "EXNESS_ACCOUNT_ID") if not os.environ.get(k)]
        key_file = os.environ.get("EXNESS_PRIVATE_KEY_FILE")
        if not key_file:
            missing.append("EXNESS_PRIVATE_KEY_FILE")
        if missing:
            raise RuntimeError("Faltam variáveis de ambiente para a API da Exness: " + ", ".join(missing) + " (ver src/exness_api.py)")
        key = load_private_key(Path(key_file).read_text(encoding="utf-8", errors="replace"), os.environ.get("EXNESS_API_KEY"))
        return cls(os.environ["EXNESS_API_KEY"], key, os.environ["EXNESS_GATEWAY"], os.environ["EXNESS_ACCOUNT_ID"], cache_dir)

    # -- HTTP assinado -----------------------------------------------------------------
    def _get(self, base: str, path: str, params: dict | None = None) -> dict:
        query = urlencode({k: v for k, v in (params or {}).items() if v is not None})
        pq = path + ("?" + query if query else "")
        for attempt in range(3):
            headers = self.signer.headers("GET", pq)  # timestamp/assinatura novos a cada tentativa
            self.calls.append(time.time())
            r = self.http.get(base + pq, headers=headers, timeout=self.timeout)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (503,) and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            try:
                err = r.json()
            except ValueError:
                err = {}
            raise ExnessAPIError(r.status_code, err.get("code"), err.get("error_message") or r.text[:200])
        raise ExnessAPIError(503, None, "indisponível")

    @property
    def access_point(self) -> str:
        if self._ap:
            return self._ap
        if self.cache_file and self.cache_file.exists():
            try:
                self._ap = json.loads(self.cache_file.read_text())["access_point"].rstrip("/")
                return self._ap
            except (ValueError, KeyError):
                pass
        res = self._get(self.gateway, "/v1/trading/access-point", {"account_id": self.account_id})
        self._ap = res["access_point"].rstrip("/")
        if not self._ap.startswith("http"):
            self._ap = "https://" + self._ap
        if self.cache_file:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            self.cache_file.write_text(json.dumps({"access_point": self._ap}))
        return self._ap

    def rediscover(self) -> None:
        self._ap = None
        if self.cache_file and self.cache_file.exists():
            self.cache_file.unlink()

    def get(self, path: str, params: dict | None = None) -> dict:
        try:
            return self._get(self.access_point, path, params)
        except requests.ConnectionError:
            self.rediscover()
            return self._get(self.access_point, path, params)

    # -- leituras ----------------------------------------------------------------------
    def account(self) -> dict:
        return self.get(f"/v1/configuration/accounts/{self.account_id}/account")

    def limits(self) -> dict:
        return self.get(f"/v1/configuration/accounts/{self.account_id}/limits")

    def instruments(self) -> list[str]:
        return self.get(f"/v1/configuration/accounts/{self.account_id}/instruments").get("instruments", [])

    def conditions(self, instrument: str) -> dict:
        return self.get(f"/v1/configuration/accounts/{self.account_id}/instruments/{instrument}/conditions")

    def candles(self, instrument: str, timeframe: str, frm: datetime, count: int | None = None, to: datetime | None = None, price_type: str = "bid") -> list[dict]:
        params = {"instrument": instrument, "price_type": price_type, "timeframe": timeframe, "from": _iso(frm)}
        if to is not None:
            params["to"] = _iso(to)
        else:
            params["count"] = count
        return self.get(f"/v1/market-data/accounts/{self.account_id}/candles", params).get("candles", [])

    def snapshot(self) -> dict:
        return self.get(f"/v1/trading/accounts/{self.account_id}/snapshot")

    def deals(self, frm: datetime, to: datetime | None = None, max_pages: int = 20) -> list[dict]:
        items, cursor = [], None
        for _ in range(max_pages):
            params = {"cursor": cursor, "limit": 200} if cursor else {"from": _iso(frm), "to": _iso(to) if to else None, "limit": 200}
            res = self.get(f"/v1/history/accounts/{self.account_id}/deals", params)
            items += res.get("items", [])
            cursor = res.get("next_cursor")
            if not res.get("has_more") or not cursor:
                break
        return items

    # -- WebSocket ---------------------------------------------------------------------
    def ws_url_and_headers(self, kind: str) -> tuple[str, list[str]]:
        path = f"/v1/server-events/accounts/{self.account_id}/ws/{kind}"
        host = urlsplit(self.access_point).netloc
        hdr = self.signer.headers("GET", path)
        return f"wss://{host}{path}", [f"{k}: {v}" for k, v in hdr.items()]


class ExnessStreams:
    """Duas conexões WebSocket em threads próprias, com reconexão (backoff,
    handshake novo e reinscrição a cada queda, como a documentação pede):

    - ticks: último bid/ask de cada instrumento + buffer de 30 min (a Exness
      pode limitar a 1 atualização a cada 500 ms por instrumento).
    - events: `account_state` (equity/margem ao vivo) e `hmr` (períodos de
      margem elevada que a Exness marca em volta de notícias fortes).
    """

    def __init__(self, client: ExnessClient, instruments: list[str], buffer_s: int = 1800):
        self.client = client
        self.instruments = instruments
        self.buffer_s = buffer_s
        self.lock = threading.Lock()
        self.last: dict[str, dict] = {}
        self.buf: dict[str, deque] = {i: deque() for i in instruments}
        self.account_state: dict | None = None
        self.hmr: dict[str, dict] = {}
        self.status = {"ticks": "desconectado", "events": "desconectado"}
        self.errors = deque(maxlen=20)
        self._stop = threading.Event()

    def start(self) -> None:
        for kind in ("ticks", "events"):
            threading.Thread(target=self._run, args=(kind,), daemon=True, name=f"exness-ws-{kind}").start()

    def stop(self) -> None:
        self._stop.set()

    def _subscriptions(self, kind: str) -> list[dict]:
        if kind == "ticks":
            return [{"id": "ticks-1", "subscribe": {"event": "ticks", "instruments": self.instruments}}]
        return [
            {"id": "acct-1", "subscribe": {"event": "account_state"}},
            {"id": "hmr-1", "subscribe": {"event": "hmr", "instruments": self.instruments}},
        ]

    def _run(self, kind: str) -> None:
        import websocket  # websocket-client

        backoff = 1.0
        while not self._stop.is_set():
            try:
                url, headers = self.client.ws_url_and_headers(kind)
                ws = websocket.create_connection(url, header=headers, timeout=30)
                self.status[kind] = "conectado"
                backoff = 1.0
                for msg in self._subscriptions(kind):
                    ws.send(json.dumps(msg))
                while not self._stop.is_set():
                    raw = ws.recv()
                    if not raw:
                        continue
                    self._handle(kind, json.loads(raw))
            except Exception as exc:  # queda de rede, handshake recusado, etc.
                self.status[kind] = f"reconectando ({type(exc).__name__})"
                self.errors.append(f"{datetime.now(UTC):%H:%M:%S} {kind}: {exc}")
                time.sleep(backoff)
                backoff = min(60.0, backoff * 2)

    def _handle(self, kind: str, msg) -> None:
        if isinstance(msg, list):
            for m in msg:
                self._handle(kind, m)
            return
        if not isinstance(msg, dict):
            return
        if "code" in msg and "error_message" in msg:
            self.errors.append(f"{kind}: {msg.get('code')} {msg.get('error_message')}")
            return
        if "instrument" in msg and "bid" in msg:
            self._on_tick(msg)
            return
        et = msg.get("event_type")
        payload = msg.get("payload", msg)
        with self.lock:
            if et == "account_state_event":
                self.account_state = (payload or {}).get("account_state")
            elif et == "trading_state_snapshot":
                self.account_state = payload.get("account_state", self.account_state)
            elif et == "hmr_snapshot":
                self.hmr = {str(p["period_id"]): p for p in payload.get("periods", [])}
            elif et == "hmr_update":
                for p in payload.get("upserted_periods", []):
                    self.hmr[str(p["period_id"])] = p
                for pid in payload.get("removed_period_ids", []):
                    self.hmr.pop(str(pid), None)
        for k in ("data", "tick", "ticks"):
            if isinstance(msg.get(k), (dict, list)):
                self._handle(kind, msg[k])

    def _on_tick(self, t: dict) -> None:
        inst = t["instrument"]
        try:
            ts = datetime.fromisoformat(str(t.get("timestamp")).replace("Z", "+00:00"))
        except ValueError:
            ts = datetime.now(UTC)
        ms = int(ts.timestamp() * 1000)
        with self.lock:
            self.last[inst] = {"bid": float(t["bid"]), "ask": float(t["ask"]), "time_utc": ts}
            b = self.buf.setdefault(inst, deque())
            b.append((ms, float(t["bid"]), float(t["ask"])))
            cutoff = ms - self.buffer_s * 1000
            while b and b[0][0] < cutoff:
                b.popleft()

    def tick(self, inst: str) -> dict | None:
        with self.lock:
            return dict(self.last[inst]) if inst in self.last else None

    def ticks(self, inst: str) -> list[tuple]:
        with self.lock:
            return list(self.buf.get(inst, ()))

    def hmr_periods(self) -> list[dict]:
        with self.lock:
            return list(self.hmr.values())
