#!/usr/bin/env bash
# Operação da WuzAPI da POC do assistente de NFS-e (stack `wuzapi-ca`). Roda na hel1, como root.
#
# Nunca imprime token, chave nem HMAC: as respostas da WuzAPI passam por um filtro que só deixa
# sair status, nomes e o código de pareamento (efêmero, é para digitar no celular do dono).
#
#   wuzapi-ca.sh env                 cria /root/.wuzapi-ca.env e /root/.wuzapi-ca-session.env (600)
#                                    com o que faltar; nunca sobrescreve um valor que já existe
#   wuzapi-ca.sh create-session      cria a sessão (usuário da WuzAPI) com o token do arquivo
#   wuzapi-ca.sh pair <telefone>     conecta e pede o código de pareamento por número
#   wuzapi-ca.sh status              conexão, login e um resumo da sessão (sem token)
#   wuzapi-ca.sh webhook <url>       grava o HMAC da sessão e liga o webhook (só evento Message)
#   wuzapi-ca.sh webhook-off         desliga o webhook: para de mandar mensagens para a POC
#   wuzapi-ca.sh logout              desfaz o pareamento (o aparelho some do celular)
#
# O que a POC põe no .env dela (WUZAPI_TOKEN, WUZAPI_HMAC_KEY) está em
# /root/.wuzapi-ca-session.env, com esses mesmos nomes: o dono copia de lá para o servidor da POC.
set -euo pipefail

STACK_ENV=${STACK_ENV:-/root/.wuzapi-ca.env}
SESSION_ENV=${SESSION_ENV:-/root/.wuzapi-ca-session.env}
SERVICE=${SERVICE:-wuzapi-ca_wuzapi-ca}
SESSION_NAME=${SESSION_NAME:-poc-nf}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

die() {
  echo "ERRO: $*" >&2
  exit 1
}

usage() {
  sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
  exit 2
}

# Acrescenta KEY=<valor gerado> ao arquivo se a chave não existir. O valor não sai daqui.
ensure_key() {
  local file=$1 key=$2 bytes=$3
  if ! grep -q "^${key}=." "$file" 2>/dev/null; then
    printf '%s=%s\n' "$key" "$(openssl rand -hex "$bytes")" >>"$file"
    echo "  + $key ($file)"
  fi
}

cmd_env() {
  umask 077
  touch "$STACK_ENV" "$SESSION_ENV"
  chmod 600 "$STACK_ENV" "$SESSION_ENV"
  ensure_key "$STACK_ENV" WUZAPI_ADMIN_TOKEN 32
  # A WuzAPI exige exatamente 32 caracteres: 16 bytes em hex.
  ensure_key "$STACK_ENV" WUZAPI_GLOBAL_ENCRYPTION_KEY 16
  ensure_key "$STACK_ENV" WUZAPI_GLOBAL_HMAC_KEY 32
  ensure_key "$SESSION_ENV" WUZAPI_TOKEN 32
  ensure_key "$SESSION_ENV" WUZAPI_HMAC_KEY 32
  echo "chaves em $STACK_ENV: $(cut -d= -f1 "$STACK_ENV" | paste -sd' ')"
  echo "chaves em $SESSION_ENV: $(cut -d= -f1 "$SESSION_ENV" | paste -sd' ')"
}

container_id() {
  docker ps -q --filter "name=${SERVICE}." --filter status=running | head -n1
}

# Troca os marcadores __WUZAPI_TOKEN__ / __WUZAPI_HMAC_KEY__ do corpo pelos valores do arquivo.
# Os valores são hex (sem caractere especial de sed) e só existem no pipe.
render() {
  (
    set -a
    # shellcheck source=/dev/null
    . "$SESSION_ENV"
    set +a
    sed -e "s|__WUZAPI_TOKEN__|${WUZAPI_TOKEN:?}|g" -e "s|__WUZAPI_HMAC_KEY__|${WUZAPI_HMAC_KEY:?}|g"
  )
}

# api <método> <caminho> <admin|session> [corpo JSON]
# Chama a WuzAPI de dentro do próprio container (sem porta publicada). Token e chaves entram
# por --env-file e pelo stdin, nunca pela linha de comando (que o `ps` do host mostra).
api() {
  local method=$1 path=$2 auth=$3 body=${4:-} cid
  cid=$(container_id)
  [ -n "$cid" ] || die "container de $SERVICE não está rodando"
  printf '%s' "$body" | render | docker exec -i \
    --env-file "$STACK_ENV" --env-file "$SESSION_ENV" \
    -e "M=$method" -e "P=$path" -e "A=$auth" -e "HAS_BODY=${body:+1}" "$cid" sh -c '
      if [ "$A" = admin ]; then H="Authorization: $WUZAPI_ADMIN_TOKEN"; else H="Token: $WUZAPI_TOKEN"; fi
      if [ -n "$HAS_BODY" ]; then
        curl -sS --max-time 25 -X "$M" -H "$H" -H "Content-Type: application/json" \
          --data-binary @- "http://127.0.0.1:8080$P"
      else
        curl -sS --max-time 25 -X "$M" -H "$H" "http://127.0.0.1:8080$P"
      fi'
}

# safe <modo>: só status, nomes e o código de pareamento saem (ver wuzapi_safe.py).
safe() {
  python3 "$HERE/wuzapi_safe.py" "$1"
}

require_files() {
  [ -s "$STACK_ENV" ] && [ -s "$SESSION_ENV" ] || die "rode '$0 env' antes"
}

cmd_create_session() {
  require_files
  local users
  # Em variável antes do grep: com pipefail, o `grep -q` saindo cedo derrubaria o pipe e a
  # sessão seria criada de novo.
  users=$(api GET /admin/users admin | safe users)
  if grep -q "^sessao=${SESSION_NAME} " <<<"$users"; then
    echo "sessão ${SESSION_NAME} já existe"
    return 0
  fi
  api POST /admin/users admin \
    "{\"name\":\"${SESSION_NAME}\",\"token\":\"__WUZAPI_TOKEN__\",\"events\":\"Message\"}" | safe create
}

cmd_pair() {
  local phone=${1:-}
  [[ "$phone" =~ ^55[0-9]{10,11}$ ]] || die "telefone com DDI e DDD, só dígitos (ex.: 5584999998888)"
  require_files
  api POST /session/connect session '{"Subscribe":["Message"],"Immediate":true}' | safe connect
  sleep 3
  api POST /session/pairphone session "{\"Phone\":\"${phone}\"}" | safe pair
  echo "No celular: WhatsApp > Aparelhos conectados > Conectar aparelho > Conectar com número de telefone."
}

cmd_status() {
  require_files
  api GET /session/status session | safe status
  api GET /admin/users admin | safe users
}

cmd_webhook() {
  local target=${1:-}
  [[ "$target" =~ ^https?://[^[:space:]\"]+$ ]] || die "URL inválida"
  require_files
  # HMAC antes do webhook: a primeira entrega já sai assinada.
  api POST /session/hmac/config session '{"hmac_key":"__WUZAPI_HMAC_KEY__"}' | safe hmac
  api POST /webhook session "{\"webhook\":\"${target}\",\"events\":[\"Message\"]}" | safe webhook
}

cmd_webhook_off() {
  require_files
  api DELETE /webhook session | safe webhook
}

cmd_logout() {
  require_files
  api POST /session/logout session | safe logout
}

case "${1:-}" in
  env) cmd_env ;;
  create-session) cmd_create_session ;;
  pair) cmd_pair "${2:-}" ;;
  status) cmd_status ;;
  webhook) cmd_webhook "${2:-}" ;;
  webhook-off) cmd_webhook_off ;;
  logout) cmd_logout ;;
  *) usage ;;
esac
