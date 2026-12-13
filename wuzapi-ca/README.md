# WuzAPI da POC do assistente de NFS-e (`wuzapi-ca`)

Instância da WuzAPI só para a POC de emissão de nota pelo WhatsApp, com o número **pessoal** do
dono. O porquê de ser separada da `wuzapi` (muconnect), das travas da rota e do relay está no
cabeçalho de `docker-stack.yml`. Resumo:

- a principal continua interna, e a sessão do SESI fica intocada;
- o token que vai para o servidor da POC só abre esta instância, só de um IP, só para enviar;
- nada sai da hel1 sem passar pelo relay. Ele deixa sair só conversa 1:1 com número da lista,
  por HTTPS conferido.

```
POC ──HTTPS, 1 IP, /chat/send/* + /session/status──► Traefik ──► wuzapi-ca
wuzapi-ca ──webhook (rede privada, HMAC de entrada)──► wuzapi-ca-relay ──HTTPS, HMAC da POC──► POC
                                                        └─ descarta grupo, broadcast e número fora da lista
```

| O quê | Onde |
|---|---|
| Env da stack (admin, chaves globais, chaves do relay) | `/root/.wuzapi-ca.env` (600) |
| O que vai para o `.env` da POC (`WUZAPI_TOKEN`, `WUZAPI_HMAC_KEY`) | `/root/.wuzapi-ca-session.env` (600) |
| Rota pública (fechada por padrão) | `https://wapoc.muhbianco.com.br`, só o IP da POC, só `/chat/send/*` e `/session/status` |
| Destino e lista do relay | `WUZAPI_CA_TARGET_URL` (https) e `WUZAPI_CA_ALLOWED_PHONES` no Env da stack; vazios = nada sai |
| Assinatura que a POC confere | `x-hmac-signature`, HMAC-SHA256 hex do corpo cru, com `WUZAPI_HMAC_KEY` |

## Subir do zero

```bash
cd /usr/src/hel1-ops && git pull
wuzapi-ca/wuzapi-ca.sh env
wuzapi-ca/relay/build.sh "$(git rev-parse --short=12 HEAD)"
python3 scripts/portainer-stack-update.py --create --stack wuzapi-ca \
  --yaml wuzapi-ca/docker-stack.yml --env-file /root/.wuzapi-ca.env \
  --set-env WUZAPI_CA_RELAY_TAG=<sha12> --dry-run          # depois sem --dry-run
wuzapi-ca/wuzapi-ca.sh create-session
wuzapi-ca/wuzapi-ca.sh pair 5584XXXXXXXXX      # código para digitar no celular, vale ~1 min
wuzapi-ca/wuzapi-ca.sh status
```

## Ligar para a POC

Quando a POC tiver URL HTTPS, IP de saída e a trava de lista no ar:

```bash
wuzapi-ca/wuzapi-ca.sh allow --dry-run 5511988887777,5521977776666   # depois sem --dry-run
python3 scripts/portainer-stack-update.py --stack wuzapi-ca --dry-run \
  --set-env WUZAPI_CA_TARGET_URL=https://<host da POC>/<caminho> \
  --set-env WUZAPI_CA_EXPOSE=true            # só com o registro A de wapoc apontando para a hel1
wuzapi-ca/wuzapi-ca.sh webhook               # sempre para o relay; não aceita URL
```

`allow` substitui a lista inteira e grava também o LID de cada número
(`WUZAPI_CA_ALLOWED_LIDS`, pares `lid=telefone`). Precisa disso porque o WhatsApp manda quase
toda conversa 1:1 só com o LID (`<n>@lid`), sem o telefone em `SenderAlt`/`RecipientAlt`. Nos
primeiros minutos depois do pareamento (13/12), 14 de 16 mensagens chegaram assim, todas do
próprio dono. Quando passa por um
LID da lista, o relay preenche o `SenderAlt`/`RecipientAlt` vazio com o telefone e assina o
corpo alterado. Número sem LID conhecido só passa quando o evento traz o telefone: rode `allow`
de novo depois da primeira conversa com ele.

Trocar o IP liberado: editar o `ClientIP` da rota em `docker-stack.yml` (dois IPs:
`` (ClientIP(`a/32`) || ClientIP(`b/32`)) ``), commit e stack update com `--yaml`. O container
reinicia (~20 s) e a sessão volta sem parear.

## Desligar

| Quero | Comando | Efeito |
|---|---|---|
| Nada mais sai da hel1 | `wuzapi-ca.sh webhook-off` | imediato; o aparelho continua pareado |
| Tirar alguém da lista | `wuzapi-ca.sh allow <lista nova>` | relay reinicia em segundos |
| Fechar a rota pública | `--set-env WUZAPI_CA_EXPOSE=false` | a POC não envia mais |
| Desfazer o pareamento | `wuzapi-ca.sh logout` | o aparelho "Assistente NF (POC)" some do celular |
| Token vazou | fechar a rota (de fora ele só funciona por ela) e `logout` | o token não serve mais; um novo exige recriar a sessão (não automatizado) |
| Tirar tudo | `logout`, depois remover a stack e o volume `wuzapi-ca_wuzapi_ca_data` | |

O dono também desfaz pelo celular: WhatsApp → Aparelhos conectados → "Assistente NF (POC)" → Desconectar.

## Log

A WuzAPI 1.0.9 não tem nível de log, e `LOG_LEVEL` é ignorado. Ela escreve o token da sessão a
cada start e pareamento. Nunca despejar o log dela; contar com `grep -c`. O relay loga só a
decisão, o id da mensagem e os 4 últimos dígitos, nunca o texto.
