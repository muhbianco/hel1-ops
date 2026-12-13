#!/usr/bin/env bash
# Build + push do relay na hel1 (sem pipeline, como o sesi-vagas). Uso: wuzapi-ca/relay/build.sh <sha12>
# A tag é o sha12 do commit que está no checkout: imagem imutável, a stack aponta para ela.
set -euo pipefail
cd "$(dirname "$0")"
TAG=${1:?uso: build.sh <sha12 do commit>}
[[ "$TAG" =~ ^[0-9a-f]{12}$ ]] || {
  echo "ABORT: tag precisa ser sha12, veio $TAG"
  exit 1
}
HEAD12=$(git rev-parse --short=12 HEAD)
[ "$TAG" = "$HEAD12" ] || {
  echo "ABORT: checkout está em $HEAD12, não em $TAG"
  exit 1
}
[ -z "$(git status --porcelain -- .)" ] || {
  echo "ABORT: relay/ com mudança fora do commit"
  exit 1
}
docker build --pull -t "muhrilobianco/wuzapi-ca-relay:$TAG" .
docker push "muhrilobianco/wuzapi-ca-relay:$TAG"
echo "imagem muhrilobianco/wuzapi-ca-relay:$TAG"
