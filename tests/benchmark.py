"""Part 4: time a 1 MiB attachment transfer a.test -> b.test (and the download) and
append rows to results/results.csv.

  python -m tests.benchmark --a-host mail-a --b-host mail-b --label normal --runs 5
  python -m tests.benchmark --a-host mail-a --b-host mail-b --label loss1pct --runs 5
"""
import argparse
import csv
import hashlib
import os
import random
import tempfile
import time

from client.client import ClientError, MiniMailClient
from common.protocol import sha256_of_file

MIB = 1_048_576


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--a-host", default="localhost"); ap.add_argument("--a-port", type=int, default=2525)
    ap.add_argument("--b-host", default="localhost"); ap.add_argument("--b-port", type=int, default=2526)
    ap.add_argument("--to-domain", default="b.test")
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--label", default="normal", help="scenario name written to the CSV")
    ap.add_argument("--out", default="results/results.csv")
    args = ap.parse_args()

    work = tempfile.mkdtemp()
    path = os.path.join(work, "payload_1MiB.bin")
    with open(path, "wb") as fh:
        fh.write(random.Random(1234).randbytes(MIB))          # same bytes in every run
    expect = sha256_of_file(path)

    new = not os.path.exists(args.out)
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    out = open(args.out, "a", newline="")
    w = csv.writer(out)
    if new:
        w.writerow(["file_bytes", "duration_seconds", "result", "scenario", "step"])

    def row(dur, result, step):
        w.writerow([MIB, "%.3f" % dur, result, args.label, step]); out.flush()
        print("%-9s %-9s %-14s %.3f s" % (args.label, step, result, dur))

    sender = MiniMailClient(args.a_host, args.a_port, os.path.join(work, "dl"))
    recv = MiniMailClient(args.b_host, args.b_port, os.path.join(work, "dl"))
    for c, user in ((sender, "bench_alice"), (recv, "bench_bob")):
        c.register(user, "pw")
        assert c.login(user, "pw")["code"] == 200, "login failed"
    for _ in range(args.runs):
        t0 = time.perf_counter()
        try:
            r = sender.send("bench_bob@%s" % args.to_domain, "benchmark", "1 MiB file", [path])
            ok, result = r["code"] == 200, ("success" if r["code"] == 200 else "failed:%s" % r["code"])
        except ClientError as exc:
            ok, result = False, "failed:%s" % exc
            sender.login("bench_alice", "pw")
        row(time.perf_counter() - t0, result, "send")
        if not ok:
            continue
        mid = [m for m in recv.list()["messages"] if m["subject"] == "benchmark"][-1]["msg_id"]
        t0 = time.perf_counter()
        resp, saved, errs = recv.fetch(mid)
        good = not errs and saved and sha256_of_file(saved[0]) == expect \
            and os.path.getsize(saved[0]) == MIB
        row(time.perf_counter() - t0, "success" if good else "failed:hash", "download")
        recv.delete(mid)
    out.close()


if __name__ == "__main__":
    main()
