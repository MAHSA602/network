"""Interoperability smoke test against the reference server (c.test).

Run after `docker compose up -d`:
  python -m tests.interop_reference --a-port 2525 --ref-port 2527
Reference accounts (docker-compose.yml): carol:carol-pass, dave:dave-pass
"""
import argparse
import hashlib
import os
import tempfile

from client.client import MiniMailClient


def verify_delivery(client, msg_id, subject, body, sender, recipient,
                    expected_digest=None, expected_size=0):
    response, saved, errors = client.fetch(msg_id)
    assert response["code"] == 200, "FETCH failed for %s: %r" % (subject, response)
    mail = response["mail"]
    assert mail["subject"] == subject, "wrong message fetched: %r" % mail["subject"]
    assert mail["body"] == body, "wrong message body on %s" % subject
    assert mail["from"] == sender and mail["to"] == recipient, "wrong sender or recipient on %s" % subject
    assert not errors, "attachment verification failed: %r" % errors
    if expected_digest is None:
        assert not saved and not mail["attachments"], "unexpected attachment on %s" % subject
    else:
        assert len(saved) == 1 and len(mail["attachments"]) == 1, "attachment missing on %s" % subject
        path = saved[0]
        with open(path, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        assert os.path.getsize(path) == expected_size, "wrong attachment size on %s" % subject
        assert digest == expected_digest, "wrong attachment hash on %s" % subject
    print("  verified %-14s attachments=%d errors=%s" % (subject, len(saved), errors))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--a-host", default="localhost"); ap.add_argument("--a-port", type=int, default=2525)
    ap.add_argument("--ref-host", default="localhost"); ap.add_argument("--ref-port", type=int, default=2527)
    args = ap.parse_args()
    work = tempfile.mkdtemp()
    payload = os.path.join(work, "interop.bin")
    with open(payload, "wb") as fh:
        fh.write(os.urandom(200_000))
    with open(payload, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()

    alice = MiniMailClient(args.a_host, args.a_port, work); alice.register("alice", "alice-pass")
    assert alice.login("alice", "alice-pass")["code"] == 200
    carol = MiniMailClient(args.ref_host, args.ref_port, work)
    assert carol.login("carol", "carol-pass")["code"] == 200, "carol login on reference failed"

    sent = alice.send("carol@c.test", "hi ref", "text only")
    assert sent["code"] == 200, "text delivery to reference failed: %r" % sent
    sent_file = alice.send("carol@c.test", "file", "att", [payload])
    assert sent_file["code"] == 200, "attachment delivery to reference failed: %r" % sent_file
    verify_delivery(carol, sent["msg_id"], "hi ref", "text only", "alice@a.test", "carol@c.test")
    verify_delivery(carol, sent_file["msg_id"], "file", "att", "alice@a.test", "carol@c.test",
                    digest, 200_000)

    sent_back = carol.send("alice@a.test", "hi from ref", "text")
    assert sent_back["code"] == 200, "text delivery from reference failed: %r" % sent_back
    sent_file_back = carol.send("alice@a.test", "file from ref", "att", [payload])
    assert sent_file_back["code"] == 200, "attachment delivery from reference failed: %r" % sent_file_back
    verify_delivery(alice, sent_back["msg_id"], "hi from ref", "text", "carol@c.test", "alice@a.test")
    verify_delivery(alice, sent_file_back["msg_id"], "file from ref", "att", "carol@c.test", "alice@a.test",
                    digest, 200_000)
    alice.close()
    carol.close()


if __name__ == "__main__":
    main()
