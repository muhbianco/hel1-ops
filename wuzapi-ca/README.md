# WuzAPI da POC do assistente de NFS-e (`wuzapi-ca`)

Instância da WuzAPI só para a POC de emissão de nota pelo WhatsApp, com o número pessoal do dono.
O porquê de ser separada da `wuzapi` (muconnect) e das travas da rota está no cabeçalho de
`docker-stack.yml`. Resumo: a principal continua interna, a sessão do SESI fica intocada, e o
token que vai para o servidor da POC só abre esta instância, só de um IP, só para enviar.

| O quê | Onde |
|---|---|
| Env da stack (admin, chaves globais) | `/root/.wuzapi-ca.env` (600) |
| O que vai para o `.env` da POC (`WUZAPI_TOKEN`, `WUZAPI_HMAC_KEY`) | `/root/.wuzapi-ca-session.env` (600) |
| Rota pública (fechada por padrão) | `https://wapoc.muhbianco.com.br`, só `54.232.15.180`, só `/chat/send/*` e `/session/status` |
| Webhook (de saída) | o que `wuzapi-ca.sh webhook <url>` gravar; evento `Message`, assinado (`x-hmac-signature`, HMAC-SHA256 hex do corpo cru) |

## Subir do zero

```bash
cd /usr/src/hel1-ops && git pull
wuzapi-ca/wuzapi-ca.sh env
python3 scripts/portainer-stack-update.py --create --stack wuzapi-ca \
  --yaml wuzapi-ca/docker-stack.yml --env-file /root/.wuzapi-ca.env --dry-run   # depois sem --dry-run
wuzapi-ca/wuzapi-ca.sh create-session
wuzapi-ca/wuzapi-ca.sh pair 5584XXXXXXXXX      # código para digitar no celular, vale ~1 min
wuzapi-ca/wuzapi-ca.sh status
```

Abrir a rota (só com o registro A de `wapoc` apontando para a hel1):

```bash
python3 scripts/portainer-stack-update.py --stack wuzapi-ca --set-env WUZAPI_CA_EXPOSE=true --dry-run
```

Webhook: só depois de a POC ignorar em silêncio quem não está na lista de teste. Com o número
pessoal, **toda** mensagem que chega ao dono (contatos e grupos) sai neste webhook.

```bash
wuzapi-ca/wuzapi-ca.sh webhook http://54.232.15.180/poc-whatsapp/webhooks/whatsapp
```

## Desligar

| Quero | Comando | Efeito |
|---|---|---|
| Parar de mandar mensagens para a POC | `wuzapi-ca.sh webhook-off` | imediato; o aparelho continua pareado |
| Fechar a rota pública | `--set-env WUZAPI_CA_EXPOSE=false` | a POC não envia mais |
| Desfazer o pareamento | `wuzapi-ca.sh logout` | o aparelho "Assistente NF (POC)" some do celular |
| Token vazou | fechar a rota (de fora ele só funciona por ela) e `logout` | o token não serve mais para nada; um token novo exige recriar a sessão (não automatizado) |
| Tirar tudo | `logout`, depois remover a stack e o volume `wuzapi-ca_wuzapi_ca_data` | |

O dono também desfaz pelo celular: WhatsApp → Aparelhos conectados → "Assistente NF (POC)" → Desconectar.
