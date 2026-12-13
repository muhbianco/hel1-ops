"""Filter for what the WuzAPI answers: only status, names and the pairing code get out.

`wuzapi-ca.sh` pipes every response through here before anything reaches the terminal (and so the
chat). The admin list carries every session's token, `/admin/users` POST echoes the token it was
given, `/session/connect` echoes the webhook URL (which may carry a query secret). None of that may
be printed. The pairing code is the exception: it is short-lived and has to be typed on the phone.

Usage: python3 wuzapi_safe.py <mode> < response.json
"""

from __future__ import annotations

import json
import sys
from urllib.parse import urlsplit

SAFE_KEYS = {"details", "events", "subscribe", "name"}


def mask_jid(value: object) -> str:
    user = str(value or "").split("@", 1)[0].split(":", 1)[0]
    return f"{user[:4]}...{user[-4:]}" if user else "-"


def clean_url(value: object) -> str:
    """Scheme, host and path only: query and userinfo may hold credentials."""
    if not value:
        return "-"
    parts = urlsplit(str(value))
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{parts.hostname or ''}{port}{parts.path}"


def summarize(mode: str, raw: str) -> list[str]:
    try:
        doc = json.loads(raw)
    except ValueError:
        return [f"resposta nao-JSON ({len(raw)} bytes)"]
    if not isinstance(doc, dict):
        return [f"resposta inesperada ({type(doc).__name__})"]
    if mode == "hmac-status":
        # GET /session/hmac/config answers without the envelope: {"hmac_key": "" | "***"}.
        return [f"hmac_configurado={bool(doc.get('hmac_key'))}"]
    if "data" not in doc and "success" not in doc:
        # Some 1.0.9 handlers (respondWithJSON) skip the envelope: {"Details": "..."}.
        doc = {"success": "error" not in doc, "code": None, "data": doc}
    ok, code, data = doc.get("success"), doc.get("code"), doc.get("data")
    if ok is False:
        # Respond() puts the error message in `error`, not `data`.
        return [f"success=False code={code} erro={_error_text(doc.get('error'))}"]

    if mode == "check":
        # POST /user/check -> "<IsInWhatsapp> <JID>", for `allow` (a JID is not a secret).
        users = data.get("Users") if isinstance(data, dict) else None
        first = users[0] if isinstance(users, list) and users and isinstance(users[0], dict) else {}
        return [f"{bool(first.get('IsInWhatsapp'))} {first.get('JID') or '-'}"]
    if mode == "lid":
        # GET /user/lid/{phone} -> "<lid>@lid" or "-", for `allow`.
        lid = data.get("lid") if isinstance(data, dict) else None
        return [str(lid) if lid else "-"]
    if mode == "users":
        rows = data if isinstance(data, list) else []
        return [
            f"sessao={u.get('name')} id={str(u.get('id'))[:8]} connected={u.get('connected')} "
            f"loggedIn={u.get('loggedIn')} jid={mask_jid(u.get('jid'))} "
            f"webhook={clean_url(u.get('webhook'))} events={u.get('events')}"
            for u in rows
            if isinstance(u, dict)
        ]
    if mode == "pair":
        link = data.get("LinkingCode") if isinstance(data, dict) else None
        if link:
            return [f"success={ok} LinkingCode={link}"]
        return [f"success={ok} code={code} sem codigo: {_error_text(data)}"]
    if mode == "status" and isinstance(data, dict):
        # GetStatus (1.0.9) answers in lowerCamelCase: connected / loggedIn.
        conn = data.get("connected", data.get("Connected"))
        logged = data.get("loggedIn", data.get("LoggedIn"))
        return [f"success={ok} Connected={conn} LoggedIn={logged}"]
    if isinstance(data, dict):
        keep: dict[str, object] = {k: v for k, v in data.items() if k.lower() in SAFE_KEYS}
        for key in ("webhook", "WebhookURL"):
            if key in data:
                keep["webhook"] = clean_url(data[key])
        return [f"success={ok} code={code} {keep}"]
    return [f"success={ok} code={code} {_error_text(data)}"]


def _error_text(data: object) -> str:
    # WuzAPI errors are a short string in `data`; anything else is never echoed whole.
    return data[:160] if isinstance(data, str) else type(data).__name__


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    lines = summarize(args[0], sys.stdin.read())
    print("\n".join(lines) if lines else "(vazio)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
