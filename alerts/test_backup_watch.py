"""O aviso de backup: silêncio só quando há um backup completo desta noite."""

from __future__ import annotations

import functools
import pathlib
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from alerts import backup_watch as bw  # noqa: E402

STORES, PLATFORM = bw.JOBS
NOW = datetime(2026, 12, 25, 11, 0, tzinfo=UTC)
UNIT = "muhbianco-backup.service"
START = f"Starting {UNIT} - Backup cifrado da plataforma…"
DONE = f"Finished {UNIT} - Backup cifrado da plataforma…"


def success(stamp: str, job: bw.Job = PLATFORM, without: str = "") -> str:
    sent = [f"{prefix}x-{stamp}.gpg 123" for piece, (_, prefix) in job.pieces.items() if piece != without]
    return f"{stamp} {' '.join(sent)}\n"


def host(journal: str | None = "", timer: bool = True, running: bool = False) -> bw.Host:
    return bw.Host(lambda unit, since: journal, lambda unit: timer if unit.endswith(".timer") else running)


def judge(text: str, journal: str | None = "", now: datetime = NOW, timer: bool = True) -> bw.Problem | None:
    return bw.judge(PLATFORM, text, host(journal, timer), now)


def body(problem: bw.Problem | None, now: datetime = NOW) -> str:
    assert problem
    return bw.compose([problem], now).body


def test_a_complete_backup_of_tonight_is_silent():
    assert judge(success("20261225T034744Z")) is None


def test_yesterdays_backup_is_not_enough():
    problem = judge(success("20261224T034744Z"))
    assert problem and problem.kind == "não rodou"
    assert problem.last_good.startswith("2026-12-24T03:47")


@pytest.mark.parametrize("hour", [0, 3, 4, 5])
def test_before_the_deadline_yesterdays_backup_still_counts(hour: int):
    now = datetime(2026, 12, 25, hour, 4, tzinfo=UTC)
    assert judge(success("20261224T034744Z"), now=now) is None
    assert judge(success("20261223T034744Z"), now=now) is not None


def test_a_late_run_after_a_reboot_counts():
    assert judge(success("20261225T094500Z")) is None


@pytest.mark.parametrize("text", ["", "\n", "lixo", "20261399T999999Z x"])
def test_unreadable_record_is_a_problem(text: str):
    problem = judge(text)
    assert problem and problem.last_good == ""
    assert "não sei dizer" in body(problem)


@pytest.mark.parametrize("piece", list(PLATFORM.pieces))
def test_a_partial_run_by_hand_does_not_pass_as_a_backup(piece: str):
    problem = judge(success("20261225T060000Z", without=piece))
    assert problem and problem.kind == "incompleto"
    assert PLATFORM.pieces[piece][0] in problem.detail


def test_a_dry_run_does_not_pass_as_a_backup():
    text = "20261225T060000Z " + " ".join(f"(dry-run) {p}/x.gpg" for p in PLATFORM.pieces)
    problem = judge(text)
    assert problem and problem.kind == "incompleto"


@pytest.mark.parametrize("sent", ["daily/mongo/x.gpg 1", "(dry-run) mongo/x.gpg"])
def test_a_partial_run_is_never_called_the_last_complete_backup(sent: str):
    problem = judge(f"20261224T150000Z {sent}")
    assert problem and problem.last_good == ""


@pytest.mark.parametrize(
    ("stamp", "text"),
    [
        ("20261224T034744Z", "24/12 às 00h47, guardada no Backblaze até 01/01"),
        ("20261215T034744Z", "As diárias já venceram: resta a de domingo"),
        ("20261110T034744Z", "NÃO HÁ backup garantido"),
    ],
)
def test_says_what_is_still_stored(stamp: str, text: str):
    assert text in body(judge(success(stamp)))


# ------------------------------------------------------------------ explicação


@pytest.mark.parametrize(
    ("journal", "kind", "text"),
    [
        ("", "não rodou", "não foi iniciado"),
        (
            f"{START}\n[mongo] revolt\nFALHOU: mongo wuzapi\n{UNIT}: Failed with result 'exit-code'.",
            "falhou",
            "Muchat",
        ),
        (f"{START}\n[mongo] revolt\n{UNIT}: Failed with result 'timeout'.", "falhou", "tempo máximo"),
        (
            f"{START}\ncredenciais ilegíveis\n{UNIT}: Failed with result 'exit-code'.",
            "falhou",
            "parou com erro",
        ),
        (f"{START}\npronto.\n{DONE}", "sem registro", "não foi atualizado"),
        (
            f"{START}\nSEM REGISTRO: tudo subiu\n{UNIT}: Failed with result 'exit-code'.",
            "sem registro",
            "disco",
        ),
        (f"{START}\n[mongo] revolt", "falhou", "não terminou"),
    ],
)
def test_explains_what_happened(journal: str, kind: str, text: str):
    problem = judge(success("20261224T034744Z"), journal)
    assert problem and problem.kind == kind and text in problem.detail


def test_a_journal_that_does_not_open_is_not_blamed_on_the_timer():
    problem = judge("", None, timer=False)
    assert problem and problem.kind == "falhou" and "timer" not in problem.detail


def test_blames_the_timer_only_when_it_is_off():
    on, off = judge("", timer=True), judge("", timer=False)
    assert on and "timer" not in on.detail
    assert off and "o timer está desligado" in off.detail


def test_only_the_last_run_counts():
    journal = f"{START}\nFALHOU: mongo\n{UNIT}: Failed with result 'exit-code'.\n{START}\nFALHOU: wuzapi\n"
    problem = judge("", journal)
    assert problem and "WhatsApp" in problem.detail and "Muchat" not in problem.detail


def test_says_the_rest_was_sent_only_when_it_was():
    some = judge("", f"{START}\nFALHOU: mongo\n")
    everything = judge("", f"{START}\nFALHOU: {' '.join(PLATFORM.pieces)}\n")
    assert some and "O resto desta noite foi enviado" in some.detail
    assert everything and "O resto" not in everything.detail


def test_script_output_never_reaches_the_mail():
    journal = f"{START}\npg_dump: senha=abc123 host=10.0.0.1\nFALHOU: mongo\n"
    problem = judge("", journal)
    assert problem
    assert "abc123" not in body(problem) and "10.0.0.1" not in body(problem)


# ------------------------------------------------------------------ rodada


def job_in(tmp_path: pathlib.Path, text: str | None) -> tuple[bw.Job]:
    state = tmp_path / "last-success"
    if text is not None:
        state.write_text(text, encoding="utf-8")
    return (bw.dataclasses.replace(PLATFORM, state=state),)


@pytest.fixture(autouse=True)
def no_host(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(bw, "mail_settings", dict)
    monkeypatch.setattr(bw, "run", functools.partial(bw.run, host=host()))


def test_all_good_sends_nothing(tmp_path: pathlib.Path):
    mails: list = []
    assert bw.run(job_in(tmp_path, success("20261225T034744Z")), now=NOW, deliver=mails.append) == 0
    assert mails == []


def test_a_missing_record_sends_one_mail(tmp_path: pathlib.Path):
    mails: list = []
    assert bw.run(job_in(tmp_path, None), now=NOW, deliver=mails.append) == 0
    assert [m.subject for m in mails] == ["Backup não rodou: plataforma"]


def test_two_problems_make_one_mail(tmp_path: pathlib.Path):
    mails: list = []
    jobs = tuple(bw.dataclasses.replace(j, state=tmp_path / j.unit) for j in bw.JOBS)
    bw.run(jobs, now=NOW, deliver=mails.append)
    assert [m.subject for m in mails] == ["Backup com problema: lojas e plataforma"]
    assert mails[0].body.count("systemctl start") == 2


@pytest.mark.parametrize("late", [{"host": host(running=True)}, {"up": timedelta(minutes=3)}])
def test_a_backup_still_running_or_about_to_run_waits(tmp_path: pathlib.Path, late: dict):
    mails: list = []
    assert bw.run(job_in(tmp_path, None), now=NOW, deliver=mails.append, **late) == 1
    assert mails == []
    assert bw.run(job_in(tmp_path, success("20261225T105900Z")), now=NOW, deliver=mails.append, **late) == 0


def test_mail_that_fails_makes_the_unit_fail(tmp_path: pathlib.Path):
    def broken(mail: bw.Mail) -> None:
        raise bw.AlertError("n8n fora")

    assert bw.run(job_in(tmp_path, None), now=NOW, deliver=broken) == 1


def test_a_broken_channel_shows_on_a_good_day(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    def broken() -> dict:
        raise bw.AlertError("sem EMAIL_WEBHOOK_SECRET")

    monkeypatch.setattr(bw, "mail_settings", broken)
    assert bw.run(job_in(tmp_path, success("20261225T034744Z")), now=NOW) == 1
    assert bw.run(job_in(tmp_path, None), now=NOW, dry_run=True) == 1


def test_dry_run_does_not_send(tmp_path: pathlib.Path):
    mails: list = []
    assert bw.run(job_in(tmp_path, None), now=NOW, dry_run=True, deliver=mails.append) == 0
    assert mails == []


# ------------------------------------------------------------------ o que mora em outros arquivos


def test_pieces_match_the_backup_script():
    script = (ROOT / "scripts/backup-muhbianco.sh").read_text(encoding="utf-8")
    default = re.search(r'^PECAS_TODAS="([a-z ]+)"$', script, flags=re.MULTILINE)
    assert default and default.group(1).split() == list(PLATFORM.pieces)
    for piece, (_, prefix) in PLATFORM.pieces.items():
        name = prefix.rstrip("/").removeprefix("daily/")
        sends = rf"\b(?:enviar|fechar_sql|dump_postgres)\b[^\n]*\b{name}\b|/{name}/"
        assert re.search(sends, script), piece


def test_schedule_matches_the_units():
    timer = (ROOT / "systemd/muhbianco-backup.timer").read_text(encoding="utf-8")
    service = (ROOT / "systemd/muhbianco-backup.service").read_text(encoding="utf-8")
    assert f"OnCalendar=*-*-* {PLATFORM.due:%H:%M}:00 UTC" in timer
    delay = int(re.search(r"^RandomizedDelaySec=(\d+)min$", timer, flags=re.MULTILINE).group(1))
    limit = int(re.search(r"^TimeoutStartSec=(\d+)min$", service, flags=re.MULTILINE).group(1))
    assert PLATFORM.grace >= timedelta(minutes=delay + limit)
    check = (ROOT / "systemd/backup-watch.timer").read_text(encoding="utf-8")
    hour = int(re.search(r"^OnCalendar=\*-\*-\* (\d\d):00:00 UTC$", check, flags=re.MULTILINE).group(1))
    for job in bw.JOBS:
        due = datetime.combine(NOW.date(), job.due, tzinfo=UTC)
        assert due + job.grace < due.replace(hour=hour, minute=0)


@pytest.mark.parametrize("script", ["wuzapi/watch.py", "alerts/backup_watch.py"])
def test_scripts_start_the_way_systemd_starts_them(script: str):
    """O pytest põe a raiz no caminho de import; o `python3 -I` do unit, não."""
    subprocess.run(
        [sys.executable, "-I", str(ROOT / script), "--help"], cwd="/", check=True, capture_output=True
    )
