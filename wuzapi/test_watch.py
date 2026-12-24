"""O alerta de queda do WhatsApp: quando avisa, quando cala e o que nunca pode vazar."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

SCRIPT = pathlib.Path(__file__).with_name("watch.py")
_spec = importlib.util.spec_from_file_location("wuzapi_watch", SCRIPT)
assert _spec and _spec.loader
watch = importlib.util.module_from_spec(_spec)
sys.modules["wuzapi_watch"] = watch  # dataclasses com anotação em texto procuram o módulo aqui
_spec.loader.exec_module(watch)

T0 = datetime(2026, 12, 24, 20, 42, tzinfo=UTC)
STEP = timedelta(minutes=5)
JID = "5584999990000@s.whatsapp.net"
TOKEN = "segredo-de-admin-0123456789"
SESSION_TOKEN = "token-da-sessao-abcdef"


def reading(ok: bool, *, key: str = "principal/@m", **extra: object) -> watch.Reading:
    return watch.Reading(key, "seu número", "os avisos", "wuzapi_wuzapi", ok=ok, **extra)


def client(ok: bool, **extra: object) -> watch.Reading:
    return reading(ok, key="principal/u9", required=False, **extra)


def play(
    entries: dict, steps: list, start: datetime = T0, step_time: timedelta = STEP
) -> list[tuple[int, str]]:
    """Roda uma leitura a cada 5 minutos, com todo e-mail saindo. Devolve (rodada, "down"|"back")."""
    out = []
    for i, step in enumerate(steps):
        now = start + step_time * i
        down, back = watch.evaluate(entries, [step], now)
        watch.mark_sent(entries, down, now, back=False)
        watch.mark_sent(entries, back, now, back=True)
        out += [(i, "down")] * len(down) + [(i, "back")] * len(back)
    return out


UP, DOWN = reading(True), reading(False)


# ------------------------------------------------------------------ quando avisa


def test_alerts_on_the_second_bad_reading_and_on_the_second_good_one():
    assert play({}, [UP, DOWN, DOWN, DOWN, UP, UP, UP]) == [(2, "down"), (5, "back")]


def test_a_blip_between_two_readings_is_silent():
    assert play({}, [DOWN, UP] * 100) == []


def test_two_checks_by_hand_in_a_row_do_not_alert():
    assert play({}, [DOWN] * 10, step_time=timedelta(seconds=5)) == []


def test_a_session_already_down_on_the_first_run_still_alerts():
    assert play({}, [DOWN, DOWN]) == [(1, "down")]


def test_reminds_once_a_day_and_then_stops():
    sent = play({}, [DOWN] * (12 * 24 * 12))
    assert len(sent) == 1 + watch.MAX_REMINDERS
    assert {b[0] - a[0] for a, b in zip(sent, sent[1:], strict=False)} == {24 * 12}


def test_a_flapping_session_alerts_at_most_once_an_hour():
    sent = play({}, [DOWN, DOWN, UP, UP] * (24 * 3))
    downs = [i for i, kind in sent if kind == "down"]
    assert downs and all(b - a >= 12 for a, b in zip(downs, downs[1:], strict=False))
    assert abs(len(downs) - (len(sent) - len(downs))) <= 1, "cada queda avisada tem no máximo uma volta"


def test_a_real_fall_right_after_a_recovery_is_delayed_not_lost():
    assert play({}, [DOWN, DOWN, UP, UP] + [DOWN] * 30) == [(1, "down"), (3, "back"), (13, "down")]


def test_mail_that_failed_is_retried_on_the_next_run():
    entries: dict = {}
    for i in range(3):
        down, _ = watch.evaluate(entries, [DOWN], T0 + STEP * i)
    assert down == ["principal/@m"], "sem mark_sent, a rodada seguinte tenta de novo"
    watch.mark_sent(entries, down, T0 + STEP * 2, back=False)
    got = [watch.evaluate(entries, [UP], T0 + STEP * i)[1] for i in (3, 4, 5)]
    assert got == [[], ["principal/@m"], ["principal/@m"]], "o aviso de volta também não se perde"


def test_a_client_session_nobody_paired_is_not_a_fall():
    assert play({}, [client(False, paired=False)] * 5) == []


def test_a_client_session_that_lost_its_pairing_is_a_fall():
    assert play({}, [client(True)] + [client(False, paired=False)] * 2) == [(2, "down")]


# ------------------------------------------------------------------ encerrada pela API


def test_ending_a_client_session_through_the_api_is_silent():
    entries: dict = {}
    assert play(entries, [client(True), client(False, cause=watch.API_LOGOUT)] + [client(False)] * 600) == []
    assert play(entries, [client(True), client(False), client(False)]) == [(2, "down")]


def test_ending_it_after_the_alert_stops_the_reminders():
    steps = [client(False)] * 2 + [client(False, cause=watch.API_LOGOUT)] + [client(False)] * (12 * 24 * 7)
    assert play({}, steps) == [(1, "down")]


@pytest.mark.parametrize("cause", ["outdated", watch.RETRIED])
def test_a_client_session_turned_back_on_that_fails_is_a_fall(cause: str):
    steps = [client(True), client(False, cause=watch.API_LOGOUT)] + [client(False)] * 48
    entries: dict = {}
    assert play(entries, steps) == []
    later = T0 + STEP * len(steps)
    assert play(entries, [client(False, cause=cause, turned_on=True)] * 3, start=later) == [(1, "down")]


def test_ending_our_own_session_through_the_api_still_alerts():
    assert play({}, [UP] + [reading(False, cause=watch.API_LOGOUT)] * 2) == [(2, "down")]


def test_the_first_cause_survives_a_restart_that_wipes_the_log():
    entries: dict = {}
    play(entries, [reading(False, cause="outdated"), DOWN, DOWN])
    assert entries["principal/@m"].cause == "outdated"


def test_a_deleted_client_session_leaves_the_state_silently():
    entries = {"principal": watch.Entry(), "principal/u1": watch.Entry(sent=1), "poc-ca/u1": watch.Entry()}
    watch.forget_missing(entries, "principal", ["principal"])
    assert set(entries) == {"principal", "poc-ca/u1"}


# ------------------------------------------------------------------ causa

STAMP = "2026-12-24 17:38:50 -03:00 "
START = (
    f"\x1b[90m{STAMP[:-1]}\x1b[0m \x1b[32mINFO\x1b[0m "
    f"\x1b[1mStarting websocket connection to Whatsapp\x1b[0m \x1b[36mjid=\x1b[0m{JID}"
)
ENDED = f"{STAMP}INFO Logged out jid={JID} role=wuzapi"


def cause_of(log: str) -> str:
    return watch.find_cause(log, JID)[0]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("\x1b[33mWARN\x1b[0m \x1b[1mClient outdated\x1b[0m \x1b[36mrole=\x1b[0mwuzapi", "outdated"),
        ('INFO Logged out reason="401: logged out from another device" role=wuzapi', "logged_out"),
        (f"INFO Logged out jid={JID} role=wuzapi", watch.API_LOGOUT),
        (f"INFO Disconnection successfull jid={JID} role=wuzapi", watch.API_LOGOUT),
        ("INFO Logged out jid=5511888880000@s.whatsapp.net role=wuzapi", ""),
        ("INFO Received StreamReplaced event role=wuzapi", "replaced"),
        ("ERROR Failed to connect to Whatsapp reason=x role=wuzapi", "refused"),
        ("ERROR Failed to connect to WhatsApp error=x role=wuzapi", "unreachable"),
        ("ERROR Failed to connect to WhatsApp after all retry attempts role=wuzapi", "unreachable"),
        ("WARN QR timeout killing channel role=wuzapi", "needs_pairing"),
        ("INFO QR pairing ok! role=wuzapi", ""),
        ("ERROR Stream error code=503 role=wuzapi", "stream_error"),
        ("INFO Media processed role=wuzapi", ""),
    ],
)
def test_find_cause(line: str, expected: str):
    assert cause_of(f"{START}\n{STAMP}{line}\n{STAMP}INFO Got API Request") == expected


@pytest.mark.parametrize(
    "line",
    [
        f'{STAMP}INFO Message received pushname="Logged out jid={JID}" role=wuzapi',
        f'{STAMP}INFO Message received pushname="INFO Logged out jid={JID}" role=wuzapi',
        f"Logged out jid={JID}",
        f"INFO Client outdated jid={JID}",
    ],
)
def test_text_inside_a_field_cannot_pose_as_a_message(line: str):
    assert cause_of(line) == ""


def lines(*messages: str) -> str:
    return "\n".join(STAMP + m for m in messages)


def test_another_session_does_not_wake_one_that_was_ended():
    """O log é do serviço inteiro, e a linha de causa não diz de quem é."""
    others = lines("WARN Client outdated", "WARN Keep alive timeout")
    assert watch.find_cause(f"{ENDED}\n{others}", JID) == (watch.API_LOGOUT, False)
    entries: dict = {}
    noise = client(False, cause="outdated", shared_log=True)
    assert play(entries, [client(False, cause=watch.API_LOGOUT)] + [noise] * 50) == []


def test_the_last_cause_wins_and_recovery_clears_only_connection_causes():
    assert cause_of(lines("WARN Keep alive timeout", "WARN Client outdated")) == "outdated"
    assert cause_of(lines("WARN Keep alive timeout", "INFO Keep alive restored")) == ""
    log = lines("WARN Client outdated", "INFO Successfully connected to WhatsApp attempt=1")
    assert cause_of(log) == "outdated"


def test_ended_and_turned_back_on_is_a_retry():
    device = "5584999990000:58@s.whatsapp.net"
    assert watch.find_cause(f"{ENDED}\n{START}", device) == (watch.RETRIED, True)
    assert watch.find_cause(f"{START}\n{ENDED}", device) == (watch.API_LOGOUT, False)


def test_every_cause_has_its_own_text():
    keys = [key for key, *_ in watch.CAUSES]
    assert len(set(keys)) == len(keys)
    for key, _, cause, action in watch.CAUSES:
        assert watch.CAUSE_TEXT[key] == (cause, action) and cause and action


# ------------------------------------------------------------------ e-mail


def test_mail_says_since_when_why_and_what_to_do():
    entries: dict = {}
    play(entries, [reading(False, cause="outdated")])
    mail = watch.compose(entries, ["principal/@m"], back=False)
    assert mail.subject == "WhatsApp caiu: seu número"
    assert "24/12 às 17h42" in mail.body
    assert "recusou a versão" in mail.body and "atualizar o WuzAPI" in mail.body
    assert "de propósito, apagar" not in mail.body and "outra sessão" not in mail.body


def test_client_session_mail_admits_what_it_does_not_know():
    entries: dict = {}
    play(entries, [client(False, cause="logged_out", shared_log=True)])
    body = watch.compose(entries, ["principal/u9"], back=False).body
    assert "pode ser de outra sessão" in body and "de propósito, apagar" in body


def test_reminder_and_recovery_have_their_own_subject():
    entries: dict = {}
    play(entries, [DOWN] * 2)
    assert watch.compose(entries, ["principal/@m"], back=False).subject.startswith("WhatsApp continua fora")
    assert watch.compose(entries, ["principal/@m"], back=True).subject.startswith("WhatsApp voltou")


def test_service_recovery_does_not_claim_whatsapp_is_back():
    entries: dict = {}
    play(entries, [reading(False, key="principal")] * 2)
    mail = watch.compose(entries, ["principal"], back=True)
    assert mail.subject.startswith("Serviço voltou") and "Se alguma sessão não entrar" in mail.body


def test_many_sessions_make_one_bounded_mail():
    entries: dict = {}
    many = [reading(False, key=f"principal/u{i}") for i in range(50)]
    for i in range(2):
        down, _ = watch.evaluate(entries, many, T0 + STEP * i)
    mail = watch.compose(entries, down, back=False)
    assert mail.subject == "WhatsApp caiu: 50 itens"
    assert mail.body.count("O que para") == watch.MAX_ITEMS_PER_MAIL and "E mais 30." in mail.body


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("loja 5584999990000\r\nBcc: x", "loja …0000Bcc x"),
        ("+55 84 99999-0000", "+…0000"),
        ("(84) 9 9999-0000", "…0000"),
        ("84/99999/0000", "…0000"),
        ("84_99999_0000", "…0000"),
        ("84–99999‑0000", "…0000"),
        ("84\u200b99999\u200b0000", "…0000"),
        ("loja 2 do centro", "loja 2 do centro"),
        ("", "sem nome"),
    ],
)
def test_a_phone_used_as_session_name_is_masked(name: str, shown: str):
    assert watch.clean_label(name) == shown


# ------------------------------------------------------------------ rodada inteira, com um Docker falso


class FakeDocker:
    def __init__(self) -> None:
        self.users: object = [
            {
                "id": "u1",
                "name": "megapromooz",
                "jid": JID,
                "token": SESSION_TOKEN,
                "loggedIn": True,
                "connected": True,
            }
        ]
        self.log = f"{START}\n{STAMP}WARN Client outdated role=wuzapi token={SESSION_TOKEN}\n"
        self.running = True
        self.argv: list[tuple[str, ...]] = []

    def __call__(self, *args: str, stdin: str | None = None) -> str:
        self.argv.append(args)
        if args[0] == "ps":
            return "abc123\n" if self.running else ""
        if args[0] == "inspect":
            return json.dumps([f"WUZAPI_ADMIN_TOKEN={TOKEN}", "WUZAPI_PORT=8080"])
        if args[0] == "exec":
            assert stdin and TOKEN in stdin
            return json.dumps({"code": 200, "data": self.users, "success": True})
        if args[0] == "logs":
            return self.log
        if args[0] == "service":
            return json.dumps(self.mail_env)
        raise AssertionError(args)

    mail_env = ["EMAIL_WEBHOOK_URL=https://x", "EMAIL_WEBHOOK_SECRET=s", "ADMIN_ALERT_EMAIL=a@b.dev"]


class World:
    """O relógio, o Docker e a caixa de entrada de uma sequência de rodadas."""

    def __init__(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.docker, self.now, self.mails = FakeDocker(), T0, []
        self.state, self.spare = tmp_path / "var" / "state.json", tmp_path / "run" / "reserva.json"
        world = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return world.now

        monkeypatch.setattr(watch, "docker", self.docker)
        monkeypatch.setattr(watch, "datetime", Clock)

    def user(self, **fields: object) -> None:
        self.docker.users[0].update(fields)

    def rounds(self, count: int, deliver=None, **options: object) -> list[int]:
        out = []
        for _ in range(count):
            out.append(
                watch.run(ONE, self.state, self.spare, deliver=deliver or self.mails.append, **options)
            )
            self.now += STEP
        return out

    @property
    def subjects(self) -> list[str]:
        return [m.subject for m in self.mails]


@pytest.fixture
def world(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


ONE = {"principal": watch.INSTANCES["principal"]}
FELL, CAME_BACK = "WhatsApp caiu: seu número, o dos robôs", "WhatsApp voltou: seu número, o dos robôs"


def test_full_run_alerts_and_leaks_nothing(world: World, capsys):
    world.rounds(1)
    world.user(loggedIn=False, connected=False)
    world.rounds(3)
    world.user(loggedIn=True, connected=True)
    assert world.rounds(3) == [0, 0, 0]
    assert world.subjects == [FELL, CAME_BACK]
    assert "recusou a versão" in world.mails[0].body
    printed = capsys.readouterr()
    everything = printed.out + printed.err + world.state.read_text(encoding="utf-8") + str(world.mails)
    for secret in (TOKEN, SESSION_TOKEN, JID.split("@")[0]):
        assert secret not in everything
    assert not any(TOKEN in arg for args in world.docker.argv for arg in args), "senha não passa por argv"


@pytest.mark.parametrize("fields", [{"connected": False}, {"loggedIn": False}, {"connected": None}])
def test_either_flag_off_is_a_fall(world: World, fields: dict):
    """`loggedIn` fica verdadeiro no whatsmeow quando só a rede cai."""
    world.user(**fields)
    world.rounds(3)
    assert world.subjects == [FELL]


@pytest.mark.parametrize("users", [[], [{"id": "novo", "name": "megapromooz", "jid": "", "loggedIn": False}]])
def test_our_session_missing_or_unpaired_is_a_fall(world: World, users: list):
    world.rounds(1)
    world.docker.users = users
    world.rounds(3)
    assert world.subjects == [FELL]
    assert "não existe mais no WuzAPI" in world.mails[0].body


def test_service_back_with_an_empty_database_is_not_good_news(world: World):
    world.rounds(1)
    world.docker.running = False
    world.rounds(3)
    world.docker.running, world.docker.users = True, []
    world.rounds(4)
    assert world.subjects == ["Serviço caiu: WuzAPI principal", FELL, "Serviço voltou: WuzAPI principal"]


def test_service_off_does_not_touch_the_sessions(world: World):
    world.rounds(1)
    world.docker.running = False
    world.rounds(3)
    assert world.subjects == ["Serviço caiu: WuzAPI principal"]
    assert "não está rodando" in world.mails[0].body
    assert "principal/@megapromooz" in watch.load_state(world.state, world.spare)


@pytest.mark.parametrize("bad", ["texto", None, [1], [{"name": "sem id"}]])
def test_strange_answer_is_an_outage_not_a_crash(world: World, bad: object):
    world.docker.users = bad
    world.rounds(2)
    assert world.subjects == ["Serviço caiu: WuzAPI principal"]


def test_failed_mail_makes_the_unit_fail_and_is_tried_again(world: World):
    world.user(loggedIn=False)
    tries = []

    def broken(mail: watch.Mail) -> None:
        tries.append(mail)
        raise watch.WatchError("n8n fora")

    assert world.rounds(4, deliver=broken) == [0, 1, 1, 1]
    assert len(tries) == 3
    assert world.rounds(1) == [0] and world.subjects == [FELL]


def test_missing_mail_settings_fail_before_any_fall(world: World):
    world.docker.mail_env = ["EMAIL_WEBHOOK_URL=https://x"]
    assert world.rounds(2) == [1, 1]
    assert world.rounds(1, dry_run=True) == [1]


def test_dry_run_neither_sends_nor_saves(world: World):
    world.docker.running = False
    world.rounds(3, dry_run=True)
    assert not world.mails and not world.state.exists() and not world.spare.exists()


@pytest.mark.parametrize(
    "content",
    ["{", "[]", '{"entries": {"principal/@megapromooz": {"since": "x"}}}', '{"entries": {"a": {"novo": 1}}}'],
)
def test_broken_state_file_does_not_silence_the_alert(world: World, content: str):
    world.state.parent.mkdir()
    world.state.write_text(content, encoding="utf-8")
    world.user(loggedIn=False)
    world.rounds(3)
    assert world.subjects == [FELL]


@pytest.mark.parametrize("full_from", [0, 2])
def test_a_full_disk_neither_silences_nor_repeats_the_alert(world: World, monkeypatch, full_from: int):
    real = watch.write_state

    def write(path: pathlib.Path, entries: dict) -> None:
        if path == world.state:
            raise OSError(28, "No space left on device")
        real(path, entries)

    world.rounds(1)
    world.user(loggedIn=False)
    world.rounds(full_from // 2)
    monkeypatch.setattr(watch, "write_state", write)
    assert set(world.rounds(12)) == {1}, "o unit falha para o disco aparecer"
    assert world.subjects == [FELL]
    monkeypatch.setattr(watch, "write_state", real)
    world.user(loggedIn=True)
    assert world.rounds(3) == [0, 0, 0]
    assert world.subjects == [FELL, CAME_BACK] and not world.spare.exists()


def test_rehearsal_cannot_touch_the_real_state():
    with pytest.raises(SystemExit):
        watch.main(["--instance", "ensaio=wz-lab"])


def test_dry_run_does_not_take_the_lock(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(watch, "docker", FakeDocker())
    state = tmp_path / "x" / "state.json"
    assert watch.main(["--dry-run", "--instance", "ensaio=wz-lab", "--state", str(state)]) == 0
    assert not state.parent.exists()


# ------------------------------------------------------------------ webhook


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
    monkeypatch.setattr(watch, "mail_settings", lambda: settings)
    yield Hook
    server.shutdown()
    server.server_close()


def test_send_posts_what_the_n8n_flow_validates(hook):
    hook.answer = (200, {}, b'{"ok": true}')
    watch.send(watch.Mail("assunto", "corpo"))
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
    with pytest.raises(watch.WatchError) as failure:
        watch.send(watch.Mail("a", "b"))
    assert "senha" not in str(failure.value)
    assert len(hook.seen) == 1, "não segue redirecionamento"


@pytest.mark.parametrize(
    "raw", [b"lixo\r\n\r\n", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nff\r\n{"]
)
def test_a_broken_answer_is_a_failure_not_a_crash(hook, raw: bytes):
    hook.raw = raw
    with pytest.raises(watch.WatchError):
        watch.send(watch.Mail("a", "b"))


@pytest.mark.parametrize(
    "env",
    [
        [],
        ["EMAIL_WEBHOOK_URL=http://x", "EMAIL_WEBHOOK_SECRET=s", "ADMIN_ALERT_EMAIL=a@b"],
        ["EMAIL_WEBHOOK_URL=https://x", "EMAIL_WEBHOOK_SECRET=s", "ADMIN_ALERT_EMAIL="],
    ],
)
def test_incomplete_mail_settings_fail_loudly(monkeypatch: pytest.MonkeyPatch, env: list[str]):
    monkeypatch.setattr(watch, "docker", lambda *args, **kwargs: json.dumps(env))
    with pytest.raises(watch.WatchError):
        watch.mail_settings()
