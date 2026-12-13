"""Filter between the POC's WuzAPI and the POC server: only allowlisted chats leave hel1.

The POC pairs the owner's personal number. WuzAPI 1.0.9 has no sender filter: every message the
owner receives or sends (family, clients, every group) becomes a webhook. This relay is the
webhook target instead of the POC, on the stack's private network:

- checks the WuzAPI signature (`x-hmac-signature`, HMAC-SHA256 hex of the raw body, inbound key);
- drops groups, broadcasts, status and newsletters;
- forwards only 1:1 chats whose counterpart is in `RELAY_ALLOWED_PHONES` (incoming, and the
  owner's own messages in those chats, so the POC can go quiet while he answers by hand);
- WhatsApp addresses most 1:1 chats by LID (`<n>@lid`), often with `SenderAlt`/`RecipientAlt`
  empty, so no phone in the event. `RELAY_ALLOWED_LIDS` (`lid=phone` pairs, resolved on hel1 by
  `wuzapi-ca.sh allow` from the WuzAPI store) says which LIDs belong to allowlisted numbers; when
  one of them is the only clue, the empty Alt field is filled with the phone JID for the POC;
- forwards the body otherwise unchanged, re-signed with the outbound key the POC holds, over
  HTTPS with certificate verification (the WuzAPI 1.0.9 webhook client skips it), no redirects.

Nothing is stored. Logs carry the decision, the message id and the last 4 digits only: never text.
Empty allowlist or empty target means nothing leaves (fail closed).

Stdlib only, on purpose: one file, no dependency to keep up to date.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import signal
import ssl
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("relay")

IGNORED_CHAT_SUFFIXES = ("@g.us", "@broadcast", "@newsletter")
PHONE_SERVER = "@s.whatsapp.net"
LID_SERVER = "@lid"
MAX_BODY_BYTES = 4 * 1024 * 1024  # media is off (-skipmedia); a text event is a few KB
MIN_KEY_LEN = 32


# ---------- phones ----------


def digits(value: object) -> str:
    return re.sub(r"\D", "", str(value or ""))


def br_variants(raw: str) -> set[str]:
    """Same number with and without the BR mobile 9th digit (the JID often comes without it).

    Anything that is not a plausible BR number (DDD 11-99, mobile 9xxxxxxxx, 8-digit 2-9xxxxxxx)
    gives an empty set, so it can never match the allowlist by accident.
    """
    d = digits(raw)
    if not (d.startswith("55") and len(d) in (12, 13)):
        if len(d) not in (10, 11):
            return set()
        d = "55" + d
    ddd, local = d[2:4], d[4:]
    if "0" in ddd:
        return set()
    if len(local) == 9:
        return {d, d[:4] + local[1:]} if local[0] == "9" else set()
    if local[0] not in "23456789":
        return set()
    return {d, d[:4] + "9" + local} if local[0] in "6789" else {d}


def parse_allowlist(raw: str) -> frozenset[str]:
    allowed: set[str] = set()
    for item in re.split(r"[,\s;]+", raw or ""):
        if item:
            allowed |= br_variants(item)
    return frozenset(allowed)


def parse_lid_map(raw: str, allowed: frozenset[str]) -> dict[str, str]:
    """`lid=phone` pairs -> {lid user: phone}. A pair whose phone is not on the allowlist is
    ignored: this map can only name numbers the allowlist already lets through."""
    lids: dict[str, str] = {}
    for item in re.split(r"[,\s;]+", raw or ""):
        lid, sep, phone = item.partition("=")
        if sep and re.fullmatch(r"\d{6,20}", lid) and br_variants(phone) & allowed:
            lids[lid] = digits(phone)
    return lids


def mask(phone: str | None) -> str:
    return f"...{phone[-4:]}" if phone else "-"


# ---------- decision ----------


@dataclass(frozen=True)
class Decision:
    forward: bool
    reason: str
    peer: str | None = None
    message_id: str = ""
    fill: tuple[str, str] | None = None  # (SenderAlt|RecipientAlt, phone JID) to add for the POC
    detail: str = ""  # shape of what was dropped (servers, IsFromMe): never a number


def _jid_phone(jid: object) -> str | None:
    """Phone digits of a `user[:device]@s.whatsapp.net` JID; None for @lid and anything else."""
    text = str(jid or "")
    if not text.endswith(PHONE_SERVER):
        return None
    return digits(text.split("@", 1)[0].split(":", 1)[0]) or None


def _lid_user(jid: object) -> str | None:
    text = str(jid or "")
    if not text.endswith(LID_SERVER):
        return None
    return text.split("@", 1)[0].split(":", 1)[0] or None


def _server(jid: object) -> str:
    text = str(jid or "")
    return text.rsplit("@", 1)[1] if "@" in text else "-"


def counterpart(info: dict, lids: dict[str, str] | None = None) -> tuple[str | None, tuple[str, str] | None]:
    """The other side of a 1:1 chat as a phone, and the Alt field to fill when only a LID said it.

    A phone in any of the JIDs wins. Otherwise a LID of an allowlisted number gives the phone,
    and the empty SenderAlt (incoming) / RecipientAlt (own message) is filled with it.
    """
    if info.get("IsFromMe"):
        candidates, alt = (info.get("Chat"), info.get("RecipientAlt")), "RecipientAlt"
    else:
        candidates, alt = (info.get("Sender"), info.get("SenderAlt"), info.get("Chat")), "SenderAlt"
    for jid in candidates:
        phone = _jid_phone(jid)
        if phone:
            return phone, None
    table = lids or {}
    for jid in candidates:
        lid = _lid_user(jid)
        if lid and lid in table:
            phone = table[lid]
            return phone, (None if info.get(alt) else (alt, phone + PHONE_SERVER))
    return None, None


def decode(raw: bytes, content_type: str) -> dict:
    if "application/x-www-form-urlencoded" in content_type.lower():
        form = urllib.parse.parse_qs(raw.decode("utf-8"))
        return json.loads((form.get("jsonData") or ["{}"])[0])
    return json.loads(raw or b"{}")


def decide(payload: dict, allowed: frozenset[str], lids: dict[str, str] | None = None) -> Decision:
    if payload.get("type") != "Message":
        return Decision(False, "tipo")
    event = payload.get("event")
    info = (event.get("Info") or {}) if isinstance(event, dict) else {}
    if not isinstance(info, dict):
        info = {}
    message_id = str(info.get("ID") or "")
    chat = str(info.get("Chat") or "")
    if info.get("IsGroup") or chat.endswith(IGNORED_CHAT_SUFFIXES):
        return Decision(False, "grupo", message_id=message_id)
    peer, fill = counterpart(info, lids)
    if peer is None:
        detail = f"fromme={bool(info.get('IsFromMe'))} chat=@{_server(chat)}"
        return Decision(False, "sem-telefone", message_id=message_id, detail=detail)
    if not (br_variants(peer) & allowed):
        return Decision(False, "fora-da-lista", peer, message_id)
    return Decision(True, "lista", peer, message_id, fill=fill)


def with_alt(payload: dict, alt: str, jid: str) -> bytes:
    """The event with the empty Alt field filled. Bytes change, so the POC must check our
    signature (it always does: the relay re-signs every body)."""
    patched = json.loads(json.dumps(payload))
    patched["event"]["Info"][alt] = jid
    return json.dumps(patched, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


# ---------- signatures ----------


def sign(key: bytes, body: bytes) -> str:
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def valid_signature(key: bytes, body: bytes, received: str | None) -> bool:
    received = (received or "").strip().lower()
    return bool(received) and hmac.compare_digest(received, sign(key, body))


# ---------- forwarding ----------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # a 3xx becomes an HTTPError: the body never follows a redirect


@dataclass(frozen=True)
class Forwarder:
    target_url: str
    key: bytes
    timeout: float = 10.0

    def __call__(self, body: bytes, content_type: str) -> int:
        request = urllib.request.Request(
            self.target_url,
            data=body,
            method="POST",
            headers={
                "Content-Type": content_type or "application/json",
                "x-hmac-signature": sign(self.key, body),
                "User-Agent": "wuzapi-ca-relay/1",
            },
        )
        opener = urllib.request.build_opener(
            _NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context())
        )
        try:
            with opener.open(request, timeout=self.timeout) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            return exc.code


# ---------- HTTP ----------


@dataclass(frozen=True)
class Settings:
    in_key: bytes
    allowed: frozenset[str]
    forward: Callable[[bytes, str], int] | None
    allowed_count: int = 0
    lids: dict[str, str] = field(default_factory=dict)


def load_settings(env: dict[str, str]) -> Settings:
    in_key = env.get("RELAY_IN_HMAC_KEY", "")
    out_key = env.get("RELAY_OUT_HMAC_KEY", "")
    if len(in_key) < MIN_KEY_LEN or len(out_key) < MIN_KEY_LEN:
        raise SystemExit("RELAY_IN_HMAC_KEY e RELAY_OUT_HMAC_KEY obrigatorias (>= 32 caracteres)")
    target = env.get("RELAY_TARGET_URL", "").strip()
    if target and urllib.parse.urlsplit(target).scheme != "https":
        raise SystemExit("RELAY_TARGET_URL precisa ser https://")
    timeout = float(env.get("RELAY_TIMEOUT_SECONDS", "10"))
    forward = Forwarder(target, out_key.encode(), timeout) if target else None
    raw_list = env.get("RELAY_ALLOWED_PHONES", "")
    count = sum(1 for item in re.split(r"[,\s;]+", raw_list) if br_variants(item))
    allowed = parse_allowlist(raw_list)
    lids = parse_lid_map(env.get("RELAY_ALLOWED_LIDS", ""), allowed)
    return Settings(in_key.encode(), allowed, forward, count, lids)


def make_handler(settings: Settings) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = 15  # seconds per socket read: a slow client cannot hold a thread forever
        server_version = "relay"
        sys_version = ""

        def log_message(self, format: str, *args: object) -> None:
            return  # access lines would add nothing the decision log does not have

        def _reply(self, status: int) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            self._reply(200 if self.path == "/health" else 404)

        def do_POST(self) -> None:
            if self.path != "/hook":
                return self._reply(404)
            length = self.headers.get("Content-Length")
            if length is None or not length.isdigit():
                return self._reply(411)
            if int(length) > MAX_BODY_BYTES:
                return self._reply(413)
            body = self.rfile.read(int(length))
            if not valid_signature(settings.in_key, body, self.headers.get("x-hmac-signature")):
                log.warning("decision=recusado reason=assinatura")
                return self._reply(401)
            content_type = self.headers.get("Content-Type", "application/json")
            try:
                payload = decode(body, content_type)
            except (ValueError, UnicodeDecodeError):
                log.warning("decision=recusado reason=corpo-invalido")
                return self._reply(400)
            self._reply(handle(settings, payload, body, content_type))

    return Handler


def handle(settings: Settings, payload: dict, body: bytes, content_type: str) -> int:
    """Status code for WuzAPI: 2xx ends it, 5xx makes it retry (3x, 5 s)."""
    decision = decide(payload, settings.allowed, settings.lids)
    line = f"id={decision.message_id or '-'} peer={mask(decision.peer)} reason={decision.reason}"
    if decision.detail:
        line += f" {decision.detail}"
    if not decision.forward:
        log.info("decision=descartado %s", line)
        return 204
    if settings.forward is None:
        log.info("decision=descartado %s destino=nenhum", line)
        return 204
    if decision.fill and "json" in content_type.lower():  # WEBHOOK_FORMAT=json: always
        body = with_alt(payload, *decision.fill)
        line += f" preenchido={decision.fill[0]}"
    try:
        status = settings.forward(body, content_type)
    except (OSError, ValueError) as exc:  # URLError, timeout, TLS failure are OSError
        log.error("decision=falhou %s erro=%s", line, type(exc).__name__)
        return 502
    if 200 <= status < 300:
        log.info("decision=entregue %s status=%s", line, status)
        return 200
    log.error("decision=recusado-pela-poc %s status=%s", line, status)
    # 4xx will not get better by retrying (bad signature, bad payload): stop here.
    return 502 if status >= 500 else 200


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(asctime)s %(levelname)s %(message)s")
    settings = load_settings(dict(os.environ))
    server = ThreadingHTTPServer(
        ("0.0.0.0", int(os.environ.get("RELAY_PORT", "8080"))), make_handler(settings)
    )
    server.daemon_threads = True

    def stop(*_: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info(
        "relay no ar: lista=%d numeros lids=%d destino=%s",
        settings.allowed_count,
        len(settings.lids),
        "configurado" if settings.forward else "nenhum",
    )
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
