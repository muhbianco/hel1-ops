# MinIO mantido pela Chainguard (só correções de segurança), compilado do código: o projeto original foi
# arquivado e o fork não publica imagem aberta. Mesmo formato em disco da RELEASE.2025-09-07 que rodava antes.
# Versão nova: trocar MINIO_TAG e MINIO_COMMIT juntos (git ls-remote --tags do fork).
FROM golang:1.26.12-alpine3.25@sha256:4d2cf55d41880773be5cf6ad35fbdd53d3555d44e476a7892594482eac973bbe AS build
ARG MINIO_TAG=RELEASE.2026-12-21T00-09-29Z
ARG MINIO_COMMIT=5202b624ab7ae8aea72f1eb8ec60040f5a176ab4
# Revisão do nosso remendo (minio/patches): aparece no fim da versão. Mudou o remendo, aumente.
ARG MB_REV=mb1
# O go.mod só exige 1.26.0, e parte das correções vem da biblioteca padrão: vale o Go desta imagem.
ENV GOTOOLCHAIN=local GOFLAGS=-mod=readonly
RUN apk add --no-cache git
WORKDIR /src
# A tag pode ser movida; o commit, não.
RUN git clone -q --depth 1 --branch "$MINIO_TAG" https://github.com/chainguard-forks/minio.git . \
 && test "$(git rev-parse HEAD)" = "$MINIO_COMMIT"
COPY patches/ /patches/
RUN git apply --whitespace=nowarn /patches/*.patch
RUN go mod download && go mod verify
RUN set -e; v=$(echo "${MINIO_TAG#RELEASE.}" | sed -E 's/T([0-9]{2})-([0-9]{2})-/T\1:\2:/'); \
    flags=$(MINIO_RELEASE=RELEASE MINIO_HOTFIX="$MB_REV" go run buildscripts/gen-ldflags.go "$v"); \
    CGO_ENABLED=0 go build -tags kqueue -trimpath -ldflags "$flags" -o /out/minio . ; \
    /out/minio --version | tee /dev/stderr | grep -q "$MINIO_TAG.$MB_REV"

FROM alpine:3.25.1@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
RUN apk add --no-cache ca-certificates
COPY --from=build /out/minio /usr/bin/minio
COPY --from=build /src/LICENSE /src/CREDITS /licenses/
# AGPL: quem recebe a imagem recebe também o que mudamos no código.
COPY patches/ /licenses/patches/
# Segue como root, igual à imagem antiga: os dados das duas instâncias são do root. Trocar de usuário pede
# chown no volume, e a volta para a imagem antiga deixaria de ser só trocar a imagem.
# dl.min.io saiu do ar; versão nova do fork a gente acompanha por fora.
ENV MINIO_UPDATE=off
EXPOSE 9000
VOLUME ["/data"]
# As stacks passam só os argumentos ("server /data ..."), como na imagem antiga.
ENTRYPOINT ["/usr/bin/minio"]
