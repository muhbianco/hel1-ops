# hel1-ops

Infra compartilhada da VPS **hel1** (Docker Swarm + Traefik + Portainer): a stack do
**Woodpecker CI** e as ferramentas que os pipelines de todos os repos usam para build e deploy.

| Caminho | O quê |
|---|---|
| `woodpecker/docker-stack.yml` | Stack `woodpecker` (server + 1 agent, máx. 2 pipelines simultâneos), `ci.muhbianco.com.br` |
| `traefik/docker-stack.yml` + `traefik/apply.sh` | Stack `traefik` (borda 80/443, provider HTTP da mucommerce); deploy manual na hel1, ver `traefik/README.md` |
| `wuzapi/watch.py` + `systemd/wuzapi-watch.*` | Alerta por e-mail quando uma sessão de WhatsApp cai, ver `wuzapi/README.md` |
| `alerts/backup_watch.py` + `systemd/backup-watch.*` | Aviso por e-mail quando um backup da noite falha ou não roda, ver `docs/backup-muhbianco.md` |
| `scripts/portainer-stack-update.py` | Cria/atualiza stack no Portainer sem segredo passar por chat/log (só nomes de chave e hashes) |
| `scripts/hel1-build` | `docker build` + tags `:<sha12>` (+ extras) + push, com labels OCI |
| `scripts/hel1-deploy` | `docker service update` por serviço com lock, guarda de ordem, verificação, smoke e rollback |
| `scripts/publish-muchat-desktop.sh` | Publica o instalador do Muchat no feed do updater sem nunca sobrescrever um `.exe` |
| `scripts/prune.sh` | Limpeza diária de imagens/cache (cron do Woodpecker) |
| `deployer/Dockerfile` | Imagem `muhrilobianco/ci-deployer` (docker cli + compose + buildx + git + python + scripts) |
| `.woodpecker/` | Lint dos scripts, build da `ci-deployer`, cron de prune |

## Como o deploy funciona agora

**Deploy = commit/merge na branch de produção do repo.** O Woodpecker recebe o webhook do GitHub e roda
`ci` (testes) → `deploy` (build da imagem `:<sha12>` + push + atualização dos serviços). Não existe mais
`git pull` + `build.sh` na VPS no fluxo normal.

| Repo | Branch prod | Deploy |
|---|---|---|
| app-site | master | `hel1-deploy services` → `app-site_app_site` |
| api-agents | main | `hel1-deploy services` → `api-agents_api_agents`, `_celery_worker`, `_celery_beat` |
| mucommerce | main | migração one-shot + `portainer-stack-update --set-env COMMERCE_TAG=<sha12>` |
| muchatwoot | mb/main | build do fork completo + `portainer-stack-update --set-env CHATWOOT_TAG=mb-<base>-<sha12>` |
| for-web | main | imagens locais `muchat-web` e `muchat-space`: só constrói e só recria a que mudou (tag = commit que a construiu, não o do push) |
| muchat | main | overlay `bootstrap.sh` + `docker compose -p stoat build/up`; backend Rust só com `patches/**`; desktop por tag `desktop-v*` |
| hel1-ops | main | build da `ci-deployer` (a stack `woodpecker` é atualizada à mão, ver abaixo) |

`api-cpf` está **desligada** (`docker service scale api-cpf_api_cpf=0`) e sem pipeline. Religar:
`docker service scale api-cpf_api_cpf=1`.

### Garantias do `hel1-deploy`
- **Lock por app** (`/var/lib/hel1-deploy/<app>.lock`): dois deploys do mesmo app nunca rodam juntos.
- **Guarda de ordem**: se o commit já implantado não é ancestral do atual (ou é mais novo), o pipeline
  atrasado sai com `superseded` e não mexe em nada.
- Confere imagem e `UpdateStatus` de cada serviço; o `failure_action: rollback` do YAML devolve a versão
  anterior sozinho se a task nova não sobe.
- Estado e histórico em `/var/lib/hel1-deploy/<app>.{sha,history}` — `hel1-deploy status`.
- **Nunca** cancela push: `WOODPECKER_DEFAULT_CANCEL_PREVIOUS_PIPELINE_EVENTS=pull_request`.

### Segredos
Nenhum segredo fica no Woodpecker nem nos YAML. Os steps de deploy (repos **Trusted → volumes**) montam
read-only arquivos que já existem no host:

| Arquivo no host | Usado por |
|---|---|
| `/root/.docker/config.json` | push no Docker Hub (login do host) |
| `/root/.portainer-token` | `portainer-stack-update` (commerce, chatwoot) |
| `/root/.mucommerce.env`, `/root/.mucommerce-minio.env` | migração do commerce |
| `/usr/src/stoat/.env` (via `/usr/src/stoat` montado) | `docker compose -p stoat` do muchat |
| `/root/.muhbianco-backup-b2.env` | backup da plataforma (só o job lê; nenhum serviço) |
| `/root/.mucommerce-backup-b2.env` | backup das lojas (no repo mucommerce) |

Se o push para o Docker Hub falhar por credencial (credential helper no host), criar os secrets
`docker_username` / `docker_password` no Woodpecker (só evento `push`) e trocar o step para `docker login`.

## Subir a stack `woodpecker` (uma vez)

Pré-requisitos: DNS `A ci.muhbianco.com.br → hel1`; GitHub **OAuth App** (não GitHub App) com homepage
`https://ci.muhbianco.com.br` e callback `https://ci.muhbianco.com.br/authorize`.

```bash
# na hel1, como root
git clone https://github.com/muhbianco/hel1-ops.git /usr/src/hel1-ops
# /root/.woodpecker.env (chmod 600): WOODPECKER_GITHUB_CLIENT=..., WOODPECKER_GITHUB_SECRET=...
# o agent secret é gerado direto no arquivo, sem aparecer na tela:
for k in WOODPECKER_AGENT_SECRET WOODPECKER_GRPC_SECRET; do
  grep -q "^$k=" /root/.woodpecker.env 2>/dev/null || \
    (umask 077; printf '%s=%s\n' "$k" "$(openssl rand -hex 32)" >> /root/.woodpecker.env)
done
cd /usr/src/hel1-ops
python3 scripts/portainer-stack-update.py --create --stack woodpecker \
  --yaml woodpecker/docker-stack.yml --env-file /root/.woodpecker.env --dry-run
python3 scripts/portainer-stack-update.py --create --stack woodpecker \
  --yaml woodpecker/docker-stack.yml --env-file /root/.woodpecker.env
```

Primeira imagem `ci-deployer` (depois ela se builda sozinha pelo pipeline):

```bash
cd /usr/src/hel1-ops && T=$(git rev-parse --short=12 HEAD)
docker build --pull -f deployer/Dockerfile -t muhrilobianco/ci-deployer:$T . \
  && docker tag muhrilobianco/ci-deployer:$T muhrilobianco/ci-deployer:1 \
  && docker push muhrilobianco/ci-deployer:$T && docker push muhrilobianco/ci-deployer:1
```

### Configurar no Woodpecker (UI, conta admin `muhbianco`)
1. Login com GitHub → **Add repository** para: `app-site`, `api-agents`, `mucommerce`, `muchatwoot`,
   `for-web`, `muchat`, `hel1-ops`.
2. Em cada repo → Settings → Project: **Trusted → Volumes** ligado (steps de deploy montam `docker.sock`
   e arquivos do host). Timeout: 60 min (padrão); **120 min** em `muchat` e `muchatwoot`.
3. `muchat`: Settings → Project → permitir o evento **Tag** (release do desktop).
4. `hel1-ops`: Settings → Crons → `prune-daily`, `0 4 * * *`, branch `main`.

### Atualizar a stack `woodpecker`
Editar `woodpecker/docker-stack.yml`, commit/push, e na hel1:

```bash
cd /usr/src/hel1-ops && git pull --ff-only
python3 scripts/portainer-stack-update.py --stack woodpecker --yaml woodpecker/docker-stack.yml --dry-run
python3 scripts/portainer-stack-update.py --stack woodpecker --yaml woodpecker/docker-stack.yml
```

## Trocar a versão do Woodpecker ou reiniciar a hel1

1. Esperar a fila zerar: nada rodando, na espera ou aguardando dependência. Cortar um pipeline no meio já soltou
   um deploy sem o resultado dos testes (24/12/2026).
2. Desde a 3.21, **a pausa da fila sobrevive ao reinício**. Quem pausar precisa retomar depois (Admin → Queue),
   senão todo push fica parado em silêncio.
3. Na troca de versão, subir o server primeiro e o agent só com ele saudável: o agent que não acha o server cai, e
   o Swarm desfaz a troca dele sozinho. Imagem sempre com digest, nunca a etiqueta `v3`, que muda.
4. Conferir a versão que está rodando nos dois serviços, e não só o retorno do Portainer.

"Repair" num repositório troca o segredo do webhook: um push durante o clique se perde. Não é passo de atualização.

## Rollback
1. Preferido: `git revert <commit>` + push na branch de produção (produção continua = branch).
2. Rápido (serviços): na hel1, `docker run --rm -v /var/run/docker.sock:/var/run/docker.sock
   -v /var/lib/hel1-deploy:/var/lib/hel1-deploy muhrilobianco/ci-deployer:1 hel1-deploy rollback --app <app>`.
3. commerce / chatwoot: `portainer-stack-update.py --stack <stack> --yaml <yaml do repo> --set-env
   COMMERCE_TAG=<sha12 anterior>` (ou `CHATWOOT_TAG`). Migração do commerce é expand-first.

## Break-glass (Woodpecker fora do ar)
O fluxo antigo continua possível: `git pull --ff-only` em `/usr/src/<repo>`, `docker build`/`push`
com tag `:<sha12>` e `hel1-deploy`/`portainer-stack-update` à mão. Ver a skill `deploy` do workspace.

## Backup da plataforma

`scripts/backup-muhbianco.sh` manda para o Backblaze B2 (bucket `app-muhbianco`) tudo que não
volta com um `git push`: `api_agents`, os Postgres (n8n, Typebot, wiki), o pgvector (KB do
agente e Chatwoot), o Mongo do Muchat — incluindo o bot de estudo —, o SQLite do portal da família
Premium (`yt-family`, pela cópia diária que o app grava no volume), o pareamento das sessões de
WhatsApp (WuzAPI) e os arquivos: mídia e config
do Muchat, MinIO da plataforma e volumes (anexos do Chatwoot, avatares, stacks do Portainer).
Timer diário às 03:45 UTC. Instalação, retenção e restore: [docs/backup-muhbianco.md](docs/backup-muhbianco.md).

As lojas têm o backup irmão no outro repo (`mucommerce/infra/backup/`, bucket `mu-commerce`), às
03:25 UTC — cada job no seu bucket e no seu horário, para não disputarem CPU e disco na mesma janela.

## Firewall do host (`mb-guard`)

`systemd/mb-guard.nft` (em `/etc/nftables.d/`) é a tabela `inet mb_guard`, carregada pela unit
`systemd/mb-guard.service`. Ela derruba o que chega pela `eth0` nas portas que só servem dentro da
hel1: 3306 (MariaDB, use túnel SSH), 9000 (Portainer por HTTP; o acesso é por
`https://portainer.muhbianco.com.br`) e 2377/tcp, 7946/tcp+udp e 4789/udp (Swarm de um nó só).
Público fica só 22, 80/443 (Traefik) e o Muchat: 7881/tcp, 7882/udp, 3478/tcp+udp.

Porta publicada pelo Docker passa por DNAT e não pelo hook `input`. Por isso a 9000 tem regra também
na cadeia `forward` (IPv4). No IPv6 quem atende é o `docker-proxy`, que o `input` já pega.

```bash
# na hel1, como root, com o arquivo do commit em /root/mb-guard.nft
nft -c -f /root/mb-guard.nft
install -m 644 /root/mb-guard.nft /etc/nftables.d/mb-guard.nft && systemctl restart mb-guard
nft list table inet mb_guard
```

Para pôr um segundo nó no Swarm, libere o endereço dele antes de rodar o `join`.
