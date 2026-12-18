#!/usr/bin/env bash
# Part 4 experiment: 1 MiB transfer a.test -> b.test, normal vs 10 ms delay + 1 % loss.
# tc is applied on the egress of the mail-a / mail-b containers (never on the reference).
# Usage: ./scripts/experiment.sh [runs]       (needs `docker compose up -d --build` first)
set -euo pipefail
RUNS=${1:-5}
if [[ ! "$RUNS" =~ ^[1-9][0-9]*$ ]]; then
  echo "runs must be a positive integer" >&2
  exit 2
fi
mkdir -p results
# This script produces one comparable pair of scenarios per invocation.
: > results/results.csv
run_bench() {  # $1 = label
  docker compose run --rm -T client python -m tests.benchmark \
      --a-host mail-a --a-port 2525 --b-host mail-b --b-port 2525 \
      --label "$1" --runs "$RUNS" --out /app/results/results.csv
}
capture_start() {  # $1 = file name
  docker compose exec -d mail-a sh -c \
    'tcpdump -i eth0 -U -w "$1" "tcp port 2525 or udp port 53" & echo $! > /tmp/tcpdump.pid' sh "/tmp/$1"
  sleep 1
}
capture_stop() {  # $1 = file name
  docker compose exec mail-a sh -c 'kill -INT "$(cat /tmp/tcpdump.pid)"; rm -f /tmp/tcpdump.pid'
  sleep 1
  docker compose cp "mail-a:/tmp/$1" "results/$1"
}

echo "== normal network =="
capture_start normal.pcap;   run_bench normal;   capture_stop normal.pcap

echo "== 10 ms delay + 1% loss on mail-a and mail-b egress =="
cleanup_netem() {
  for s in mail-a mail-b; do
    docker compose exec "$s" tc qdisc del dev eth0 root 2>/dev/null || true
  done
}
trap cleanup_netem EXIT INT TERM
for s in mail-a mail-b; do
  docker compose exec "$s" tc qdisc add dev eth0 root netem delay 10ms loss 1%
done
capture_start loss1pct.pcap; run_bench loss1pct; capture_stop loss1pct.pcap
cleanup_netem
trap - EXIT INT TERM
echo "done: results/results.csv results/normal.pcap results/loss1pct.pcap"
