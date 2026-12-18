#!/usr/bin/env bash
# Part 4 experiment: 1 MiB transfer a.test -> b.test, normal vs 10 ms delay + 1 % loss.
# tc is applied on the egress of the mail-a / mail-b containers (never on the reference).
# Usage: ./scripts/experiment.sh [runs]       (needs `docker compose up -d --build` first)
set -euo pipefail
# Keep container paths intact when this script runs from Git Bash on Windows.
export MSYS_NO_PATHCONV=1
RUNS=${1:-5}
if [[ ! "$RUNS" =~ ^[1-9][0-9]*$ ]]; then
  echo "runs must be a positive integer" >&2
  exit 2
fi
mkdir -p results
# Keep the last complete report until both scenarios have finished.
RESULTS_TMP=results/.results.csv.tmp
rm -f "$RESULTS_TMP"
cleanup() {
  for s in mail-a mail-b; do
    docker compose exec "$s" tc qdisc del dev eth0 root 2>/dev/null || true
  done
  rm -f "$RESULTS_TMP"
}
trap cleanup EXIT INT TERM
run_bench() {  # $1 = label
  docker compose run --rm -T client python -m tests.benchmark \
      --a-host mail-a --a-port 2525 --b-host mail-b --b-port 2525 \
      --label "$1" --runs "$RUNS" --out /app/results/.results.csv.tmp
}
capture_start() {  # $1 = file name
  docker compose exec mail-a rm -f "/tmp/$1" /tmp/tcpdump.log /tmp/tcpdump.pid
  docker compose exec -d mail-a sh -c \
    'tcpdump -i eth0 -U -w "$1" "tcp port 2525 or udp port 53" > /tmp/tcpdump.log 2>&1 & echo $! > /tmp/tcpdump.pid' sh "/tmp/$1"
  for _ in {1..10}; do
    if docker compose exec mail-a sh -c 'grep -q "listening on" /tmp/tcpdump.log'; then
      return
    fi
    sleep 0.5
  done
  docker compose exec mail-a cat /tmp/tcpdump.log >&2
  return 1
}
capture_stop() {  # $1 = file name
  docker compose exec mail-a sh -c \
    'pid=$(cat /tmp/tcpdump.pid); kill -INT "$pid"; for _ in $(seq 1 20); do [ ! -e "/proc/$pid" ] && break; sleep 0.1; done; rm -f /tmp/tcpdump.pid; test -s "$1"' sh "/tmp/$1"
  docker compose cp "mail-a:/tmp/$1" "results/$1"
}

echo "== normal network =="
capture_start normal.pcap;   run_bench normal;   capture_stop normal.pcap

echo "== 10 ms delay + 1% loss on mail-a and mail-b egress =="
for s in mail-a mail-b; do
  docker compose exec "$s" tc qdisc add dev eth0 root netem delay 10ms loss 1%
done
capture_start loss1pct.pcap; run_bench loss1pct; capture_stop loss1pct.pcap
mv "$RESULTS_TMP" results/results.csv
echo "done: results/results.csv results/normal.pcap results/loss1pct.pcap"
