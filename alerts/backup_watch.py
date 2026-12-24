#!/usr/bin/env python3
"""Avisa por e-mail quando um backup da noite falhou, não rodou ou saiu incompleto.

Roda na hel1 como root, pelo `backup-watch.timer`, todo dia às 11:00 UTC (8h em Brasília). Só lê. Com tudo
certo não manda nada; com problema manda um e-mail por dia, enquanto durar.

Por que não basta o `OnFailure=` do systemd: ele só vê o job que rodou e quebrou. Timer desligado, servidor
fora na hora e rodada parcial à mão passam em silêncio. A pergunta aqui é outra: existe um backup completo
desta noite? Quem responde é o `last-success`, que cada script grava no fim, quando nenhuma peça falhou. O
das lojas também o grava num ensaio; por isso as peças enviadas são conferidas aqui.

O journal entra só para explicar: do que o script escreve, vai para o e-mail apenas o nome das peças.

    alerts/backup_watch.py             # o que o timer chama
    alerts/backup_watch.py --dry-run   # mostra o resultado e o e-mail que sairia
    alerts/backup_watch.py --rehearse ensaio --state /nao/existe    # manda um e-mail [TESTE]
"""

from __future__ import annotations

import argparse
import dataclasses
import pathlib
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta

# Com `-I` o Python não procura módulos ao lado do script; a raiz do checkout entra à mão.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from alerts.common import BRT, AlertError, Mail, brt, mail_settings, send  # noqa: E402

COMMAND_TIMEOUT = 60
KEEP_DAILY = timedelta(days=8)  # regras de ciclo de vida dos dois buckets
KEEP_WEEKLY = timedelta(days=35)
JUST_BOOTED = timedelta(minutes=20)


@dataclasses.dataclass(frozen=True)
class Job:
    unit: str
    label: str
    covers: str
    due: time  # OnCalendar do timer, em UTC
    grace: timedelta  # atraso sorteado + tempo máximo do unit + folga
    state: pathlib.Path
    pieces: dict[str, tuple[str, str]]  # nome no script → (como chamar no e-mail, prefixo no bucket)


JOBS = (
    Job(
        unit="mucommerce-backup",
        label="lojas",
        covers="o banco e as fotos das lojas",
        due=time(3, 25),
        grace=timedelta(minutes=65),
        state=pathlib.Path("/var/lib/mucommerce-backup/last-success"),
        pieces={
            "banco": ("banco das lojas", "daily/mariadb/"),
            "midia": ("fotos e arquivos das lojas", "daily/media/"),
        },
    ),
    Job(
        unit="muhbianco-backup",
        label="plataforma",
        covers="contas, cobranças, n8n, Typebot, Chatwoot, Muchat, portal da família e WhatsApp",
        due=time(3, 45),
        grace=timedelta(minutes=80),
        state=pathlib.Path("/var/lib/muhbianco-backup/last-success"),
        pieces={
            "mariadb": ("contas e cobranças da MuhBianco", "daily/mariadb/"),
            "postgres": ("n8n e Typebot", "daily/postgres/"),
            "pgvector": ("Chatwoot e base de conhecimento", "daily/pgvector/"),
            "mongo": ("mensagens do Muchat", "daily/mongo/"),
            "ytfamily": ("portal da família", "daily/ytfamily/"),
            "wuzapi": ("pareamento do WhatsApp", "daily/wuzapi/"),
            "arquivos": ("arquivos do Muchat, do Chatwoot e do Portainer", "daily/arquivos/"),
            "artefatos": ("instaladores do Muchat", "artefatos/"),
        },
    ),
)


@dataclasses.dataclass(frozen=True)
class Problem:
    job: Job
    kind: str  # falhou | não rodou | incompleto | sem registro
    detail: str
    last_good: str = ""  # ISO, ou "" se não se sabe de nenhum completo


@dataclasses.dataclass(frozen=True)
class Host:
    """O que se pergunta ao servidor. Separado para os testes responderem no lugar dele."""

    journal: Callable[[str, datetime], str | None]
    is_active: Callable[[str], bool]  # unit rodando (serviço) ou armado (timer)


# ------------------------------------------------------------------ regras (sem I/O)


def last_due(job: Job, now: datetime) -> datetime:
    """A última vez que o backup já devia estar pronto. Antes do fim da folga, vale a de ontem."""
    due = datetime.combine(now.date(), job.due, tzinfo=UTC)
    return due if now >= due + job.grace else due - timedelta(days=1)


def parse_success(text: str) -> tuple[datetime | None, str]:
    """(início do último backup que terminou bem, o que ele enviou)."""
    stamp, _, sent = text.strip().partition(" ")
    try:
        return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC), sent
    except ValueError:
        return None, ""


def names(job: Job, pieces: list[str]) -> str:
    return ", ".join(job.pieces[p][0] if p in job.pieces else p for p in pieces)


def judge(job: Job, success: str, host: Host, now: datetime) -> Problem | None:
    due = last_due(job, now)
    stamp, sent = parse_success(success)
    # `(dry-run) wuzapi/…` não conta: o prefixo tem de ser o começo do item.
    items = sent.split()
    absent = [p for p, (_, prefix) in job.pieces.items() if not any(i.startswith(prefix) for i in items)]
    if stamp and stamp >= due and not absent:
        return None
    if stamp and stamp >= due:
        return Problem(job, "incompleto", f"a última rodada não incluiu: {names(job, absent)}")
    kind, detail = explain(job, host.journal(job.unit, due), host.is_active(f"{job.unit}.timer"))
    return Problem(job, kind, detail, stamp.isoformat() if stamp and not absent else "")


def explain(job: Job, journal: str | None, timer_on: bool) -> tuple[str, str]:
    """O que o journal conta da última rodada desde a hora marcada: (tipo, texto)."""
    if journal is None:
        return (
            "falhou",
            "não há backup completo desta noite, e o registro do servidor não abriu para dizer por quê",
        )
    service = re.escape(job.unit)
    runs = re.split(rf"^Starting {service}\.service\b.*$", journal, flags=re.MULTILINE)
    if len(runs) == 1:
        why = "o servidor podia estar fora na hora marcada" if timer_on else "o timer está desligado"
        return "não rodou", f"o backup não foi iniciado: {why}"
    run = runs[-1]
    result = re.search(rf"^{service}\.service: Failed with result '([a-z-]+)'", run, flags=re.MULTILINE)
    failed = re.findall(r"^FALHOU: ([a-z ]+)$", run, flags=re.MULTILINE)
    if failed:
        pieces = failed[-1].split()
        rest = "" if len(pieces) >= len(job.pieces) else ". O resto desta noite foi enviado"
        return "falhou", f"deu erro em: {names(job, pieces)}{rest}"
    if re.search(r"^SEM REGISTRO\b", run, flags=re.MULTILINE):
        return (
            "sem registro",
            "tudo foi enviado, mas o registro de sucesso não gravou. O disco pode estar cheio",
        )
    if result and result.group(1) == "timeout":
        return "falhou", "passou do tempo máximo e foi interrompido"
    if result:
        return "falhou", "parou com erro antes de terminar as peças"
    if re.search(rf"^Finished {service}\.service\b", run, flags=re.MULTILINE):
        return "sem registro", "terminou sem erro, mas o registro de sucesso não foi atualizado"
    return "falhou", "começou e não terminou"


def what_remains(problem: Problem, now: datetime) -> str:
    """O que ainda deve haver no Backblaze, pela regra de retenção. Não é uma conferência do bucket."""
    if not problem.last_good:
        return "não sei dizer qual é a última cópia completa. Conferir no Backblaze"
    made = datetime.fromisoformat(problem.last_good)
    if now - made < KEEP_DAILY:
        return (
            f"{brt(problem.last_good)}, guardada no Backblaze até {(made + KEEP_DAILY).astimezone(BRT):%d/%m}"
        )
    if now - made < KEEP_WEEKLY:
        return f"{brt(problem.last_good)}. As diárias já venceram: resta a de domingo, guardada por 35 dias"
    return f"{brt(problem.last_good)}, e as cópias dessa época já venceram. NÃO HÁ backup garantido"


def compose(problems: list[Problem], now: datetime, prefix: str = "") -> Mail:
    if len(problems) == 1:
        title = f"Backup {problems[0].kind}: {problems[0].job.label}"
    else:
        title = f"Backup com problema: {' e '.join(p.job.label for p in problems)}"
    blocks = []
    for p in problems:
        lines = [
            f"Backup da noite: {p.job.label}",
            f"- O que cobre: {p.job.covers}",
            f"- Problema: {p.detail}",
            f"- Último completo: {what_remains(p, now)}",
            f"- Rodar de novo, na hel1: systemctl start {p.job.unit}.service",
            f"- Ver o motivo: journalctl -u {p.job.unit}.service -n 80",
        ]
        blocks.append("\n".join(lines))
    blocks.append("Rodar de novo refaz tudo. Enquanto durar, este aviso volta todo dia às 8h.")
    blocks.append("Horários de Brasília. Verificação automática da hel1 (backup-watch).")
    return Mail(prefix + title, "\n\n".join(blocks))


# ------------------------------------------------------------------ I/O


def read_success(path: pathlib.Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    except OSError as exc:
        print(f"não li {path}: {exc.strerror}", file=sys.stderr)
        return ""


def ask(*command: str) -> str | None:
    """stdout do comando, ou None se ele falhou."""
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, errors="replace", timeout=COMMAND_TIMEOUT, check=True
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"{command[0]}: {type(exc).__name__}", file=sys.stderr)
        return None
    return done.stdout


def read_journal(unit: str, since: datetime) -> str | None:
    """O journal só explica o problema: se não abrir, o aviso sai do mesmo jeito."""
    start = since.strftime("%Y-%m-%d %H:%M:%S UTC")
    return ask("journalctl", "-u", f"{unit}.service", "--since", start, "-o", "cat", "--no-pager", "-q")


def is_active(unit: str) -> bool:
    state = ask("systemctl", "show", "-p", "ActiveState", "--value", unit)
    return (state or "").strip() in ("active", "activating", "reloading")


def uptime() -> timedelta:
    return timedelta(seconds=float(pathlib.Path("/proc/uptime").read_text(encoding="ascii").split()[0]))


HOST = Host(journal=read_journal, is_active=is_active)


def run(
    jobs: tuple[Job, ...],
    *,
    now: datetime,
    host: Host = HOST,
    up: timedelta = timedelta.max,
    dry_run: bool = False,
    prefix: str = "",
    deliver: Callable[[Mail], None] = send,
) -> int:
    problems = []
    for job in jobs:
        problem = judge(job, read_success(job.state), host, now)
        if problem and (up < JUST_BOOTED or host.is_active(f"{job.unit}.service")):
            # Backup atrasado de um servidor que religou, ou refeito à mão agora há pouco. O unit sai com
            # erro e o systemd confere de novo em 15 minutos.
            print(
                f"{job.label}: o backup está rodando ou para rodar; confiro de novo depois", file=sys.stderr
            )
            return 1
        print(f"{job.label}: {f'{problem.kind}: {problem.detail}' if problem else 'ok'}")
        if problem:
            problems.append(problem)
    try:
        mail_settings()  # canal quebrado aparece hoje, e não no dia da falha
        if not problems:
            return 0
        mail = compose(problems, now, prefix)
        if dry_run:
            print(f"\n--- e-mail que sairia ---\n{mail.subject}\n\n{mail.body}")
            return 0
        deliver(mail)
    except AlertError as exc:
        print(f"e-mail não saiu: {exc}", file=sys.stderr)
        return 1
    print(f"e-mail enviado: {mail.subject}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Avisa por e-mail quando um backup da noite falhou.")
    parser.add_argument("--dry-run", action="store_true", help="não envia")
    parser.add_argument(
        "--rehearse", metavar="UNIT", help="ensaio: trata este unit como o backup da plataforma"
    )
    parser.add_argument("--state", type=pathlib.Path, help="last-success do ensaio")
    args = parser.parse_args(argv)
    if bool(args.rehearse) != bool(args.state):
        parser.error("--rehearse e --state andam juntos")
    jobs, prefix = JOBS, ""
    if args.rehearse:
        jobs, prefix = (dataclasses.replace(JOBS[1], unit=args.rehearse, state=args.state),), "[TESTE] "
    return run(jobs, now=datetime.now(UTC), up=uptime(), dry_run=args.dry_run, prefix=prefix)


if __name__ == "__main__":
    raise SystemExit(main())
