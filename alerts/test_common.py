"""O carteiro dos alertas: só é "enviado" o que o n8n confirmou."""

from __future__ import annotations

import json
import pathlib
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from alerts import common  # noqa: E402


class Hook(BaseHTTPRequestHandler):
    answer: tuple[int, dict[str, str], bytes] = (200, {}, b"")
    raw: bytes = b""
    seen: list = []

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Hook.seen.append((self.path, self.headers["Authorization"], json.loads(body)))
        self.reply(*Hook.answer)

    def do_GET(self) -> None:
        Hook.seen.append((self.path, self.headers["Authorization"], None))
        self.reply(200, {}, b'{"ok": true}')

    def reply(self, status: int, headers: dict[str, str], body: bytes) -> None:
        if Hook.raw:
            self.wfile.write(Hook.raw)
            return
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        return


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch):
    server = HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Hook.seen, Hook.raw = [], b""
    settings = {
        "EMAIL_WEBHOOK_URL": f"http://127.0.0.1:{server.server_port}/webhook/x",
        "EMAIL_WEBHOOK_SECRET": "senha",
        "ADMIN_ALERT_EMAIL": "dono@caixa.dev",
    }
    monkeypatch.setattr(common, "mail_settings", lambda: settings)
    yield Hook
    server.shutdown()
    server.server_close()


def test_send_posts_what_the_n8n_flow_validates(hook):
    hook.answer = (200, {}, b'{"ok": true}')
    common.send(common.Mail("assunto", "corpo"))
    [(path, auth, body)] = hook.seen
    assert (path, auth) == ("/webhook/x", "senha")
    assert body == {"type": "admin_alert", "to": "dono@caixa.dev", "subject": "assunto", "body_text": "corpo"}


@pytest.mark.parametrize(
    "answer",
    [
        (400, {}, b'{"ok": false}'),
        (500, {}, b""),
        (200, {}, b""),
        (200, {}, b"<html>"),
        (200, {}, b"[]"),
        (302, {"Location": "/outro"}, b""),
    ],
)
def test_anything_but_a_confirmation_is_a_failure(hook, answer):
    hook.answer = answer
    with pytest.raises(common.AlertError) as failure:
        common.send(common.Mail("a", "b"))
    assert "senha" not in str(failure.value)
    assert len(hook.seen) == 1, "não segue redirecionamento"


@pytest.mark.parametrize(
    "raw", [b"lixo\r\n\r\n", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nff\r\n{"]
)
def test_a_broken_answer_is_a_failure_not_a_crash(hook, raw: bytes):
    hook.raw = raw
    with pytest.raises(common.AlertError):
        common.send(common.Mail("a", "b"))


@pytest.mark.parametrize(
    "env",
    [
        [],
        ["EMAIL_WEBHOOK_URL=http://x", "EMAIL_WEBHOOK_SECRET=s", "ADMIN_ALERT_EMAIL=a@b"],
        ["EMAIL_WEBHOOK_URL=https://x", "EMAIL_WEBHOOK_SECRET=s", "ADMIN_ALERT_EMAIL="],
    ],
)
def test_incomplete_mail_settings_fail_loudly(monkeypatch: pytest.MonkeyPatch, env: list[str]):
    monkeypatch.setattr(common, "docker", lambda *args, **kwargs: json.dumps(env))
    with pytest.raises(common.AlertError):
        common.mail_settings()
