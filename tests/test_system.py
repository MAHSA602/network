"""End-to-end tests, no Docker needed:  python -m unittest tests.test_system -v

Starts a name server (127.0.0.1:5353/udp) and two mail servers (127.0.0.2 / 127.0.0.3,
port 2525) inside the test process.
"""
import hashlib
import json
import os
import shutil
import socket
import struct
import tempfile
import threading
import time
import unittest
import uuid

from client.client import ClientError, MiniMailClient
from common.protocol import encode_message, recv_message, send_message, split_address
from mailserver.dns_client import Resolver, DnsError, _encode_name
from mailserver.server import MailServer
from nameserver.server import NameServer, load_zone

A_IP, B_IP, NS_IP, NS_PORT = "127.0.0.2", "127.0.0.3", "127.0.0.1", 5353


class AddressValidation(unittest.TestCase):
    def test_address_requires_valid_dns_labels(self):
        self.assertEqual(split_address("alice@Example.TEST."), ("alice", "example.test"))
        for address in ("alice@bad..test", "alice@-bad.test", "alice@bad-.test",
                        "alice@bad_label.test", "alice@é.test", "alice@" + "a" * 64 + ".test"):
            with self.subTest(address=address):
                self.assertIsNone(split_address(address))


class DnsNameEncoding(unittest.TestCase):
    def test_dns_query_names_obey_wire_limits(self):
        self.assertTrue(_encode_name("mail.example.test.").endswith(b"\0"))
        for name in ("bad..test", "-bad.test", "bad-.test", "a" * 64 + ".test",
                     ".".join(["a" * 63] * 4)):
            with self.subTest(name=name), self.assertRaises(ValueError):
                _encode_name(name)


class ZoneValidation(unittest.TestCase):
    def test_zone_loader_ignores_invalid_owner_and_mx_names(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "zones.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("good.test A 30 192.0.2.1\n")
                fh.write("bad..test A 30 192.0.2.2\n")
                fh.write("mail.test MX 30 10 bad_host.test\n")
            zone = load_zone(path)
        self.assertIn(("good.test", "A"), zone)
        self.assertNotIn(("bad..test", "A"), zone)
        self.assertNotIn(("mail.test", "MX"), zone)


def raw_conn(ip):
    s = socket.create_connection((ip, 2525), timeout=5)
    return s


def rpc(sock, msg):
    send_message(sock, msg)
    return recv_message(sock)


def mk(to, subject="s", body="b", atts=None, msg_id=None):
    return {"type": "SEND", "msg_id": msg_id or str(uuid.uuid4()), "to": to,
            "subject": subject, "body": body, "attachments": atts or []}


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        zone = os.path.join(cls.tmp, "zones.txt")
        with open(zone, "w") as fh:
            fh.write("a.test MX 2 10 mail.a.test\nmail.a.test A 2 %s\n"
                     "b.test MX 2 10 mail.b.test\nmail.b.test A 2 %s\n"
                     "nomx.test A 2 1.2.3.4\nghost.test MX 2 10 mail.ghost.test\n" % (A_IP, B_IP))
        cls.ns = NameServer(zone, NS_IP, NS_PORT).start_in_thread()
        cls.adir, cls.bdir = os.path.join(cls.tmp, "a"), os.path.join(cls.tmp, "b")
        cls.a = cls.start("a.test", cls.adir, A_IP)
        cls.b = cls.start("b.test", cls.bdir, B_IP)

    @staticmethod
    def start(domain, d, ip):
        return MailServer(domain, d, ip, 2525, NS_IP, NS_PORT).start_in_thread()

    @classmethod
    def tearDownClass(cls):
        for s in (cls.a, cls.b):
            s.stop()
        cls.ns.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def client(self, ip, user=None, pw="pw"):
        c = MiniMailClient(ip, 2525, os.path.join(self.tmp, "dl"))
        self.addCleanup(c.close)
        if user:
            c.register(user, pw)
            self.assertEqual(c.login(user, pw)["code"], 200)
        return c

    def tmpfile(self, data, name="f.bin"):
        d = tempfile.mkdtemp(dir=self.tmp)
        p = os.path.join(d, name)
        with open(p, "wb") as fh:
            fh.write(data)
        return p


class Part1(Base):
    def test_framing_split_and_pipelined(self):
        s = raw_conn(A_IP)
        frame = encode_message({"type": "REGISTER", "user": "frag", "password": "x"})
        for i in range(0, len(frame), 3):                # 3-byte pieces
            s.sendall(frame[i:i + 3]); time.sleep(0.005)
        self.assertEqual(recv_message(s)["code"], 200)
        two = encode_message({"type": "LOGIN", "user": "frag", "password": "x"}) + encode_message({"type": "LIST"})
        s.sendall(two)
        self.assertEqual(recv_message(s)["code"], 200)
        self.assertEqual(recv_message(s)["messages"], [])
        s.close()

    def test_errors_and_states(self):
        s = raw_conn(A_IP)
        self.assertEqual(rpc(s, {"type": "LIST"})["code"], 403)
        self.assertEqual(rpc(s, mk("x@a.test"))["code"], 403)
        r = rpc(s, {"type": "NOPE"}); self.assertEqual((r["type"], r["code"]), ("ERROR", 400))
        s.sendall(struct.pack("!I", 5) + b"{bad}")
        self.assertEqual(recv_message(s)["code"], 400)
        s.sendall(encode_message({"type": "REGISTER", "user": "u@x", "password": "p"}))
        self.assertEqual(recv_message(s)["code"], 400)
        self.assertEqual(rpc(s, {"type": "REGISTER", "user": "e1", "password": ""})["code"], 400)
        self.assertEqual(rpc(s, {"type": "REGISTER", "user": "e1", "password": "p"})["code"], 200)
        self.assertEqual(rpc(s, {"type": "REGISTER", "user": "e1", "password": "p"})["code"], 409)
        self.assertEqual(rpc(s, {"type": "LOGIN", "user": "e1", "password": "bad"})["code"], 401)
        self.assertEqual(rpc(s, {"type": "LOGIN", "user": "ghost", "password": "p"})["code"], 401)
        self.assertEqual(rpc(s, {"type": "LOGIN", "user": "e1", "password": "p"})["code"], 200)
        self.assertEqual(rpc(s, {"type": "LOGIN", "user": "e1", "password": "p"})["code"], 403)
        self.assertEqual(rpc(s, {"type": "REGISTER", "user": "e2", "password": "p"})["code"], 403)
        self.assertEqual(rpc(s, {"type": "FETCH", "msg_id": "nope"})["code"], 400)
        self.assertEqual(rpc(s, {"type": "FETCH", "msg_id": str(uuid.uuid4())})["code"], 404)
        bad = mk("e1@a.test"); bad["to"] = 5
        self.assertEqual(rpc(s, bad)["code"], 400)
        self.assertEqual(rpc(s, mk("nobody@a.test"))["code"], 550)
        self.assertEqual(rpc(s, {"type": "QUIT"})["code"], 200)
        self.assertEqual(s.recv(10), b"")                 # server closed
        # oversized frame -> 400 + close ; server survives
        s = raw_conn(A_IP)
        s.sendall(struct.pack("!I", 2_000_000))
        self.assertEqual(recv_message(s)["code"], 400)
        s.close()
        self.assertEqual(self.client(A_IP).register("still", "alive")["code"], 200)

    def test_mailbox_flow_and_isolation(self):
        al, bo = self.client(A_IP, "alice1"), self.client(A_IP, "bob1")
        mid = str(uuid.uuid4())
        self.assertEqual(al.send("bob1@a.test", "Hi", "سلام", msg_id=mid)["code"], 200)
        lst = bo.list()["messages"]
        self.assertEqual(len(lst), 1)
        self.assertEqual((lst[0]["from"], lst[0]["read"], lst[0]["msg_id"]), ("alice1@a.test", False, mid))
        self.assertIs(bo.list()["messages"][0]["read"], False)      # LIST does not mark read
        resp, _, _ = bo.fetch(mid)
        self.assertEqual(resp["mail"]["body"], "سلام")
        self.assertIs(bo.list()["messages"][0]["read"], True)
        self.assertEqual(al.fetch(mid)[0]["code"], 404)            # other user's id is no key
        self.assertEqual(al.delete(mid)["code"], 404)
        self.assertEqual(bo.delete(mid)["code"], 200)
        self.assertEqual(bo.list()["messages"], [])
        self.assertEqual(bo.delete(mid)["code"], 404)
        self.assertEqual(bo.fetch(mid)[0]["code"], 404)

    def test_persistence(self):
        tmp = tempfile.mkdtemp(dir=self.tmp)
        srv = MailServer("p.test", tmp, "127.0.0.9", 2525).start_in_thread()
        c = MiniMailClient("127.0.0.9", 2525); c.register("pa", "pw"); c.register("pb", "pw")
        c.login("pa", "pw"); mid = str(uuid.uuid4())
        self.assertEqual(c.send("pb@p.test", "persist", "x", msg_id=mid)["code"], 200)
        c.close(); c.login("pb", "pw"); c.fetch(mid); c.close()
        srv.stop()
        srv = MailServer("p.test", tmp, "127.0.0.9", 2525).start_in_thread()
        c = MiniMailClient("127.0.0.9", 2525)
        self.assertEqual(c.login("pb", "pw")["code"], 200)
        m = c.list()["messages"]
        self.assertEqual((len(m), m[0]["read"]), (1, True))
        c.close(); srv.stop()
        with open(os.path.join(tmp, "state.json")) as fh:
            self.assertNotIn('"pw"', fh.read())            # no plaintext passwords

    def test_five_concurrent_clients_and_slow_client(self):
        slow = raw_conn(A_IP)
        slow.sendall(b"\x00\x00")                           # half a header, then stall
        errs = []
        def work(i):
            try:
                c = MiniMailClient(A_IP, 2525)
                c.register("cc%d" % i, "pw"); assert c.login("cc%d" % i, "pw")["code"] == 200
                for _ in range(5):
                    assert c.list()["code"] == 200
                c.close()
            except Exception as e:
                errs.append(e)
        ts = [threading.Thread(target=work, args=(i,)) for i in range(6)]
        [t.start() for t in ts]; [t.join(15) for t in ts]
        slow.close()
        self.assertEqual(errs, [])


class Part2(Base):
    def test_cross_domain_dedup_conflict(self):
        al, bo = self.client(A_IP, "alice2"), self.client(B_IP, "bob2")
        mid = str(uuid.uuid4())
        self.assertEqual(al.send("bob2@b.test", "x", "y", msg_id=mid)["code"], 200)
        self.assertEqual(len(bo.list()["messages"]), 1)
        h = raw_conn(B_IP)
        self.assertEqual(rpc(h, {"type": "RELAY", **{k: v for k, v in mk("bob2@b.test", "x", "y", msg_id=mid).items() if k != "type"}, "from": "alice2@a.test"})["code"], 403)  # before HELLO
        self.assertEqual(rpc(h, {"type": "HELLO", "domain": "a.test"})["code"], 200)
        relay = {"type": "RELAY", "msg_id": mid, "from": "alice2@a.test", "to": "bob2@b.test",
                 "subject": "x", "body": "y", "attachments": []}
        self.assertEqual(rpc(h, relay)["code"], 250)                        # duplicate -> ack
        self.assertEqual(len(bo.list()["messages"]), 1)                     # still one
        self.assertEqual(rpc(h, dict(relay, subject="different"))["code"], 409)
        self.assertEqual(rpc(h, dict(relay, **{"from": "mallory@evil.test", "msg_id": str(uuid.uuid4())}))["code"], 403)
        self.assertEqual(rpc(h, dict(relay, to="nobody@b.test", msg_id=str(uuid.uuid4())))["code"], 550)
        # id survives deletion
        bo.delete(mid)
        self.assertEqual(rpc(h, relay)["code"], 250)
        self.assertEqual(bo.list()["messages"], [])
        h.close()

    def test_failures_550_451(self):
        al = self.client(A_IP, "alice3")
        self.assertEqual(al.send("x@unknown.test")["code"], 550)           # NXDOMAIN
        self.assertEqual(al.send("x@nomx.test")["code"], 550)              # no MX
        self.assertEqual(al.send("x@ghost.test")["code"], 550)             # MX host has no A
        self.assertEqual(al.send("nobody@b.test")["code"], 550)            # recipient unknown
        self.client(B_IP, "bobx")
        self.b.stop()                                                      # destination down
        try:
            r = al.send("bobx@b.test", "down", "x")
            self.assertEqual(r["code"], 451); self.assertIn("msg_id", r)
        finally:
            type(self).b = self.start("b.test", self.bdir, B_IP)
        self.assertEqual(al.send("bobx@b.test", "up", "x")["code"], 200)   # works after restart

    def test_dns_cache_and_nameserver_down(self):
        r = Resolver(NS_IP, NS_PORT)
        base = self.ns.query_count
        self.assertEqual(r.resolve_mail_host("a.test"), A_IP)
        self.assertEqual(self.ns.query_count - base, 2)                    # MX + A
        r.resolve_mail_host("a.test")
        self.assertEqual(self.ns.query_count - base, 2)                    # cached
        time.sleep(2.2)                                                    # TTL = 2 s
        r.resolve_mail_host("a.test")
        self.assertEqual(self.ns.query_count - base, 4)
        dead = Resolver("127.0.0.77", 5999, timeout=0.2)
        with self.assertRaises(DnsError) as cm:
            dead.query("a.test", 15)
        self.assertTrue(cm.exception.temporary)
        self.assertEqual(dead.network_queries, 4)                          # 1 + 3 retries


class Part3(Base):
    def send_file(self, size=1_048_576):
        data = os.urandom(size)
        return data, self.tmpfile(data, "data.bin")

    def test_attachment_roundtrip_cross_domain_1MiB(self):
        al, bo = self.client(A_IP, "alice4"), self.client(B_IP, "bob4")
        data, path = self.send_file()
        r = al.send("bob4@b.test", "file", "see attachment", [path])
        self.assertEqual(r["code"], 200)
        mid = bo.list()["messages"][0]["msg_id"]
        resp, saved, errs = bo.fetch(mid)
        self.assertEqual(errs, [])
        with open(saved[0], "rb") as fh:
            got = fh.read()
        self.assertEqual(hashlib.sha256(got).hexdigest(), hashlib.sha256(data).hexdigest())
        self.assertEqual(len(got), 1_048_576)
        # empty file + two files, same domain
        e = self.tmpfile(b"", "empty.txt")
        self.assertEqual(al.send("alice4@a.test", "two", "", [e, path])["code"], 200)
        mid2 = al.list()["messages"][0]["msg_id"]
        _, saved2, errs2 = al.fetch(mid2)
        self.assertEqual((len(saved2), errs2), (2, []))

    def test_bad_hash_keeps_connection_and_hides_mail(self):
        al = self.client(A_IP, "alice5"); self.client(A_IP, "bob5")
        data, path = self.send_file(5000)
        decl = [{"name": "x.bin", "size": 5000, "sha256": "0" * 64}]
        r = al.send("bob5@a.test", "bad", "", [path], declared=decl)
        self.assertEqual(r["code"], 451)
        self.assertEqual(al.list()["code"], 200)                          # same connection works
        bo = self.client(A_IP); bo.login("bob5", "pw")
        self.assertEqual(bo.list()["messages"], [])
        # same through the relay path (hash checked by origin before relaying)
        self.client(B_IP, "bob5b")
        self.assertEqual(al.send("bob5b@b.test", "bad", "", [path], declared=decl)["code"], 451)

    def test_truncated_upload_times_out_and_closes(self):
        self.client(A_IP, "bob6")
        s = raw_conn(A_IP)
        rpc(s, {"type": "REGISTER", "user": "al6", "password": "pw"}); rpc(s, {"type": "LOGIN", "user": "al6", "password": "pw"})
        att = [{"name": "t.bin", "size": 1000, "sha256": hashlib.sha256(b"x" * 1000).hexdigest()}]
        self.assertEqual(rpc(s, mk("bob6@a.test", atts=att))["code"], 202)
        s.sendall(b"x" * 100)                                             # fewer than size, then silence
        s.settimeout(15)
        t0 = time.time()
        self.assertEqual(s.recv(10), b"")                                 # server closes after ~10 s
        self.assertLess(time.time() - t0, 14)
        bo = self.client(A_IP); bo.login("bob6", "pw")
        self.assertEqual(bo.list()["messages"], [])
        self.assertEqual(os.listdir(os.path.join(self.adir, "tmp")), [])  # temp file removed

    def test_disconnect_mid_upload_cleans_temp(self):
        self.client(A_IP, "bob7")
        s = raw_conn(A_IP)
        rpc(s, {"type": "REGISTER", "user": "al7", "password": "pw"}); rpc(s, {"type": "LOGIN", "user": "al7", "password": "pw"})
        att = [{"name": "t.bin", "size": 1000, "sha256": "a" * 64}]
        self.assertEqual(rpc(s, mk("bob7@a.test", atts=att))["code"], 202)
        s.sendall(b"y" * 10); s.close()
        time.sleep(0.5)
        self.assertEqual(os.listdir(os.path.join(self.adir, "tmp")), [])
        bo = self.client(A_IP); bo.login("bob7", "pw")
        self.assertEqual(bo.list()["messages"], [])

    def test_destination_cut_during_relay_gives_451(self):
        al = self.client(A_IP, "alice8"); self.client(B_IP, "bob8")
        fake = socket.socket(); fake.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.b.stop()
        fake.bind((B_IP, 2525)); fake.listen(1)
        def cut():                                    # accept, answer HELLO, 202, then drop
            c, _ = fake.accept()
            recv_message(c); send_message(c, {"type": "HELLO", "code": 200})
            recv_message(c); send_message(c, {"type": "RELAY", "code": 202})
            c.recv(1000); c.close()
        threading.Thread(target=cut, daemon=True).start()
        try:
            _, path = self.send_file(200_000)
            r = al.send("bob8@b.test", "cut", "", [path])
            self.assertEqual(r["code"], 451)
        finally:
            fake.close()
            type(self).b = self.start("b.test", self.bdir, B_IP)


if __name__ == "__main__":
    unittest.main()
