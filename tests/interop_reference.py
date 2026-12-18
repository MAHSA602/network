"""Interoperability smoke test against the reference server (c.test).

Run after `docker compose up -d`:
  python -m tests.interop_reference --a-port 2525 --ref-port 2527
Reference accounts (docker-compose.yml): carol:carol-pass, dave:dave-pass
"""
import argparse
import os
import tempfile

from client.client import MiniMailClient


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--a-host", default="localhost"); ap.add_argument("--a-port", type=int, default=2525)
    ap.add_argument("--ref-host", default="localhost"); ap.add_argument("--ref-port", type=int, default=2527)
    args = ap.parse_args()
    work = tempfile.mkdtemp()
    payload = os.path.join(work, "interop.bin")
    with open(payload, "wb") as fh:
        fh.write(os.urandom(200_000))

    alice = MiniMailClient(args.a_host, args.a_port, work); alice.register("alice", "alice-pass")
    assert alice.login("alice", "alice-pass")["code"] == 200
    carol = MiniMailClient(args.ref_host, args.ref_port, work)
    assert carol.login("carol", "carol-pass")["code"] == 200, "carol login on reference failed"

    print("a -> reference text      :", alice.send("carol@c.test", "hi ref", "text only")["code"])
    print("a -> reference attachment:", alice.send("carol@c.test", "file", "att", [payload])["code"])
    for m in carol.list()["messages"]:
        _, saved, errs = carol.fetch(m["msg_id"])
        print("  carol got %-8s attachments=%d errors=%s" % (m["subject"], len(saved), errs))

    print("reference -> a text      :", carol.send("alice@a.test", "hi from ref", "text")["code"])
    print("reference -> a attachment:", carol.send("alice@a.test", "file from ref", "att", [payload])["code"])
    for m in alice.list()["messages"]:
        _, saved, errs = alice.fetch(m["msg_id"])
        print("  alice got %-14s attachments=%d errors=%s" % (m["subject"], len(saved), errs))


if __name__ == "__main__":
    main()
