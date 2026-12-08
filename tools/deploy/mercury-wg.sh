#!/bin/bash
# Standing Mercury worker on pd-gpu's WireGuard address.
# wg0 on pd-gpu is 10.30.0.1/24. 10.30.0.2 is a peer, not this host.
#
#   mercury-wg.sh run      exec the worker (systemd mercury-wg.service)
#   mercury-wg.sh update   pull, build, restart if the binary changed
set -uo pipefail

ROOT=/home/paul/Mercury
ADDR=10.30.0.1
PORT=18080
# CPU 0 is Mercury. 1-13 are the daemon pool from src/test/hosts/pd-gpu.env.
# 14 and 15 stay free for the operator and the sampler.
CPUS=(0 1 2 3 4 5 6 7 8 9 10 11 12 13)
BIN=$ROOT/build/mercury
RINGS=/var/lib/mercury-wg/rings

as_paul() {
  sudo -n -u paul -H "$@"
}

run() {
  mkdir -p "$RINGS"
  cd "$ROOT"
  export MERCURY_NUMA_BALANCING=keep
  export MERCURY_RINGS=$RINGS
  exec "$BIN" --listen="$ADDR" "$PORT" "${CPUS[@]}"
}

update() {
  local before after
  before=
  if [ -x "$BIN" ]; then
    before=$(sha256sum "$BIN" | awk '{print $1}')
  fi
  if ! as_paul git -C "$ROOT" pull --ff-only; then
    echo "mercury-wg: pull failed; leaving the worker in place"
  fi
  if [ ! -d "$ROOT/build" ]; then
    as_paul cmake -S "$ROOT" -B "$ROOT/build"
  fi
  if ! as_paul cmake --build "$ROOT/build" --target mercury -j"$(nproc)"; then
    echo "mercury-wg: build failed; not restarting"
    return 1
  fi
  after=$(sha256sum "$BIN" | awk '{print $1}')
  if [ "$before" != "$after" ]; then
    echo "mercury-wg: binary changed; restarting"
    systemctl restart mercury-wg.service
  elif ! systemctl is-active --quiet mercury-wg.service; then
    echo "mercury-wg: worker is down; starting"
    systemctl start mercury-wg.service
  else
    echo "mercury-wg: worker unchanged"
  fi
}

case "${1:-}" in
  run) run ;;
  update) update ;;
  *)
    echo "usage: mercury-wg.sh run|update" >&2
    exit 1
    ;;
esac
