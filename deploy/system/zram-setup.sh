#!/usr/bin/env bash
# ============================================================================
# zram com zstd para o Orange Pi 3 LTS (Debian 12/13)
# ----------------------------------------------------------------------------
# Não desliga o swap existente: adiciona /dev/zram0 com prioridade MAIOR.
# Isso evita a janela de risco em que o kernel precisa trazer todo o swap de
# volta para a RAM (inviável com 753 MB paginados e 677 MB disponíveis).
#
# Uso:  sudo ./zram-setup.sh          (aplica)
#       sudo ./zram-setup.sh --dry-run (só mostra)
#       sudo ./zram-setup.sh --revert  (desativa)
#
# Ver docs/07-p0e-sistema.md
# ============================================================================
set -euo pipefail

DRY_RUN=0
REVERT=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --revert)  REVERT=1 ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "argumento desconhecido: $arg" >&2; exit 2 ;;
  esac
done

run() {
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "  [dry-run] $*"
  else
    "$@"
  fi
}

require_root() {
  # --dry-run não exige root: serve justamente para inspecionar antes.
  if [ "$DRY_RUN" -eq 1 ]; then
    return 0
  fi
  [ "$(id -u)" -eq 0 ] || { echo "execute com sudo (ou use --dry-run)" >&2; exit 1; }
}

show_state() {
  echo "--- estado atual ---"
  echo "swap devices:"
  if command -v swapon >/dev/null 2>&1; then swapon --show || true; else cat /proc/swaps; fi
  echo
  echo "pressão de memória:"; cat /proc/pressure/memory || true
  echo
  free -m
}

revert() {
  require_root
  echo "Revertendo zram..."
  run systemctl stop zramswap || true
  run systemctl disable zramswap || true
  echo "zram desativado. O swap de disco permanece intacto."
  show_state
  exit 0
}

[ "$REVERT" -eq 1 ] && revert

require_root
show_state

echo
echo "=== 1/4 instalando zram-tools ==="
if dpkg -s zram-tools >/dev/null 2>&1; then
  echo "  já instalado"
else
  run apt-get update -qq
  run env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq zram-tools
fi

echo
echo "=== 2/4 configurando (zstd, 50% da RAM, prioridade 100) ==="
# zstd foi escolhido por medição: em conteúdo binário comprime 8,9x contra
# 2,4x do lz4 (docs/07, seção 1). Com 753 MB no swap, isso é a diferença
# entre 85 MB e 313 MB de RAM ocupada.
if [ "$DRY_RUN" -eq 1 ]; then
  echo "  [dry-run] escreveria /etc/default/zramswap"
else
  cp -n /etc/default/zramswap /etc/default/zramswap.bak 2>/dev/null || true
  cat > /etc/default/zramswap <<'EOF'
# MetricsHub — ver docs/07-p0e-sistema.md
ALGO=zstd
PERCENT=50
PRIORITY=100
EOF
fi

echo
echo "=== 3/4 ativando (sem desligar o swap atual) ==="
run systemctl restart zramswap
run systemctl enable zramswap

echo
echo "=== 4/4 ajustes de kernel ==="
if [ "$DRY_RUN" -eq 1 ]; then
  echo "  [dry-run] escreveria /etc/sysctl.d/90-metricshub.conf"
else
  cat > /etc/sysctl.d/90-metricshub.conf <<'EOF'
# com swap comprimido na RAM, trocar páginas é barato
vm.swappiness = 100
# evita writeback agressivo de páginas anônimas
vm.page-cluster = 0
# reduz thrash de dentries num sistema que troca muito
vm.vfs_cache_pressure = 50
EOF
  sysctl --system >/dev/null
fi

echo
echo "=== resultado ==="
if command -v swapon >/dev/null 2>&1; then swapon --show; else cat /proc/swaps; fi
echo
if command -v zramctl >/dev/null 2>&1; then zramctl || true; else echo "zramctl indisponível neste ambiente"; fi
echo
echo "O swap de disco continua listado como reserva (prioridade menor)."
echo "Observe por 10 minutos:  cat /proc/pressure/memory"
echo "Se 'some avg60' passar de ~10%, reverta com --revert."
