#!/bin/bash
# Instala o helper do teto de clock das GPUs (rodar com sudo):
#   sudo bash ~/strata/orquestrator/bin/install-gpu-clock.sh
# - copia bin/orq-gpu-clock para /usr/local/sbin (root:root 0755: o usuario nao consegue alterar)
# - /etc/sudoers.d/orq-gpu-clock: o usuario roda SO esse helper como root sem senha (validado com visudo)
# Desfazer: sudo rm /usr/local/sbin/orq-gpu-clock /etc/sudoers.d/orq-gpu-clock
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "rode com sudo" >&2; exit 1; }
user="${SUDO_USER:?rode com sudo a partir do seu usuario}"
src="$(dirname "$(readlink -f "$0")")/orq-gpu-clock"
install -o root -g root -m 0755 "$src" /usr/local/sbin/orq-gpu-clock
tmp="$(mktemp)"
echo "$user ALL=(root) NOPASSWD: /usr/local/sbin/orq-gpu-clock" > "$tmp"
visudo -cf "$tmp" >/dev/null
install -o root -g root -m 0440 "$tmp" /etc/sudoers.d/orq-gpu-clock
rm -f "$tmp"
echo "ok: /usr/local/sbin/orq-gpu-clock e /etc/sudoers.d/orq-gpu-clock para $user"
