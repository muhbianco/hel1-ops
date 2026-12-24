# MinIO

O projeto original foi arquivado em 2026, e a imagem que rodava (`RELEASE.2025-09-07T16-13-09Z`) não existe mais para baixar.
Aqui se compila o fork da Chainguard, que parte exatamente daquele commit e só recebe correção de segurança.

O formato em disco é o mesmo: a versão antiga lê o que esta grava (testado em 24/12/2026 com cópia dos dados).

## O nosso remendo (`patches/`)

Quatro ajustes para falhas que continuam no fork:

| O quê | Por quê |
|---|---|
| `x-minio-fanout-list` no formulário: recusado | um envio de 8 MB sem senha derrubava o processo por memória, e o campo grava fora da regra assinada |
| `SelectObjectContent`: desligado | não usamos, qualquer um pode chamar em arquivo público, e uma linha JSON não tem limite |
| apagar em lote confere o nome | `a/../../outra-pasta/arquivo` apagava em outra pasta com a conta restrita |
| identificador de envio em partes sem separador | um identificador forjado estragava arquivo de outra pasta |

## Versão nova

1. Ver as tags: `git ls-remote --tags https://github.com/chainguard-forks/minio.git`.
2. Trocar `MINIO_TAG` e `MINIO_COMMIT` no `Dockerfile`; mudou o remendo, aumentar `MB_REV`. Conferir a versão do Go nas notas do fork.
3. Ensaiar com cópia dos dados antes de trocar (roteiros em `docs/minio-lab` do workspace).
