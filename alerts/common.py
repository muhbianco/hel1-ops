"""O que os alertas da hel1 têm em comum: falar com o Docker e mandar e-mail para o dono.

O e-mail sai pelo fluxo do n8n que a api-agents já usa. URL, senha e destinatário são lidos na hora da
spec do serviço dela, então trocar a senha lá não deixa uma cópia velha aqui. Nada disso é impresso.
"""

from __future__ import annotations

import dataclasses
import http.client
import json
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

BRT = ZoneInfo("America/Sao_Paulo")
DOCKER_TIMEOUT = 15
MAIL_TIMEOUT = 25
MAIL_SERVICE = "api-agents_api_agents"


class AlertError(Exception):
    """Falha de leitura ou de envio, com texto que pode ir para o log."""


@dataclasses.dataclass(frozen=True)
class Mail:
    subject: str
    body: str


def brt(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(BRT).strftime("%d/%m às %Hh%M")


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
        raise AlertError(f"docker {args[0]}: {type(exc).__name__}") from None
    if done.returncode != 0:
        raise AlertError(f"docker {args[0]}: saiu com {done.returncode}")
    # `docker logs` devolve o stderr do container no stderr.
    return done.stdout + (done.stderr if args[0] == "logs" else "")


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
        raise AlertError(f"{MAIL_SERVICE} sem {', '.join(missing)}")
    if urllib.parse.urlsplit(settings["EMAIL_WEBHOOK_URL"].strip()).scheme != "https":
        raise AlertError("EMAIL_WEBHOOK_URL não é https")
    return {k: settings[k].strip() for k in wanted}


def send(mail: Mail) -> None:
    """Levanta AlertError se o n8n não confirmou. Ele só responde `ok` depois que o SMTP aceitou."""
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
            "User-Agent": "hel1-alertas",
        },
        method="POST",
    )
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=MAIL_TIMEOUT) as response:
            answer = json.loads(response.read(4096))
    except urllib.error.HTTPError as exc:
        raise AlertError(f"o webhook de e-mail respondeu {exc.code}") from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise AlertError(f"o webhook de e-mail falhou: {type(exc).__name__}") from None
    if not isinstance(answer, dict) or answer.get("ok") is not True:
        raise AlertError("o webhook de e-mail não confirmou o envio")
