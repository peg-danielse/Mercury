#!/usr/bin/env bash
# Two workers on this machine, registered with tools/cluster.py as alpha and beta.
# Alpha listens on 127.0.0.1, beta on 127.0.0.2. Submit starts env_probe through the
# controller; killing alpha marks its daemon exited with "worker lost" and does not
# restart it. Needs CPUs 0-3 and root (cgroup writes). Skip exit 77 when those CPUs
# are offline. Env: MERCURY_BIN, PROBE_BIN, KEEP=1 keeps the log.
set -u
ROOT=$(cd "$(dirname "$(readlink -f "$0")")/../.." && pwd)
BIN=${MERCURY_BIN:-$ROOT/build/mercury}
PROBE=${PROBE_BIN:-$ROOT/build/test/env_probe}
if [ "$(id -u)" != 0 ]; then
  exec sudo -n env MERCURY_BIN="$BIN" PROBE_BIN="$PROBE" ${KEEP:+KEEP=$KEEP} "$(readlink -f "$0")" "$@"
fi
online=$(cat /sys/devices/system/cpu/online)
python3 - "$online" <<'PY' || { echo "skip: need cpus 0-3"; exit 77; }
import sys
cpus = set()
for part in sys.argv[1].split(","):
    if "-" in part:
        a, b = part.split("-", 1)
        cpus.update(range(int(a), int(b) + 1))
    elif part.strip():
        cpus.add(int(part))
sys.exit(0 if {0, 1, 2, 3} <= cpus else 1)
PY
next=18220
take() {
  while ss -ltnH | awk '{print $4}' | grep -q ":$next\$"; do next=$((next + 1)); done
  if [ "$next" -gt 18299 ]; then echo "no free port" >&2; exit 1; fi
  eval "$1=$next"
  next=$((next + 1))
}
take CPORT
take APORT
take BPORT
take ALISTEN
take BLISTEN
DIR=$(mktemp -d /tmp/mercury-cluster-XXXXXX)
URL=http://127.0.0.1:$CPORT
PASS=0
FAIL=0
cleanup() {
  for pid in ${BPID:-} ${APID:-} ${CPID:-}; do
    [ -n "$pid" ] && kill -KILL "$pid" 2>/dev/null && wait "$pid" 2>/dev/null
  done
  for id in ${DALPHA:-} ${DBETA:-}; do
    [ -n "$id" ] && [ -d /sys/fs/cgroup/mercury/$id ] && {
      echo 1 > /sys/fs/cgroup/mercury/$id/cgroup.kill
      sleep 0.2
      rmdir /sys/fs/cgroup/mercury/$id
    } 2>/dev/null
  done
  if [ "$FAIL" != 0 ] || [ -n "${KEEP:-}" ]; then echo "kept $DIR"; else rm -rf "$DIR"; fi
}
trap cleanup EXIT
verdict() { if [ $? = 0 ]; then PASS=$((PASS + 1)); echo "  ok   $1"; else FAIL=$((FAIL + 1)); echo "  FAIL $1"; fi; }

python3 "$ROOT/tools/cluster.py" "$CPORT" --listen 127.0.0.1 --ttl 2 >"$DIR/cluster.log" 2>&1 &
CPID=$!
MERCURY_CONTROLLER=$URL MERCURY_HOSTNAME=alpha MERCURY_NUMA_BALANCING=keep MERCURY_RINGS=$DIR/rings-a \
  "$BIN" "$APORT" 0 1 >"$DIR/alpha.log" 2>&1 &
APID=$!
MERCURY_CONTROLLER=$URL MERCURY_HOSTNAME=beta MERCURY_NUMA_BALANCING=keep MERCURY_RINGS=$DIR/rings-b \
  "$BIN" --listen=127.0.0.2 "$BPORT" 2 3 >"$DIR/beta.log" 2>&1 &
BPID=$!

for i in $(seq 50); do
  python3 - "$URL" <<'PY' && break
import json, sys, urllib.request
doc = json.load(urllib.request.urlopen(sys.argv[1] + "/map", timeout=1))
hosts = {row["hostname"]: row for row in doc["hosts"]}
sys.exit(0 if hosts.get("alpha", {}).get("connected") and hosts.get("beta", {}).get("connected") else 1)
PY
  sleep 0.1
done
python3 - "$URL" <<'PY'
import json, sys, urllib.request
doc = json.load(urllib.request.urlopen(sys.argv[1] + "/map", timeout=1))
hosts = {row["hostname"]: row for row in doc["hosts"]}
assert hosts["alpha"]["connected"] and hosts["beta"]["connected"], doc
assert hosts["alpha"]["cpus"] == [0, 1], hosts["alpha"]
assert hosts["beta"]["address"].startswith("http://127.0.0.2:"), hosts["beta"]
PY
verdict "both workers registered"

grep -q "listening on 127.0.0.1:$APORT" "$DIR/alpha.log" && grep -q "listening on 127.0.0.2:$BPORT" "$DIR/beta.log"
verdict "workers log their listen addresses"

code=$(curl -s -m 5 -o "$DIR/bad.json" -w '%{http_code}' -X POST -d "{\"daemons\":[{\"exec_path\":\"/no/such/probe\",\"hostname\":\"alpha\"}]}" "$URL/submit")
[ "$code" = 400 ]
verdict "a missing executable is rejected"
python3 - "$URL" <<'PY'
import json, sys, urllib.request
doc = json.load(urllib.request.urlopen(sys.argv[1] + "/map", timeout=1))
sys.exit(0 if doc["daemons"] == [] else 1)
PY
verdict "a missing executable is not stored"

curl -s -m 5 -X POST -d "{\"daemons\":[{\"exec_path\":\"$PROBE\",\"hostname\":\"alpha\",\"listen_port\":$ALISTEN}]}" "$URL/submit" >"$DIR/submit.json"
python3 - "$DIR/submit.json" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1]))
row = doc["daemons"][0]
assert row["daemon_id"] == "d1" and row["state"] == "pending" and row["cpu"] == 1, doc
PY
verdict "submit places alpha on its daemon cpu"
DALPHA=d1

curl -s -m 10 -X POST -d '{}' "$URL/activate" >"$DIR/activate.json"
python3 - "$DIR/activate.json" <<'PY'
import json, sys
row = json.load(open(sys.argv[1]))["daemons"][0]
assert row["state"] == "running" and row["pid"] > 0, row
open("/tmp/mercury-cluster-pid", "w").write(str(row["pid"])) if False else None
print(row["pid"])
PY
APROC=$(python3 -c 'import json; print(json.load(open("'"$DIR/activate.json"'"))["daemons"][0]["pid"])')
kill -0 "$APROC"
verdict "activate started the probe"

kill -KILL "$APID"
wait "$APID" 2>/dev/null
APID=
sleep 3
python3 - "$URL" <<'PY'
import json, sys, urllib.request
doc = json.load(urllib.request.urlopen(sys.argv[1] + "/map", timeout=1))
hosts = {row["hostname"]: row for row in doc["hosts"]}
row = doc["daemons"][0]
assert hosts["alpha"]["connected"] is False, hosts
assert hosts["beta"]["connected"] is True, hosts
assert row["state"] == "exited" and row["exit_code"] == -1 and row["log"] == "worker lost", row
PY
verdict "a lost worker is exited and not restarted"

curl -s -m 5 -X POST -d '{"daemon_id":"d1"}' "$URL/delete" | grep -q '"ok": true'
python3 - "$URL" <<'PY'
import json, sys, urllib.request
doc = json.load(urllib.request.urlopen(sys.argv[1] + "/map", timeout=1))
sys.exit(0 if doc["daemons"] == [] else 1)
PY
verdict "delete drops the lost daemon"
DALPHA=

curl -s -m 5 -X POST -d "{\"daemons\":[{\"exec_path\":\"$PROBE\",\"hostname\":\"beta\",\"listen_port\":$BLISTEN}]}" "$URL/submit" >/dev/null
curl -s -m 10 -X POST -d '{}' "$URL/activate" >"$DIR/beta.json"
BPROC=$(python3 -c 'import json; print(json.load(open("'"$DIR/beta.json"'"))["daemons"][0]["pid"])')
DBETA=$(python3 -c 'import json; print(json.load(open("'"$DIR/beta.json"'"))["daemons"][0]["daemon_id"])')
kill -0 "$BPROC"
curl -s -m 10 -X POST -d "{\"daemon_id\":\"$DBETA\"}" "$URL/delete" | grep -q '"ok": true'
! kill -0 "$BPROC" 2>/dev/null
verdict "delete kills a running daemon on beta"
DBETA=

echo "cluster_it: $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
