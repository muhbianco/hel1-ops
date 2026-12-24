#!/usr/bin/env bash
# Instala (ou atualiza) o alerta de queda das sessões do WuzAPI na hel1. Roda como root:
#
#   bash wuzapi/install-watch.sh
#
# Idempotente. O timer executa o `watch.py` deste checkout: `git pull --ff-only` já o atualiza;
# rodar isto de novo só é preciso quando os units mudam. Termina mandando um e-mail de teste: alerta que
# nunca foi visto chegar é esperança (SEM_TESTE=1 pula).
set -euo pipefail

REPO="${REPO:-/usr/src/hel1-ops}"

python3 -I "$REPO/wuzapi/watch.py" --dry-run

install -m 644 "$REPO/systemd/wuzapi-watch.service" /etc/systemd/system/
install -m 644 "$REPO/systemd/wuzapi-watch.timer"   /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now wuzapi-watch.timer
# Pelo unit, e não direto: prova que o Docker e a rede funcionam com as restrições dele.
systemctl start wuzapi-watch.service
[ "${SEM_TESTE:-0}" = "1" ] || python3 -I "$REPO/wuzapi/watch.py" --test-mail

echo
systemctl list-timers wuzapi-watch.timer --no-pager
echo
echo "verificar agora:        systemctl start wuzapi-watch.service"
echo "acompanhar:             journalctl -u wuzapi-watch.service -n 20"
echo "ver sem enviar nada:    python3 -I $REPO/wuzapi/watch.py --dry-run"
