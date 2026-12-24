#!/usr/bin/env bash
# Instala (ou atualiza) o aviso de falha dos backups na hel1. Roda como root:
#
#   bash alerts/install-backup-watch.sh
#
# Idempotente. O timer executa o script deste checkout: `git pull --ff-only` já o atualiza; rodar isto de
# novo só é preciso quando os units mudam. Termina com uma verificação de verdade.
set -euo pipefail

REPO="${REPO:-/usr/src/hel1-ops}"

python3 -I "$REPO/alerts/backup_watch.py" --dry-run

install -m 644 "$REPO/systemd/backup-watch.service" /etc/systemd/system/
install -m 644 "$REPO/systemd/backup-watch.timer"   /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now backup-watch.timer
# Uma tentativa anterior esperando a vez seguraria o `start` por até 15 minutos.
systemctl stop backup-watch.service
systemctl reset-failed backup-watch.service 2>/dev/null || true
# Pelo unit, e não direto: prova que o Docker e o journal abrem com as restrições dele.
systemctl start backup-watch.service

echo
systemctl list-timers backup-watch.timer --no-pager
echo
echo "acompanhar:             journalctl -u backup-watch.service -n 20"
echo "ver sem enviar nada:    python3 -I $REPO/alerts/backup_watch.py --dry-run"
