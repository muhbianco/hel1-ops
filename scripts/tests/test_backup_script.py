"""O backup da plataforma de verdade, com servidor de mentira: só conta como sucesso o que subiu inteiro.

As peças rodam como `peca || …`, o que desliga o `set -e` dentro delas. Um comando sem o seu `|| return 1`
falha calado, e era assim que um tar cortado no meio subia e gravava o `last-success`.
"""

from __future__ import annotations

import os
import pathlib
import sqlite3
import subprocess
import textwrap
import time
from datetime import UTC, datetime

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "backup-muhbianco.sh"

STUBS = {
    "gpg": """
        last="${@: -1}"
        case " $* " in *" --decrypt "*) exec cat "$last" ;; esac
        exec cat >"$last"
    """,
    "zstd": """
        last="${@: -1}"
        if [ -f "$last" ]; then exec cat "$last"; fi
        exec cat
    """,
    "mariadb-dump": "echo '-- Dump completed'",
    "ionice": 'shift; exec "$@"',
    "date": """
        if [ "$*" = "-u +%u" ]; then echo "${FAKE_WEEKDAY:-3}"; exit; fi
        exec /usr/bin/date "$@"
    """,
    "tar": """
        case " $* " in
          *" -cf - "*)
            if [ -n "${TAR_DIES:-}" ]; then /usr/bin/tar "$@" | head -c 3000; exit 137; fi
            /usr/bin/tar "$@"; exit "${TAR_EXIT:-0}" ;;
        esac
        exec /usr/bin/tar "$@"
    """,
    "docker": """
        case "$1" in
          ps) echo container ;;
          volume) echo "$FAKE_VOLUMES/$3/_data" ;;
          exec)
            case " $* " in
              *" pg_dump "*) echo '-- PostgreSQL database dump complete' ;;
              *" mongodump "*) echo dados ;;
            esac ;;
          run)
            case " $* " in
              *" s3 sync "*) exit "${SYNC_EXIT:-0}" ;;
              *" list-objects-v2 "*) echo 99 ;;
              *" head-object "*)
                while [ "$1" != "-v" ]; do shift; done
                stat -c %s "${2%%:*}" ;;
              *"/weekly/"*) exit "${WEEKLY_EXIT:-0}" ;;
            esac ;;
        esac
    """,
}


@pytest.fixture
def host(tmp_path: pathlib.Path):
    """Um servidor de mentira completo, e uma função que roda o script nele."""
    binaries, volumes, stoat = tmp_path / "bin", tmp_path / "volumes", tmp_path / "stoat"
    binaries.mkdir()
    for name, body in STUBS.items():
        stub = binaries / name
        stub.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(body), encoding="utf-8")
        stub.chmod(0o755)

    for path in (
        stoat / "data/minio/a",
        stoat / "brand/public/download/latest.yml",
        volumes / "minio_data/_data/typebot/a",
        volumes / "minio_data/_data/schedule-artifacts/a",
        volumes / "chatwoot_chatwoot_storage/_data/a",
        volumes / "api-agents_api_agents_avatars/_data/a",
        volumes / "portainer_data/_data/a",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(os.urandom(20_000))
    for name in ("Revolt.toml", "stoat.json", "Caddyfile", "livekit.yml"):
        (stoat / name).write_text("x", encoding="utf-8")

    yt = volumes / "yt-family_data/_data/backups" / f"yt-{datetime.now(UTC):%Y-%m-%d}.db"
    make_db(yt, ("members", "payments", "credits", "subscriptions"))
    os.utime(yt, (time.time() - 600,) * 2)
    for volume in ("wuzapi_wuzapi_data", "wuzapi-ca_wuzapi_ca_data"):
        tables = ("users", "migrations", "whatsmeow_device", "whatsmeow_identity_keys", "whatsmeow_sessions")
        make_db(volumes / volume / "_data/main.db", tables)

    env_file = tmp_path / "b2.env"
    names = ("ENDPOINT", "REGION", "BUCKET", "KEY_ID", "APP_KEY", "PASSPHRASE")
    env_file.write_text("".join(f"MUHBIANCO_BACKUP_{n}=x\n" for n in names), encoding="utf-8")
    state = tmp_path / "estado"

    def run(**extra: str) -> tuple[int, str, str]:
        env = {
            "PATH": f"{binaries}:/usr/bin:/bin:{os.environ['PATH']}",
            "ENV_BACKUP": str(env_file),
            "ESTADO": str(state),
            "VOLUMES_DIR": str(volumes),
            "FAKE_VOLUMES": str(volumes),
            "STOAT_DIR": str(stoat),
        }
        command = ["bash", str(SCRIPT)]
        done = subprocess.run(command, env=env | extra, capture_output=True, text=True, check=False)
        record = state / "last-success"
        saved = record.read_text("utf-8") if record.exists() else ""
        return done.returncode, done.stdout + done.stderr, saved

    run.stoat, run.volumes, run.state = stoat, volumes, state
    return run


def make_db(path: pathlib.Path, tables: tuple[str, ...]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        for table in tables:
            db.execute(f"CREATE TABLE {table} (id)")
            db.execute(f"INSERT INTO {table} VALUES (1)")
    db.close()


def test_a_good_night_is_recorded_with_every_piece(host):
    code, output, record = host()
    assert code == 0, output
    for prefix in ("mariadb", "postgres", "pgvector", "mongo", "ytfamily", "wuzapi", "arquivos"):
        assert f"daily/{prefix}/" in record
    assert "artefatos/" in record and "weekly/" not in record


def test_sunday_records_the_weekly_copies(host):
    code, output, record = host(FAKE_WEEKDAY="7")
    assert code == 0, output
    assert record.count(" weekly/") == record.count(" daily/")


@pytest.mark.parametrize(
    ("extra", "piece", "said"),
    [
        ({"TAR_DIES": "1"}, "arquivos", "não terminou"),
        ({"TAR_EXIT": "2"}, "arquivos", "não terminou"),
        ({"SYNC_EXIT": "1"}, "artefatos", "sincronização"),
        ({"FAKE_WEEKDAY": "7", "WEEKLY_EXIT": "1"}, "mongo", "cópia semanal"),
    ],
)
def test_a_silent_failure_is_not_a_backup(host, extra: dict, piece: str, said: str):
    host()
    good = (host.state / "last-success").read_text("utf-8")
    code, output, record = host(**extra)
    assert code == 1 and said in output
    failed = [line for line in output.splitlines() if line.startswith("FALHOU:")]
    assert failed and piece in failed[0].split()
    assert record == good, "o registro do último backup bom não muda"


def test_a_truncated_tar_is_not_sent(host):
    _, output, _ = host(TAR_DIES="1")
    assert "enviado: daily/arquivos/" not in output


def test_files_changing_during_the_read_are_normal(host):
    code, output, _ = host(TAR_EXIT="1")
    assert code == 0, output


def test_a_folder_that_vanished_fails_but_the_rest_goes(host):
    (host.volumes / "chatwoot_chatwoot_storage").rename(host.volumes / "outro")
    code, output, record = host()
    assert code == 1 and record == ""
    assert "não existe em" in output and "enviado: daily/arquivos/volumes-" in output


@pytest.mark.parametrize("extra", [{"DRY_RUN": "1"}, {"PECAS": "mongo"}])
def test_rehearsals_and_partial_runs_do_not_count(host, extra: dict):
    code, output, record = host(**extra)
    assert code == 0 and record == "" and "não conta" in output


def test_a_record_that_cannot_be_written_is_said_out_loud(host, tmp_path: pathlib.Path):
    blocked = tmp_path / "bloqueado"
    (blocked / ".last-success.novo").mkdir(parents=True)
    code, output, _ = host(ESTADO=str(blocked))
    assert code == 1 and "SEM REGISTRO" in output and "FALHOU" not in output
