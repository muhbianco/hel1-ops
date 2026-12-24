#!/usr/bin/env python3
"""Avisa por e-mail quando uma sessão de WhatsApp do WuzAPI cai, e quando ela volta.

Roda na hel1 como root, pelo `wuzapi-watch.timer` (a cada 5 minutos). Só lê: não reinicia, não
reconecta e não manda WhatsApp. O aviso é por e-mail porque o canal que caiu é o próprio WhatsApp.

Por que existe: em 24/12/2026 o WhatsApp passou a recusar o cliente da 1.0.9. As duas sessões ficaram
fora 1h40 e ninguém soube: o `/health` responde "ok" com a sessão caída, e o container fica saudável.
Quem diz a verdade são os dois campos do `/admin/users` juntos: `loggedIn` continua verdadeiro quando só a
conexão cai, e `connected` já é verdadeiro antes de o WhatsApp aceitar a sessão.

Regras:
- duas leituras ruins seguidas, com alguns minutos entre elas, antes do primeiro e-mail (queda de
  segundos, deploy e verificação à mão não avisam); duas boas seguidas para dizer que voltou;
- um lembrete por dia, no máximo MAX_REMINDERS; sessão que oscila avisa no máximo uma vez por COOLDOWN;
- as sessões declaradas em INSTANCES têm de existir: sumir do WuzAPI ou perder o pareamento é queda;
- sessão de cliente encerrada pela API ou apagada não é queda. Nas declaradas é: os robôs param igual;
- nenhum token, telefone ou senha sai deste processo: nem no e-mail, nem no log, nem no arquivo de estado.

O e-mail sai pelo fluxo do n8n que a api-agents já usa. URL, senha e destinatário são lidos a cada rodada
da spec do serviço dela: trocar a senha lá não deixa uma cópia velha aqui, e se faltar algo o unit falha
na hora, e não no dia da queda.

Não cobre a hel1 inteira fora do ar, o Docker parado, nem o n8n fora.

    wuzapi/watch.py               # o que o timer chama
    wuzapi/watch.py --dry-run     # mostra o estado e o e-mail que sairia; não envia nem grava
    wuzapi/watch.py --test-mail   # manda um e-mail de teste e sai
"""

from __future__ import annotations

import argparse
import dataclasses
import fcntl
import http.client
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

BRT = ZoneInfo("America/Sao_Paulo")
STRIKES_TO_ALERT = 2
GOOD_TO_CLEAR = 2
MIN_DOWN = timedelta(minutes=4)
COOLDOWN = timedelta(hours=1)
REMIND_EVERY = timedelta(hours=24)
MAX_REMINDERS = 5
MAX_ITEMS_PER_MAIL = 20
LOG_TAIL = 5000
LOG_LOOKBACK = timedelta(minutes=15)
DOCKER_TIMEOUT = 15
MAIL_TIMEOUT = 25
MAIL_SERVICE = "api-agents_api_agents"
STATE_FILE = pathlib.Path("/var/lib/wuzapi-watch/state.json")
# tmpfs: trava e reserva do estado. Sem ela, disco cheio faria a contagem recomeçar a cada rodada
# (e o alerta nunca sair) ou o mesmo e-mail se repetir a cada 5 minutos.
RUNTIME_DIR = pathlib.Path("/run/wuzapi-watch")


@dataclasses.dataclass(frozen=True)
class Instance:
    """Um serviço do WuzAPI. `sessions`: as que têm de existir, nome → (como chamar no e-mail, o que para)."""

    service: str
    affects: str
    sessions: dict[str, tuple[str, str]] = dataclasses.field(default_factory=dict)
    other_sessions: str = ""


ROBOTS = "os avisos por WhatsApp do robô do SESI, do portal da família e do Leveling"
INSTANCES = {
    "principal": Instance(
        service="wuzapi_wuzapi",
        affects=f"{ROBOTS}, e o atendimento de quem conectou o próprio número",
        # O nome é do MegaPromoOz, que saiu; a sessão é o número do dono e ficou para os robôs.
        sessions={"megapromooz": ("seu número, o dos robôs", ROBOTS)},
        other_sessions="o atendimento no número próprio de um cliente",
    ),
    "poc-ca": Instance(
        service="wuzapi-ca_wuzapi-ca",
        affects="a POC de notas fiscais do CA pelo seu número",
        sessions={"poc-nf": ("seu número na POC do CA", "a POC de notas fiscais do CA")},
    ),
}

TEST_SUBJECT = "[TESTE] Alerta de queda do WhatsApp"
TEST_BODY = (
    "Este é um teste do alerta instalado na hel1. Nada caiu.\n\n"
    "Quando uma sessão de WhatsApp cair de verdade, o aviso chega por este mesmo e-mail, com a causa "
    "provável e o que fazer."
)

API_LOGOUT = "api_logout"
RETRIED = "retried"
MISSING = "missing"
CHECK_NETWORK = "reiniciar o serviço. Se não voltar, conferir a rede da hel1"

# (chave, começo da mensagem no log da 1.1.2, causa, o que fazer). Vale a última linha que casar.
CAUSES: tuple[tuple[str, str | tuple[str, ...], str, str], ...] = (
    (
        "outdated",
        "Client outdated",
        "o WhatsApp recusou a versão do WuzAPI por ser antiga",
        "atualizar o WuzAPI. Reiniciar não resolve, e não precisa parear de novo",
    ),
    (
        "logged_out",
        "Logged out reason=",
        "o aparelho foi desconectado, no celular ou pelo próprio WhatsApp",
        "parear de novo, com código ou QR",
    ),
    (
        "needs_pairing",
        ("QR timeout killing channel", "QR pairing ended without login"),
        "o WuzAPI não tem mais o aparelho gravado e está pedindo QR",
        "restaurar o backup do banco ou parear de novo. Reiniciar só repete o QR",
    ),
    (
        "replaced",
        "Received StreamReplaced event",
        "outra cópia do WuzAPI entrou com o mesmo aparelho",
        "desligar a outra cópia e só então reiniciar o serviço",
    ),
    (
        "banned",
        "Temporary ban",
        "o WhatsApp bloqueou o número por um tempo",
        "esperar o prazo passar. Não reconectar em sequência, porque isso aumenta o bloqueio",
    ),
    (
        "ambiguous",
        "Cannot resolve session device",
        "o WuzAPI não soube qual aparelho gravado usar",
        "conferir os aparelhos gravados no banco antes de reiniciar",
    ),
    (
        "refused",
        "Failed to connect to Whatsapp reason=",
        "o WhatsApp respondeu e recusou a conexão",
        "ver o motivo no registro do serviço e se há versão nova do WuzAPI",
    ),
    ("unreachable", "Failed to connect ", "o WuzAPI não conseguiu chegar ao WhatsApp", CHECK_NETWORK),
    ("keepalive", "Keep alive timeout", "a conexão com o WhatsApp parou de responder", CHECK_NETWORK),
    ("stream_error", "Stream error", "o WhatsApp encerrou a conexão com erro", CHECK_NETWORK),
)
# Causas que uma conexão nova desmente.
CONNECTION_CAUSES = {"refused", "unreachable", "keepalive", "stream_error"}
RECOVERED = ("Keep alive restored", "Successfully connected to WhatsApp")
CAUSE_TEXT = {
    "outage": (
        "o WuzAPI não respondeu à verificação",
        "ver se o serviço está de pé no Portainer e por que parou",
    ),
    "off": (
        "o serviço não está rodando",
        "ligar o serviço no Portainer. Se foi desligado de propósito, tirar da lista em wuzapi/watch.py",
    ),
    MISSING: (
        "a sessão não existe mais no WuzAPI, ou existe sem parear",
        "conferir se o volume é o certo; se for, restaurar o backup do banco ou parear de novo",
    ),
    API_LOGOUT: (
        "a sessão foi encerrada por um comando no próprio WuzAPI",
        "se foi de propósito, nada. Se não foi, conectar de novo (ou parear, se foi logout)",
    ),
    RETRIED: (
        "a sessão foi religada e não conseguiu entrar",
        "ver o registro do serviço e reiniciar",
    ),
} | {key: (cause, action) for key, _, cause, action in CAUSES}
UNKNOWN_CAUSE = ("o registro não mostra a causa", "reiniciar o serviço e conferir de novo")

ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Data, hora, fuso, nível, mensagem. A mensagem só vale nesta posição: os campos que vêm depois trazem
# texto de terceiros (nome de contato, por exemplo), que não pode se passar por mensagem do serviço.
LOG_LINE = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \S+ +[A-Z]{3,5} +(.*)")
# `jid=` é o encerramento pedido pela API; o que vem do WhatsApp traz `reason=`.
API_ENDED = re.compile(r"(?:Logged out|Disconnection successfull) jid=(\S+)")
CONNECTING = re.compile(r"Starting websocket connection to Whatsapp jid=(\S+)")


class WatchError(Exception):
    """Falha de leitura ou de envio, com texto que pode ir para o log."""


@dataclasses.dataclass(frozen=True)
class Reading:
    """Uma leitura. `key` é estável entre rodadas; `label` é o que vai no e-mail."""

    key: str
    label: str
    affects: str
    service: str
    ok: bool
    paired: bool = True
    cause: str = ""
    required: bool = True  # False: sessão de cliente, que pode ser encerrada de propósito
    shared_log: bool = False
    turned_on: bool = False  # alguém mandou esta sessão conectar, segundo o log


@dataclasses.dataclass
class Entry:
    status: str = "ok"  # ok | down | off (encerrada de propósito)
    label: str = ""
    affects: str = ""
    service: str = ""
    required: bool = True
    shared_log: bool = False
    strikes: int = 0
    good: int = 0
    since: str = ""
    cause: str = ""
    sent: int = 0
    sent_at: str = ""
    last_alert: str = ""  # sobrevive à volta, para a sessão que oscila não encher a caixa


@dataclasses.dataclass(frozen=True)
class Mail:
    subject: str
    body: str


# ------------------------------------------------------------------ regras (sem I/O)


def evaluate(
    entries: dict[str, Entry], readings: Iterable[Reading], now: datetime
) -> tuple[list[str], list[str]]:
    """Atualiza `entries` com as leituras e devolve (chaves a avisar queda, chaves a avisar volta).

    Não marca nada como avisado: isso é do `mark_sent`, depois que o e-mail sai. Assim, e-mail que
    falhou é tentado de novo na rodada seguinte.
    """
    down: list[str] = []
    back: list[str] = []
    for r in readings:
        entry = entries.get(r.key)
        about = {f: getattr(r, f) for f in ("label", "affects", "service", "required", "shared_log")}
        if r.ok:
            if entry is None or not entry.sent:
                entries[r.key] = Entry(**about, last_alert=entry.last_alert if entry else "")
                continue
            entry.strikes = 0
            entry.good += 1
            if entry.good >= GOOD_TO_CLEAR:
                back.append(r.key)
            continue
        if entry is None:
            if not r.paired:
                continue  # sessão de cliente que ninguém pareou ainda
            entry = Entry()
        entry = entries[r.key] = dataclasses.replace(entry, **about, good=0)
        if not r.required and r.cause == API_LOGOUT:
            entries[r.key] = Entry(**about, status="off", last_alert=entry.last_alert)
            continue
        if entry.status == "off" and not r.turned_on:
            continue  # segue encerrada
        if entry.status != "down":
            entry.status, entry.strikes, entry.since, entry.cause = "down", 0, now.isoformat(), ""
        entry.strikes += 1
        entry.cause = r.cause or entry.cause
        if entry.strikes < STRIKES_TO_ALERT and not entry.sent:
            continue
        if entry.sent:
            due = entry.sent <= MAX_REMINDERS and elapsed(entry.sent_at, now) >= REMIND_EVERY
        else:
            due = elapsed(entry.since, now) >= MIN_DOWN and elapsed(entry.last_alert, now) >= COOLDOWN
        if due:
            down.append(r.key)
    return down, back


def elapsed(since: str, now: datetime) -> timedelta:
    return now - datetime.fromisoformat(since) if since else timedelta.max


def mark_sent(entries: dict[str, Entry], keys: Iterable[str], now: datetime, *, back: bool) -> None:
    for key in keys:
        entry = entries[key]
        if back:
            entries[key] = Entry(
                label=entry.label,
                affects=entry.affects,
                service=entry.service,
                required=entry.required,
                shared_log=entry.shared_log,
                last_alert=entry.last_alert,
            )
        else:
            entry.sent += 1
            entry.sent_at = entry.last_alert = now.isoformat()


def forget_missing(entries: dict[str, Entry], instance: str, seen: Iterable[str]) -> None:
    """Sessão de cliente apagada do WuzAPI sai do estado em silêncio: apagar é ato de alguém.

    As declaradas nunca caem aqui, porque `observe` devolve leitura delas mesmo quando sumiram.
    """
    alive = set(seen)
    for key in [k for k in entries if k.startswith(f"{instance}/") and k not in alive]:
        del entries[key]


def account_of(jid: str) -> str:
    """O número do JID, sem o aparelho: o log ora traz `:58`, ora não."""
    return re.split(r"[:@]", jid)[0]


def read_messages(log: str) -> list[str]:
    """As mensagens do serviço, sem cor, data e nível. Linha fora do formato não conta."""
    lines = (LOG_LINE.match(ANSI.sub("", raw)) for raw in log.splitlines())
    return [line.group(1) for line in lines if line]


def find_cause(log: str, jid: str) -> tuple[str, bool]:
    """(última causa conhecida ou "", se a sessão foi mandada conectar).

    As linhas de causa não dizem de qual sessão são. As de encerrar e de conectar dizem, pelo `jid=`: uma
    sessão encerrada pela API continua assim até conectar de novo, seja lá o que as outras escrevam.
    """
    found, ended, turned_on = "", False, False
    for message in read_messages(log):
        end = API_ENDED.match(message)
        start = CONNECTING.match(message)
        if end or start:
            if account_of((end or start).group(1)) != account_of(jid):
                continue
            if start and ended:
                found = RETRIED
            ended, turned_on = bool(end), bool(start)
        elif ended:
            continue
        elif message.startswith(RECOVERED):
            found = "" if found in CONNECTION_CAUSES else found
        else:
            found = next((key for key, text, _, _ in CAUSES if message.startswith(text)), found)
    return (API_LOGOUT if ended else found), turned_on


def clean_label(value: object) -> str:
    text = str(value or "")
    # Nome de sessão pode ser um telefone, com qualquer separador: fica só o final. Antes da limpeza,
    # que apagaria o separador e a pontuação de uma vez.
    text = re.sub(r"\d(?:[\W_]*\d){7,}", lambda m: "…" + re.sub(r"\D", "", m.group())[-4:], text)
    return re.sub(r"[^\w .@+…-]", "", text).strip()[:60] or "sem nome"


def brt(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(BRT).strftime("%d/%m às %Hh%M")


def compose(entries: dict[str, Entry], keys: list[str], *, back: bool, prefix: str = "") -> Mail:
    items = [entries[k] for k in keys]
    services = all("/" not in k for k in keys)
    verb = "voltou" if back else ("continua fora" if all(e.sent for e in items) else "caiu")
    what = "Serviço" if services else "WhatsApp"
    title = f"{what} {verb}: {items[0].label if len(items) == 1 else f'{len(items)} itens'}"
    blocks = []
    for key, e in list(zip(keys, items, strict=True))[:MAX_ITEMS_PER_MAIL]:
        if back:
            line = f"{e.label}\n- Estava fora desde {brt(e.since)} e voltou."
            if "/" not in key:
                line += (
                    "\n- Isto é o serviço. Se alguma sessão não entrar, sai outro aviso em até 10 minutos."
                )
            blocks.append(line)
            continue
        cause, action = CAUSE_TEXT.get(e.cause, UNKNOWN_CAUSE)
        if e.shared_log and e.cause in {k for k, *_ in CAUSES}:
            cause += " (visto no registro do serviço: pode ser de outra sessão)"
        lines = [
            e.label,
            f"- Fora desde: {brt(e.since)} (primeira verificação que falhou)",
            f"- O que para: {e.affects}",
            f"- Causa provável: {cause}",
            f"- O que fazer: {action}",
            f"- Serviço: {e.service}",
        ]
        if not e.required:
            lines.append("- Se foi desligada de propósito, apagar a sessão no WuzAPI encerra os avisos.")
        blocks.append("\n".join(lines))
    if len(items) > MAX_ITEMS_PER_MAIL:
        blocks.append(f"E mais {len(items) - MAX_ITEMS_PER_MAIL}.")
    if not back:
        blocks.append(
            "Enquanto estiver fora, você recebe um lembrete por dia, até "
            f"{MAX_REMINDERS}, e um aviso quando voltar."
        )
    blocks.append("Horários de Brasília. Verificação automática da hel1 (wuzapi-watch).")
    return Mail(subject=prefix + title, body="\n\n".join(blocks))


# ------------------------------------------------------------------ Docker e WuzAPI


def docker(*args: str, stdin: str | None = None) -> str:
    """stdout do `docker`. O erro traz só o subcomando: o resto da linha pode ter dado sensível."""
    try:
        done = subprocess.run(
            ["docker", *args],
            input=stdin,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=DOCKER_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WatchError(f"docker {args[0]}: {type(exc).__name__}") from None
    if done.returncode != 0:
        raise WatchError(f"docker {args[0]}: saiu com {done.returncode}")
    # `docker logs` devolve o stderr do container no stderr.
    return done.stdout + (done.stderr if args[0] == "logs" else "")


def container_of(service: str) -> str:
    out = docker("ps", "-q", "--filter", f"label=com.docker.swarm.service.name={service}")
    return (out.split() or [""])[0]


def curl_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def list_users(container: str) -> list[dict[str, Any]]:
    env = json.loads(docker("inspect", "-f", "{{json .Config.Env}}", container)) or []
    settings = dict(item.split("=", 1) for item in env if "=" in item)
    token = settings.get("WUZAPI_ADMIN_TOKEN", "")
    if not token or "\n" in token:
        raise WatchError("container sem WUZAPI_ADMIN_TOKEN")
    port = settings.get("WUZAPI_PORT", "8080")
    # A senha entra pelo stdin: em argv, qualquer processo do host leria no `ps`.
    config = "\n".join(
        (
            f"url = {curl_quote(f'http://127.0.0.1:{port}/admin/users')}",
            f"header = {curl_quote(f'Authorization: {token}')}",
            "max-time = 10",
            "silent",
            "fail",
        )
    )
    raw = docker("exec", "-i", container, "curl", "-K", "-", stdin=config + "\n")
    try:
        users = json.loads(raw)["data"]
    except (ValueError, KeyError, TypeError):
        raise WatchError("/admin/users respondeu em formato inesperado") from None
    if not isinstance(users, list) or not all(isinstance(u, dict) and u.get("id") for u in users):
        raise WatchError("/admin/users respondeu em formato inesperado")
    return users


def read_log(container: str, since: datetime) -> str:
    return docker("logs", "--since", since.strftime("%Y-%m-%dT%H:%M:%SZ"), "--tail", str(LOG_TAIL), container)


def observe(
    name: str, instance: Instance, entries: dict[str, Entry], now: datetime
) -> tuple[list[Reading], bool]:
    """Leituras de uma instância e se ela respondeu (só então dá para saber de sessão apagada)."""
    whole = Reading(name, f"WuzAPI {name}", instance.affects, instance.service, ok=True)
    try:
        container = container_of(instance.service)
        if not container:
            return [dataclasses.replace(whole, ok=False, cause="off")], False
        users = list_users(container)
    except WatchError as exc:
        print(f"{name}: {exc}", file=sys.stderr)
        return [dataclasses.replace(whole, ok=False, cause="outage")], False

    paired = [u for u in users if u.get("jid")]
    found: list[tuple[Reading, str]] = []  # leitura e jid, para procurar a causa
    for session, (label, affects) in instance.sessions.items():
        mine = [u for u in paired if u.get("name") == session]
        user = next((u for u in mine if is_up(u)), mine[0] if mine else None)
        base = Reading(f"{name}/@{session}", label, affects, instance.service, ok=bool(user and is_up(user)))
        if user is None:
            base = dataclasses.replace(base, cause=MISSING)
        found.append((base, str(user["jid"]) if user else ""))
    for user in users:
        if user.get("name") in instance.sessions:
            continue
        label = f"sessão {clean_label(user.get('name'))} ({name})"
        affects = instance.other_sessions or instance.affects
        base = Reading(
            f"{name}/{user['id']}", label, affects, instance.service, ok=is_up(user), required=False
        )
        found.append((dataclasses.replace(base, paired=bool(user.get("jid"))), str(user.get("jid") or "")))

    fallen = [r.key for r, jid in found if not r.ok and jid]
    log = ""
    if fallen:
        starts = [
            datetime.fromisoformat(entries[k].since) for k in fallen if k in entries and entries[k].since
        ]
        try:
            log = read_log(container, min([*starts, now]) - LOG_LOOKBACK)
        except WatchError as exc:
            print(f"{name}: {exc}", file=sys.stderr)
    readings = [whole]
    for r, jid in found:
        cause, turned_on = find_cause(log, jid) if r.key in fallen else (r.cause, False)
        readings.append(dataclasses.replace(r, cause=cause, turned_on=turned_on, shared_log=len(paired) > 1))
    return readings, True


def is_up(user: dict[str, Any]) -> bool:
    return user.get("loggedIn") is True and user.get("connected") is True


# ------------------------------------------------------------------ e-mail


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Um POST redirecionado vira GET e volta 200 sem ter enviado nada, levando a senha junto."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def mail_settings() -> dict[str, str]:
    env = json.loads(
        docker("service", "inspect", "-f", "{{json .Spec.TaskTemplate.ContainerSpec.Env}}", MAIL_SERVICE)
    )
    settings = dict(item.split("=", 1) for item in env or [] if "=" in item)
    wanted = ("EMAIL_WEBHOOK_URL", "EMAIL_WEBHOOK_SECRET", "ADMIN_ALERT_EMAIL")
    missing = [k for k in wanted if not settings.get(k, "").strip()]
    if missing:
        raise WatchError(f"{MAIL_SERVICE} sem {', '.join(missing)}")
    if urllib.parse.urlsplit(settings["EMAIL_WEBHOOK_URL"].strip()).scheme != "https":
        raise WatchError("EMAIL_WEBHOOK_URL não é https")
    return {k: settings[k].strip() for k in wanted}


def send(mail: Mail) -> None:
    """Levanta WatchError se o n8n não confirmou. Ele só responde `ok` depois que o SMTP aceitou."""
    settings = mail_settings()
    request = urllib.request.Request(
        settings["EMAIL_WEBHOOK_URL"],
        data=json.dumps(
            {
                "type": "admin_alert",
                "to": settings["ADMIN_ALERT_EMAIL"],
                "subject": mail.subject,
                "body_text": mail.body,
            }
        ).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": settings["EMAIL_WEBHOOK_SECRET"],
            "User-Agent": "wuzapi-watch",
        },
        method="POST",
    )
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=MAIL_TIMEOUT) as response:
            answer = json.loads(response.read(4096))
    except urllib.error.HTTPError as exc:
        raise WatchError(f"o webhook de e-mail respondeu {exc.code}") from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise WatchError(f"o webhook de e-mail falhou: {type(exc).__name__}") from None
    if not isinstance(answer, dict) or answer.get("ok") is not True:
        raise WatchError("o webhook de e-mail não confirmou o envio")


# ------------------------------------------------------------------ estado


def read_state(path: pathlib.Path) -> dict[str, Entry]:
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = {key: Entry(**value) for key, value in data["entries"].items()}
    for entry in entries.values():
        for stamp in (entry.since, entry.sent_at, entry.last_alert):
            elapsed(stamp, datetime.now(UTC))
    return entries


def load_state(path: pathlib.Path, spare: pathlib.Path) -> dict[str, Entry]:
    """O mais novo dos dois. A reserva só existe se a última gravação em `path` falhou."""
    for candidate in (spare, path):
        try:
            return read_state(candidate)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            # Estado ilegível não pode calar o alerta: recomeça (no pior caso, repete um aviso).
            print(f"estado ilegível em {candidate}: {type(exc).__name__}", file=sys.stderr)
    return {}


def write_state(path: pathlib.Path, entries: dict[str, Entry]) -> None:
    payload = {"entries": {key: dataclasses.asdict(value) for key, value in entries.items()}}
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise


def save_state(path: pathlib.Path, spare: pathlib.Path, entries: dict[str, Entry]) -> bool:
    """True se gravou no lugar certo. Com o disco cheio, grava na reserva e devolve False."""
    try:
        write_state(path, entries)
    except OSError as exc:
        print(f"não gravei {path} ({exc.strerror}); vai para {spare}", file=sys.stderr)
        try:
            write_state(spare, entries)
        except OSError as again:
            print(f"nem {spare} ({again.strerror}): a contagem desta rodada se perdeu", file=sys.stderr)
        return False
    spare.unlink(missing_ok=True)
    return True


# ------------------------------------------------------------------ execução


def run(
    instances: dict[str, Instance],
    state_path: pathlib.Path,
    spare: pathlib.Path,
    *,
    dry_run: bool = False,
    prefix: str = "",
    deliver: Callable[[Mail], None] = send,
) -> int:
    now = datetime.now(UTC)
    entries = load_state(state_path, spare)
    readings: list[Reading] = []
    for name, instance in instances.items():
        found, answered = observe(name, instance, entries, now)
        readings += found
        if answered:
            forget_missing(entries, name, [r.key for r in found])
    down, back = evaluate(entries, readings, now)
    status = {r.key: entries[r.key].status if r.key in entries else "sem parear" for r in readings}
    print("; ".join(f"{r.label}: {status[r.key]}" for r in readings))

    failed = 0
    try:
        mail_settings()
    except WatchError as exc:
        print(f"o e-mail do alerta não está configurado: {exc}", file=sys.stderr)
        failed = 1
    for keys, is_back in ((down, False), (back, True)):
        if not keys:
            continue
        mail = compose(entries, keys, back=is_back, prefix=prefix)
        if dry_run:
            print(f"\n--- e-mail que sairia ---\n{mail.subject}\n\n{mail.body}")
            continue
        try:
            deliver(mail)
        except WatchError as exc:
            print(f"e-mail não saiu ({exc}); tento de novo na próxima rodada", file=sys.stderr)
            failed = 1
            continue
        mark_sent(entries, keys, now, back=is_back)
        print(f"e-mail enviado: {mail.subject}")
    if not dry_run and not save_state(state_path, spare, entries):
        failed = 1
    return failed


def parse_instance(value: str) -> tuple[str, Instance]:
    name, _, service = value.partition("=")
    if not re.fullmatch(r"[a-z0-9-]+", name) or not re.fullmatch(r"[\w.-]+", service):
        raise argparse.ArgumentTypeError("use nome=servico")
    return name, Instance(service=service, affects="nada, é um ensaio")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Avisa por e-mail quando uma sessão do WuzAPI cai.")
    parser.add_argument("--dry-run", action="store_true", help="não envia nem grava")
    parser.add_argument("--test-mail", action="store_true", help="manda um e-mail de teste e sai")
    parser.add_argument("--state", type=pathlib.Path, default=STATE_FILE)
    parser.add_argument("--instance", type=parse_instance, action="append", help="nome=servico, para ensaio")
    parser.add_argument("--prefix", default="", help="texto antes do assunto, para ensaio")
    args = parser.parse_args(argv)
    if args.instance and args.state == STATE_FILE:
        parser.error("--instance é para ensaio: use também --state, para não mexer no estado real")
    instances = dict(args.instance) if args.instance else INSTANCES
    work = RUNTIME_DIR if args.state == STATE_FILE else args.state.parent
    spare = work / "state-reserva.json"

    try:
        if args.test_mail:
            send(Mail(TEST_SUBJECT, TEST_BODY))
            print("e-mail de teste enviado")
            return 0
        if args.dry_run:  # sem trava: não pode fazer a rodada do timer desistir
            return run(instances, args.state, spare, dry_run=True, prefix=args.prefix)
        work.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(work / ".lock", "w", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("outra verificação em andamento", file=sys.stderr)
                return 1
            return run(instances, args.state, spare, prefix=args.prefix)
    except WatchError as exc:
        print(f"falhou: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
