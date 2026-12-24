#!/usr/bin/env bash
# Backup da plataforma MuhBianco para o Backblaze B2: tudo que não se refaz com um `git push`.
#
#   bash scripts/backup-muhbianco.sh            # o que o timer do systemd chama
#   DRY_RUN=1 bash scripts/backup-muhbianco.sh  # faz tudo menos o upload
#   PECAS="mariadb mongo" bash scripts/backup-muhbianco.sh   # só algumas peças
#
# Credenciais em /root/.muhbianco-backup-b2.env (600), instaladas pelo
# `set-backup-credentials-muhbianco.sh`. Nenhum valor aparece na saída nem na linha de comando.
#
# Mesmo desenho do backup do mucommerce: nunca apaga nada (retenção é regra de
# ciclo de vida no bucket, e chave que apaga backup não protege contra invasor), confere
# decifrando antes de enviar, senha por descritor de arquivo, chaves do B2 no contêiner por nome.
#
# Duas decisões próprias daqui:
#
# 1. **Uma peça, um arquivo.** São bancos de tecnologias diferentes e diretórios de serviços
#    diferentes; cada um se restaura sozinho. Peça que falha não derruba as outras — todas rodam
#    e o job fecha em erro no fim dizendo quais quebraram. Backup parcial é melhor que nenhum.
# 2. **Os dados do Chatwoot moram no pgvector.** Não é engano de leitura: o container `pgvector`
#    hospeda `api_agents_kb` (a KB do agente, com embeddings) e também o Postgres do Chatwoot.
#
# As peças rodam como `peca || …`, e isso desliga o `set -e` dentro delas: cada comando que pode falhar
# precisa do seu `|| return 1`. Sem ele, um tar cortado no meio subia e contava como sucesso.
#
# O que NÃO entra aqui, de propósito:
#   - `gazettes` e `emissao-nf` no MinIO: não são da plataforma MuhBianco.
#   - Redis: efêmero por desenho (fila e cache; o outbox garante reentrega).
set -euo pipefail

ENV_BACKUP="${ENV_BACKUP:-/root/.muhbianco-backup-b2.env}"
AWS_IMAGE="${AWS_IMAGE:-amazon/aws-cli:2.37.1}"
ESTADO="${ESTADO:-/var/lib/muhbianco-backup}"
DRY_RUN="${DRY_RUN:-0}"
PECAS_TODAS="mariadb postgres pgvector mongo ytfamily wuzapi arquivos artefatos"
PECAS="${PECAS:-$PECAS_TODAS}"

VOLUMES_DIR="${VOLUMES_DIR:-/var/lib/docker/volumes}"
STOAT_DIR="${STOAT_DIR:-/usr/src/stoat}"
YT_VOLUME="${YT_VOLUME:-yt-family_data}"
# nome no backup:volume, uma entrada por instância do WuzAPI.
WUZAPI_VOLUMES="${WUZAPI_VOLUMES:-principal:wuzapi_wuzapi_data poc-ca:wuzapi-ca_wuzapi_ca_data}"

# Bancos por servidor. Nome do container resolvido na hora: o Swarm troca o sufixo a cada deploy.
PG_DBS="${PG_DBS:-n8n_queue typebot wiki}"
PGVECTOR_DBS="${PGVECTOR_DBS:-api_agents_kb chatwoot_production chatwoot}"
MARIA_SCHEMAS="${MARIA_SCHEMAS:-api_agents}"
MONGO_DBS="${MONGO_DBS:-revolt muchat_study muchat_space}"

[ -r "$ENV_BACKUP" ] || { echo "credenciais ilegíveis: $ENV_BACKUP" >&2; exit 2; }
set -a
# shellcheck disable=SC1090
. "$ENV_BACKUP"
set +a

for v in MUHBIANCO_BACKUP_ENDPOINT MUHBIANCO_BACKUP_REGION MUHBIANCO_BACKUP_BUCKET \
         MUHBIANCO_BACKUP_KEY_ID MUHBIANCO_BACKUP_APP_KEY MUHBIANCO_BACKUP_PASSPHRASE; do
  [ -n "${!v:-}" ] || { echo "faltou $v em $ENV_BACKUP" >&2; exit 2; }
done

for t in mariadb-dump zstd gpg tar docker; do
  command -v "$t" >/dev/null || { echo "$t não encontrado" >&2; exit 2; }
done

CARIMBO="$(date -u +%Y%m%dT%H%M%SZ)"
TMP="$(mktemp -d /var/tmp/muhbianco-backup.XXXXXX)"
chmod 700 "$TMP"
# Os dumps em claro vivem aqui dentro; sair sem apagar deixaria tudo legível em /var/tmp.
trap 'rm -rf "$TMP"' EXIT

export AWS_ACCESS_KEY_ID="$MUHBIANCO_BACKUP_KEY_ID"
export AWS_SECRET_ACCESS_KEY="$MUHBIANCO_BACKUP_APP_KEY"
export AWS_DEFAULT_REGION="$MUHBIANCO_BACKUP_REGION"

FALHAS=()
ENVIADOS=()

cifrar() {
  gpg --batch --yes --quiet --pinentry-mode loopback \
      --symmetric --cipher-algo AES256 --digest-algo SHA512 \
      --s2k-mode 3 --s2k-digest-algo SHA512 --s2k-count 65011712 \
      --compress-algo none \
      --passphrase-fd 3 -o "$1" 3<<<"$MUHBIANCO_BACKUP_PASSPHRASE"
}

decifrar() {
  gpg --batch --quiet --pinentry-mode loopback --decrypt \
      --passphrase-fd 3 "$1" 3<<<"$MUHBIANCO_BACKUP_PASSPHRASE"
}

# Container do Swarm pelo nome do serviço: o sufixo muda a cada deploy.
container() {
  docker ps --filter "name=$1" --format '{{.Names}}' | head -1
}

aws_s3() {
  local arquivo="$1" nome="$2"; shift 2
  docker run --rm \
    -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_DEFAULT_REGION \
    -v "$arquivo:/tmp/$nome:ro" \
    "$AWS_IMAGE" --endpoint-url "$MUHBIANCO_BACKUP_ENDPOINT" "$@"
}

enviar() {
  local arquivo="$1" prefixo="$2"
  local nome tamanho remoto
  nome="$(basename "$arquivo")"
  tamanho="$(stat -c %s "$arquivo")"

  if [ "$DRY_RUN" = "1" ]; then
    echo "      DRY_RUN=1: ${prefixo}/${nome} ($tamanho bytes) não enviado"
    ENVIADOS+=("(dry-run) ${prefixo}/${nome}")
    return 0
  fi

  aws_s3 "$arquivo" "$nome" s3 cp "/tmp/$nome" \
    "s3://${MUHBIANCO_BACKUP_BUCKET}/daily/${prefixo}/${nome}" --only-show-errors || return 1
  remoto="$(aws_s3 "$arquivo" "$nome" s3api head-object \
    --bucket "$MUHBIANCO_BACKUP_BUCKET" --key "daily/${prefixo}/${nome}" \
    --query ContentLength --output text | tr -d '\r')"
  [ "$remoto" = "$tamanho" ] || {
    echo "tamanho no bucket ($remoto) difere do local ($tamanho)" >&2; return 1; }
  echo "      daily/${prefixo}/${nome} confere ($tamanho bytes)"
  ENVIADOS+=("daily/${prefixo}/${nome} ${tamanho}")

  if [ "$(date -u +%u)" = "7" ]; then
    aws_s3 "$arquivo" "$nome" s3 cp \
      "s3://${MUHBIANCO_BACKUP_BUCKET}/daily/${prefixo}/${nome}" \
      "s3://${MUHBIANCO_BACKUP_BUCKET}/weekly/${prefixo}/${nome}" --only-show-errors || {
        echo "a cópia semanal de ${nome} falhou (a diária subiu)" >&2; return 1; }
    echo "      weekly/${prefixo}/${nome} (domingo)"
    ENVIADOS+=("weekly/${prefixo}/${nome}")
  fi
}

# Fecha o ciclo de um dump SQL: comprime, cifra, decifra de volta conferindo a marca, envia.
fechar_sql() {
  local bruto="$1" cifrado="$2" marca="$3" prefixo="$4"
  tail -c 300 "$bruto" | grep -q "$marca" || {
    echo "dump sem marca de conclusão ($marca)" >&2; return 1; }
  echo "      $(stat -c %s "$bruto") bytes"
  nice -n 19 zstd -9 -q -c "$bruto" | cifrar "$cifrado" || return 1
  decifrar "$cifrado" | zstd -d -q -c | tail -c 300 | grep -q "$marca" || {
    echo "o dump cifrado não volta íntegro; nada foi enviado" >&2; return 1; }
  rm -f "$bruto"
  enviar "$cifrado" "$prefixo"
}

# ------------------------------------------------------------------ MariaDB (api_agents)
peca_mariadb() {
  local schema bruto cifrado erro=0
  for schema in $MARIA_SCHEMAS; do
    echo "[mariadb] $schema"
    bruto="$TMP/${schema}.sql"
    cifrado="$TMP/${schema}-${CARIMBO}.sql.zst.gpg"
    nice -n 19 ionice -c3 mariadb-dump \
      --single-transaction --hex-blob --routines --events --triggers \
      --default-character-set=utf8mb4 "$schema" >"$bruto" || { erro=1; continue; }
    fechar_sql "$bruto" "$cifrado" 'Dump completed' "mariadb" || erro=1
  done
  return "$erro"
}

# ------------------------------------------------------------------ Postgres (n8n, typebot…)
dump_postgres() {
  local alvo="$1" prefixo="$2" dbs="$3"
  local nome db bruto cifrado erro=0
  nome="$(container "$alvo")"
  [ -n "$nome" ] || { echo "container de $alvo não está de pé" >&2; return 1; }
  for db in $dbs; do
    echo "[$prefixo] $db"
    bruto="$TMP/${prefixo}-${db}.sql"
    cifrado="$TMP/${prefixo}-${db}-${CARIMBO}.sql.zst.gpg"
    # `--no-owner`: restaurar noutro cluster não pode depender dos papéis daqui.
    docker exec "$nome" pg_dump -U postgres --no-owner --clean --if-exists "$db" >"$bruto" || {
      echo "pg_dump de $db falhou" >&2; erro=1; continue; }
    fechar_sql "$bruto" "$cifrado" 'PostgreSQL database dump complete' "$prefixo" || erro=1
  done
  return "$erro"
}

peca_postgres() { dump_postgres postgres_postgres postgres "$PG_DBS"; }
peca_pgvector() { dump_postgres pgvector_pgvector pgvector "$PGVECTOR_DBS"; }

# ------------------------------------------------------------------ MongoDB (muchat, study bot e espaço)
peca_mongo() {
  local nome cifrado db
  nome="$(container stoat-database)"
  [ -n "$nome" ] || { echo "mongo do muchat não está de pé" >&2; return 1; }
  echo "[mongo] ${MONGO_DBS}"
  local dir="$TMP/mongo" bruto="$TMP/muchat.tar"
  cifrado="$TMP/muchat-${CARIMBO}.tar.zst.gpg"
  mkdir -p "$dir"
  # Um arquivo por banco: o restore de um deles não obriga a mexer no outro
  # (`mongorestore --archive=<arquivo>`).
  for db in $MONGO_DBS; do
    docker exec "$nome" mongodump --quiet --db "$db" --archive >"$dir/${db}.archive" || {
      echo "mongodump de $db falhou" >&2; return 1; }
    [ -s "$dir/${db}.archive" ] || { echo "mongodump de $db veio vazio" >&2; return 1; }
  done

  tar -C "$dir" -cf "$bruto" . || return 1
  nice -n 19 zstd -9 -q -c "$bruto" | cifrar "$cifrado" || return 1
  local itens
  itens="$(decifrar "$cifrado" | zstd -d -q -c | tar -tf - | wc -l)" || {
    echo "o arquivo do mongo não volta íntegro; nada foi enviado" >&2; return 1; }
  [ "$itens" -gt 0 ] || { echo "o arquivo do mongo volta vazio" >&2; return 1; }
  echo "      $itens arquivos conferidos"
  rm -rf "$bruto" "$dir"
  enviar "$cifrado" "mongo"
}

# ------------------------------------------------------------------ SQLite do yt-family
# Abre o arquivo só para leitura e sem tocar nele (`immutable=1`: sem trava e sem criar -wal/-shm
# ao lado) e confere `PRAGMA integrity_check` e as tabelas do esquema inicial. Imprime as contagens.
# python3 porque a hel1 não tem o `sqlite3` de linha de comando.
conferir_sqlite_yt() {
  python3 -I - "$1" <<'PY'
import sqlite3
import sys
from urllib.parse import quote

TABLES = ("members", "payments", "credits", "subscriptions")
path = sys.argv[1]
try:
    con = sqlite3.connect(f"file:{quote(path)}?mode=ro&immutable=1", uri=True)
    try:
        check = [row[0] for row in con.execute("PRAGMA integrity_check")]
        names = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = [t for t in TABLES if t not in names]
        counts = {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in TABLES if t in names}
        version = con.execute("PRAGMA user_version").fetchone()[0]
    finally:
        con.close()
except sqlite3.Error as exc:
    print(f"o SQLite recusou {path}: {exc}", file=sys.stderr)
    sys.exit(1)
if check != ["ok"]:
    print("integrity_check: " + "; ".join(check[:5]), file=sys.stderr)
    sys.exit(1)
if missing:
    print("faltam tabelas: " + ", ".join(missing), file=sys.stderr)
    sys.exit(1)
print(f"esquema v{version}; " + " ".join(f"{t}={n}" for t, n in counts.items()))
PY
}

# O livro de créditos do portal da família Premium (meses pagos, estornos, ajustes, histórico do MP).
# O app grava em WAL: o `yt.db` do volume sozinho não é o banco (o que acabou de entrar mora no
# `-wal`), e copiar os três arquivos vivos pega um meio-termo. A fonte é a cópia diária que o
# próprio app faz com a API de backup do SQLite (`/data/backups/yt-AAAA-MM-DD.db`, uma por dia UTC,
# logo depois da meia-noite, 14 guardadas): consistente e sem entrar no contêiner. O preço é o
# RPO — o B2 fica com o livro da meia-noite UTC; o resto se refaz pelo histórico do Mercado Pago.
peca_ytfamily() {
  local base origem dia contagens bruto cifrado volta
  command -v python3 >/dev/null || { echo "python3 não encontrado" >&2; return 1; }
  base="$(docker volume inspect "$YT_VOLUME" --format '{{.Mountpoint}}')" || base=""
  [ -n "$base" ] || { echo "volume $YT_VOLUME não encontrado" >&2; return 1; }
  # `-mmin +1`: a cópia mexida no último minuto pode ser a do dia ainda sendo escrita (contêiner
  # que acabou de subir); nesse caso vai a de ontem. Os nomes ordenam por data.
  origem="$(find "$base/backups" -maxdepth 1 -type f -name 'yt-????-??-??.db' -mmin +1 \
    | sort | tail -1)"
  [ -n "$origem" ] || { echo "nenhuma cópia diária em $base/backups" >&2; return 1; }
  dia="$(basename "$origem" .db)"
  dia="${dia#yt-}"
  echo "[ytfamily] $(basename "$origem")"

  bruto="$TMP/yt.db"
  volta="$TMP/yt-volta.db"
  cifrado="$TMP/yt-family-${CARIMBO}.db.zst.gpg"
  cp "$origem" "$bruto" || return 1
  contagens="$(conferir_sqlite_yt "$bruto")" || {
    echo "a cópia do app não passa na conferência; nada foi enviado" >&2; return 1; }
  echo "      $(stat -c %s "$bruto") bytes; $contagens"
  nice -n 19 zstd -9 -q -c "$bruto" | cifrar "$cifrado"
  decifrar "$cifrado" | zstd -d -q -c >"$volta"
  cmp -s "$bruto" "$volta" || {
    echo "o banco cifrado não volta igual; nada foi enviado" >&2; return 1; }
  rm -f "$bruto" "$volta"
  enviar "$cifrado" "ytfamily" || return 1

  # Enviada a cópia, a idade dela: o laço do app que grava as cópias pode parar sem derrubar o
  # portal, e aí o B2 receberia o mesmo livro velho todo dia sem ninguém notar.
  case "$dia" in
    "$(date -u +%F)" | "$(date -u -d yesterday +%F)") ;;
    *) echo "a cópia diária mais recente do yt-family é de $dia: o app parou de gravá-las?" >&2
       return 1 ;;
  esac
}

# ------------------------------------------------------------------ WuzAPI (sessões do WhatsApp)
# Copia o banco vivo para $2 com a API de backup do SQLite: uma transação de leitura só, sem parar o
# serviço nem travar quem grava. Depois tira da cópia o `message_history` e confere. Sai com as contagens.
copiar_wuzapi() {
  python3 -I - "$1" "$2" <<'PY'
import sqlite3
import sys
from urllib.parse import quote

TABLES = ("users", "migrations", "whatsmeow_device", "whatsmeow_identity_keys", "whatsmeow_sessions")
source, target = sys.argv[1:]
try:
    live = sqlite3.connect(f"file:{quote(source)}?mode=ro", uri=True, timeout=30)
    copy = sqlite3.connect(target, isolation_level=None)
    try:
        live.backup(copy)
        # A cópia herda o modo WAL; um arquivo só não pode depender de um `-wal` ao lado.
        copy.execute("PRAGMA journal_mode=DELETE")
        names = {row[0] for row in copy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = [t for t in TABLES if t not in names]
        if missing:
            sys.exit("faltam tabelas: " + ", ".join(missing))
        if "message_history" in names:
            copy.execute("DELETE FROM message_history")
        copy.execute("VACUUM")
        check = [row[0] for row in copy.execute("PRAGMA integrity_check")]
        counts = {t: copy.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in TABLES}
    finally:
        copy.close()
        live.close()
except sqlite3.Error as exc:
    sys.exit(f"o SQLite recusou {source}: {exc}")
if check != ["ok"]:
    sys.exit("integrity_check: " + "; ".join(check[:5]))
print(" ".join(f"{t.removeprefix('whatsmeow_')}={n}" for t, n in counts.items()))
PY
}

# O pareamento de cada número: sem este banco, todo número tem de ser pareado de novo no celular.
# O `message_history` (conversas da época em que a 1.0.9 gravava tudo) fica de fora: nenhum sistema
# nosso lê, o pareamento não depende dele, e são conversas pessoais que não precisam sair da hel1.
# O `users.db` do volume também: a 1.1 copiou tudo dele para o `main.db` e não o usa mais.
peca_wuzapi() {
  local item erro=0
  command -v python3 >/dev/null || { echo "python3 não encontrado" >&2; return 1; }
  for item in $WUZAPI_VOLUMES; do
    enviar_wuzapi "${item%%:*}" "${item#*:}" || erro=1
    # Com ou sem erro: sobra desta peça não pode tirar o espaço das que rodam depois.
    rm -f "$TMP"/wuzapi-*
  done
  return "$erro"
}

enviar_wuzapi() {
  local nome="$1" volume="$2" base bruto volta cifrado contagens
  echo "[wuzapi] $nome"
  base="$(docker volume inspect "$volume" --format '{{.Mountpoint}}')" || base=""
  [ -n "$base" ] || { echo "volume $volume não encontrado" >&2; return 1; }
  bruto="$TMP/wuzapi-${nome}.db"
  volta="$TMP/wuzapi-${nome}-volta.db"
  cifrado="$TMP/wuzapi-${nome}-${CARIMBO}.db.zst.gpg"
  contagens="$(copiar_wuzapi "$base/main.db" "$bruto")" || {
    echo "a cópia de $nome não passa na conferência; nada foi enviado" >&2; return 1; }
  echo "      $(stat -c %s "$bruto") bytes; $contagens"
  nice -n 19 zstd -9 -q -c "$bruto" | cifrar "$cifrado" || return 1
  decifrar "$cifrado" | zstd -d -q -c >"$volta" || return 1
  cmp -s "$bruto" "$volta" || {
    echo "o banco cifrado de $nome não volta igual; nada foi enviado" >&2; return 1; }
  enviar "$cifrado" "wuzapi" || return 1
  # Vai para o B2 mesmo assim (os de antes continuam lá), mas sem aparelho não é cópia de pareamento.
  case " $contagens " in
    *" device=0 "*) echo "o banco de $nome não tem aparelho pareado" >&2; return 1 ;;
  esac
}

# ------------------------------------------------------------------ arquivos e volumes
# Um tar por grupo, com os caminhos que o serviço precisa para voltar a existir.
# EXCLUIR: caminhos (relativos à base) que ficam de fora deste tar.
tar_grupo() {
  local nome="$1" base="$2"; shift 2
  local cifrado="$TMP/${nome}-${CARIMBO}.tar.zst.gpg"
  local existentes=() ausentes=() alvo excluir=() estados itens
  for alvo in ${EXCLUIR:-}; do excluir+=("--exclude=$alvo"); done
  for alvo in "$@"; do
    if [ -e "$base/$alvo" ]; then existentes+=("$alvo"); else ausentes+=("$alvo"); fi
  done
  [ ${#existentes[@]} -gt 0 ] || { echo "nada a empacotar em $base para $nome" >&2; return 1; }

  echo "[arquivos] $nome: ${existentes[*]}"
  nice -n 19 ionice -c3 tar -C "$base" "${excluir[@]}" -cf - "${existentes[@]}" \
    | nice -n 19 zstd -9 -q -c | cifrar "$cifrado"
  estados=("${PIPESTATUS[@]}")
  # O tar sai com 1 quando um arquivo muda durante a leitura, o que é normal com o serviço de pé.
  # Acima disso ele parou no meio.
  if [ "${estados[0]}" -gt 1 ] || [ "${estados[1]}" -ne 0 ] || [ "${estados[2]}" -ne 0 ]; then
    echo "o tar de $nome não terminou (${estados[*]}); nada foi enviado" >&2; return 1
  fi
  itens="$(decifrar "$cifrado" | zstd -d -q -c | tar -tf - | wc -l)" || {
    echo "o tar de $nome não volta íntegro; nada foi enviado" >&2; return 1; }
  [ "$itens" -gt 0 ] || { echo "o tar de $nome volta vazio" >&2; return 1; }
  echo "      $itens itens conferidos"
  enviar "$cifrado" "arquivos" || return 1
  # O que existe já subiu, mas pasta que sumiu não pode virar backup "completo".
  [ ${#ausentes[@]} -eq 0 ] || {
    echo "não existe em $base: ${ausentes[*]}" >&2; return 1; }
}

peca_arquivos() {
  local erro=0
  # Muchat: mídia do MinIO próprio e a configuração que o Stoat não reconstrói sozinho.
  # `brand/public/download` fica de fora: são os instaladores publicados, que não mudam e
  # sobem pela peça `artefatos` (o porquê está lá).
  EXCLUIR="brand/public/download" tar_grupo muchat "$STOAT_DIR" \
    data/minio Revolt.toml stoat.json Caddyfile livekit.yml brand/public || erro=1
  # MinIO da plataforma: anexos do Typebot e os artefatos de agendamento do agente.
  tar_grupo minio-plataforma "$VOLUMES_DIR/minio_data/_data" \
    typebot schedule-artifacts || erro=1
  # Volumes: anexos do Chatwoot, avatares do agente e as stacks do Portainer (que guardam a
  # forma de cada serviço — sem elas o resgate vira arqueologia).
  tar_grupo volumes "$VOLUMES_DIR" \
    chatwoot_chatwoot_storage/_data api-agents_api_agents_avatars/_data \
    portainer_data/_data || erro=1
  return "$erro"
}

# ------------------------------------------------------------------ artefatos publicados
# O feed do electron-updater (`Muchat-Setup-*.exe`, `*.apk`, `latest.yml`): arquivos grandes que
# **nunca mudam** depois de publicados — o `publish-muchat-desktop.sh` recusa sobrescrever, porque
# o updater de quem já instalou confere o sha512 de cada um. Perder isso quebra a atualização
# desses clientes, então precisa de cópia; mas cifrar e reenviar 400 MB por dia é desperdício.
#
# Daí `s3 sync` em vez de tar: só sobe o que ainda não está no bucket, então o dia seguinte a um
# release manda só o arquivo novo. Sem `--delete`: aqui também nada é apagado. Sem cifragem: são
# exatamente os bytes que qualquer um baixa de chat.muhbianco.com.br, e assim o resgate é copiar
# de volta, sem depender da senha.
peca_artefatos() {
  local origem="$STOAT_DIR/brand/public/download"
  local locais remotos
  [ -d "$origem" ] || { echo "sem feed do desktop em $origem" >&2; return 1; }

  echo "[artefatos] feed do Muchat desktop"
  if [ "$DRY_RUN" = "1" ]; then
    echo "      DRY_RUN=1: sync de $(du -sh "$origem" | cut -f1) não enviado"
    return 0
  fi

  docker run --rm \
    -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_DEFAULT_REGION \
    -v "$origem:/src:ro" \
    "$AWS_IMAGE" --endpoint-url "$MUHBIANCO_BACKUP_ENDPOINT" \
    s3 sync /src "s3://${MUHBIANCO_BACKUP_BUCKET}/artefatos/muchat-download/" --only-show-errors || {
      echo "a sincronização do feed falhou" >&2; return 1; }

  # Conferência possível para um sync: o bucket não pode ter menos arquivos que o servidor.
  locais="$(find "$origem" -type f | wc -l)"
  remotos="$(docker run --rm \
    -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_DEFAULT_REGION \
    "$AWS_IMAGE" --endpoint-url "$MUHBIANCO_BACKUP_ENDPOINT" \
    s3api list-objects-v2 --bucket "$MUHBIANCO_BACKUP_BUCKET" \
    --prefix "artefatos/muchat-download/" --query "length(Contents)" --output text | tr -d "\r")"
  [ "$remotos" != "None" ] && [ "$remotos" -ge "$locais" ] || {
    echo "o bucket tem $remotos arquivos e o servidor $locais" >&2; return 1; }
  echo "      $remotos arquivos no bucket ($locais no servidor)"
  ENVIADOS+=("artefatos/muchat-download/ ${remotos} arquivos")
}

for peca in $PECAS; do
  # Peça que quebra não leva as outras junto: o erro é somado e reportado no fim.
  "peca_${peca}" || FALHAS+=("$peca")
done

echo
if [ ${#ENVIADOS[@]} -gt 0 ]; then
  printf 'enviado: %s\n' "${ENVIADOS[@]}"
fi

if [ ${#FALHAS[@]} -gt 0 ]; then
  echo "FALHOU: ${FALHAS[*]}" >&2
  exit 1
fi

# O `last-success` quer dizer "a plataforma inteira subiu": é o que o backup-watch confere de manhã.
if [ "$DRY_RUN" = "1" ] || [ "$PECAS" != "$PECAS_TODAS" ]; then
  echo "pronto. Ensaio ou rodada parcial: não conta como o backup da noite."
  exit 0
fi

# Num temporário e depois `mv`: disco cheio não pode apagar o registro do último backup bom.
mkdir -p "$ESTADO"
if ! { printf '%s %s\n' "$CARIMBO" "${ENVIADOS[*]}" >"$ESTADO/.last-success.novo" \
       && mv "$ESTADO/.last-success.novo" "$ESTADO/last-success"; }; then
  echo "SEM REGISTRO: tudo subiu, mas não gravei $ESTADO/last-success" >&2
  exit 1
fi
echo "pronto."
