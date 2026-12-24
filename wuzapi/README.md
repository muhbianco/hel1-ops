# WuzAPI na hel1

`docker-stack.yml` é a stack principal. A da POC do CA (`wuzapi-ca`) mora na branch `feat/wuzapi-ca`.

## Alerta de queda

`watch.py` roda a cada 5 minutos pelo `wuzapi-watch.timer` e manda e-mail para o `ADMIN_ALERT_EMAIL` da
api-agents quando uma sessão de WhatsApp cai, com a causa provável e o que fazer. Só lê: não reinicia nada.

**Não confie no `/health` nem no container "healthy".** Em 24/12/2026 o WhatsApp recusou a versão antiga e as
duas sessões ficaram fora 1h40 com tudo verde. Quem diz a verdade são `loggedIn` **e** `connected` do
`/admin/users`, os dois juntos: `loggedIn` continua verdadeiro quando só a conexão cai.

| Situação | O que acontece |
|---|---|
| Sessão fora em 2 verificações seguidas (de 5 a 10 min) | e-mail com a causa e o que fazer |
| Continua fora | um lembrete por dia, até 5 |
| Voltou, em 2 verificações seguidas | e-mail de volta |
| Sessão que fica caindo e voltando | no máximo um aviso de queda por hora |
| Serviço fora do ar ou desligado | o mesmo, falando do serviço |
| Sessão declarada em `INSTANCES` que sumiu, perdeu o pareamento ou foi encerrada pela API | e-mail |
| Sessão de cliente encerrada pela API ou apagada | silêncio: foi de propósito |

Não cobre a hel1 inteira fora, o Docker parado nem o n8n fora, porque o e-mail sai por ele. Se faltar a
configuração de e-mail no serviço da api-agents, o unit falha já na rodada seguinte.

```bash
cd /usr/src/hel1-ops && git pull --ff-only          # o push NÃO atualiza a hel1: o timer roda este checkout
bash wuzapi/install-watch.sh                        # instala o timer e manda um e-mail de teste
python3 -I wuzapi/watch.py --dry-run                # estado agora, sem enviar nem gravar
journalctl -u wuzapi-watch.service -n 20
systemctl disable --now wuzapi-watch.timer          # desliga o alerta
```

Ensaio sem mexer no estado real: `--instance ensaio=<serviço> --state /var/tmp/x/state.json --prefix '[TESTE] '`.

Instância nova ou removida: editar `INSTANCES` em `watch.py` e `WUZAPI_VOLUMES` nos scripts de backup, e
fazer o `git pull` acima. A causa
sai de trechos do log da 1.1.2 (`CAUSES`): ao trocar de versão, conferir se as frases continuam as mesmas.
Se mudarem, o alerta continua saindo, só que sem a causa.

## Backup

Peça `wuzapi` do backup diário: ver `docs/backup-muhbianco.md`.
