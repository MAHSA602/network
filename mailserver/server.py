"""MiniMail mail server (one domain per instance).

Environment variables:
    DOMAIN        mail domain served by this instance, e.g. a.test      (required)
    NAME_SERVER   IP of the name server used to find other domains
    DNS_PORT      UDP port of the name server                          (default 53)
    DATA_DIR      where accounts / mails / attachments are stored      (default /data)
    BIND_HOST     listen address                                       (default 0.0.0.0)
    PORT          TCP port                                             (default 2525)
    PEER_PORT     TCP port of the *other* mail servers                 (default 2525)
    ACCOUNTS      optional "user:pass,user2:pass2" created at start-up
    IDLE_TIMEOUT  seconds a connection may stay silent between commands (default 300)
"""
import logging
import os
import signal
import socket
import socketserver
import sys
import threading

from common.protocol import (FrameError, JsonError, IO_TIMEOUT, ProtocolError, is_uuid,
                             parse_attachments, recv_file, recv_message, safe_remove,
                             send_file, send_message, split_address)
from mailserver.dns_client import DnsError, Resolver
from mailserver.store import Store

log = logging.getLogger("mailserver")

INIT, USER, PEER = "init", "user", "peer"
ALLOWED = {
    INIT: {"REGISTER", "LOGIN", "HELLO", "QUIT"},
    USER: {"LIST", "SEND", "FETCH", "DELETE", "QUIT"},
    PEER: {"RELAY", "QUIT"},
}
KNOWN = {"REGISTER", "LOGIN", "HELLO", "QUIT", "LIST", "SEND", "FETCH", "DELETE", "RELAY"}


class Session:
    def __init__(self, conn, addr):
        self.conn, self.addr = conn, addr
        self.state = INIT
        self.user = None
        self.peer_domain = None

    @property
    def who(self):
        return "%s:%d%s" % (self.addr[0], self.addr[1],
                            " user=%s" % self.user if self.user else
                            " peer=%s" % self.peer_domain if self.peer_domain else "")


def reply(rtype, code, message=None, **extra):
    out = {"type": rtype, "code": code}
    out.update(extra)
    if message is not None:
        out["message"] = message
    return out


class Closing(Exception):
    """Raised after the final reply of a connection has been sent."""


class MailServer:
    def __init__(self, domain, data_dir, host="0.0.0.0", port=2525, ns_host=None, ns_port=53,
                 peer_port=2525, idle_timeout=300.0, accounts=""):
        self.domain = domain.lower().rstrip(".")
        self.store = Store(data_dir)
        self.host, self.port, self.peer_port = host, port, peer_port
        self.idle_timeout = idle_timeout
        self.resolver = Resolver(ns_host, ns_port) if ns_host else None
        for pair in filter(None, (p.strip() for p in accounts.split(","))):
            user, _, password = pair.partition(":")
            if user and password and self.store.create_account(user, password):
                log.info("pre-created account %s@%s", user, self.domain)
        self._tcp = None
        self._thread = None

    # ------------------------------------------------------------------ run
    def bind(self):
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                outer.serve_connection(self.request, self.client_address)

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True
            request_queue_size = 128

        self._tcp = Server((self.host, self.port), Handler)
        self.port = self._tcp.server_address[1]
        log.info("mail server for %s listening on %s:%d (data=%s)", self.domain, self.host,
                 self.port, self.store.dir)

    def serve_forever(self):
        if self._tcp is None:
            self.bind()
        self._tcp.serve_forever(poll_interval=0.3)

    def start_in_thread(self):
        self.bind()
        self._thread = threading.Thread(target=self._tcp.serve_forever, kwargs={"poll_interval": 0.1},
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._tcp:
            self._tcp.shutdown()
            self._tcp.server_close()
        if self._thread:
            self._thread.join(timeout=2)

    # ------------------------------------------------------------ connection
    def serve_connection(self, conn, addr):
        sess = Session(conn, addr)
        log.info("connection opened %s", sess.who)
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            while True:
                try:
                    msg = recv_message(conn, first_timeout=self.idle_timeout,
                                       rest_timeout=IO_TIMEOUT)
                except JsonError as exc:
                    send_message(conn, reply("ERROR", 400, str(exc)))
                    continue
                except FrameError as exc:
                    log.warning("%s bad frame: %s", sess.who, exc)
                    send_message(conn, reply("ERROR", 400, str(exc)))
                    break
                response = self.dispatch(sess, msg)
                if response is not None:
                    send_message(conn, response)
                if msg.get("type") == "QUIT" and sess is not None and response and response["code"] == 200:
                    break
        except Closing:
            pass
        except TimeoutError:
            log.warning("%s timed out, closing connection", sess.who)
        except (ConnectionError, ProtocolError) as exc:
            log.warning("%s connection lost: %s", sess.who, exc)
        except OSError as exc:
            log.warning("%s socket error: %s", sess.who, exc)
        except Exception:
            log.exception("%s unexpected error", sess.who)
        finally:
            try:
                conn.close()
            except OSError:
                pass
            log.info("connection closed %s", sess.who)

    def dispatch(self, sess, msg):
        rtype = msg.get("type")
        if not isinstance(rtype, str) or rtype not in KNOWN:
            return reply("ERROR", 400, "Unknown or missing command type")
        if rtype not in ALLOWED[sess.state]:
            log.warning("%s command %s not allowed in state %s", sess.who, rtype, sess.state)
            return reply(rtype, 403, "Command not allowed in the current state")
        handler = getattr(self, "cmd_" + rtype.lower())
        try:
            return handler(sess, msg)
        except (ConnectionError, TimeoutError, ProtocolError, Closing):
            raise
        except OSError as exc:
            log.error("%s %s storage/socket error: %s", sess.who, rtype, exc)
            return reply(rtype, 451, "Temporary server error", **self._id_field(msg))
        except Exception:
            log.exception("%s %s failed", sess.who, rtype)
            return reply(rtype, 451, "Temporary server error", **self._id_field(msg))

    @staticmethod
    def _id_field(msg):
        mid = msg.get("msg_id")
        return {"msg_id": mid} if isinstance(mid, str) else {}

    # -------------------------------------------------------------- account
    def cmd_register(self, sess, msg):
        user, password = msg.get("user"), msg.get("password")
        if (not isinstance(user, str) or not isinstance(password, str)
                or not user or not password or "@" in user or any(c.isspace() for c in user)):
            return reply("REGISTER", 400, "Invalid user or password")
        if not self.store.create_account(user, password):
            log.info("%s register %s: name taken", sess.who, user)
            return reply("REGISTER", 409, "User already exists")
        log.info("%s registered account %s@%s", sess.who, user, self.domain)
        return reply("REGISTER", 200)

    def cmd_login(self, sess, msg):
        user, password = msg.get("user"), msg.get("password")
        if not isinstance(user, str) or not isinstance(password, str):
            return reply("LOGIN", 400, "Invalid user or password field")
        if not self.store.verify_login(user, password):
            log.warning("%s login failed for %r", sess.who, user)
            return reply("LOGIN", 401, "Invalid credentials")
        sess.state, sess.user = USER, user
        log.info("%s logged in as %s@%s", sess.who, user, self.domain)
        return reply("LOGIN", 200)

    def cmd_quit(self, sess, msg):
        return reply("QUIT", 200)

    # ---------------------------------------------------------------- inbox
    def cmd_list(self, sess, msg):
        return reply("LIST", 200, messages=self.store.list_mails(sess.user))

    def cmd_fetch(self, sess, msg):
        msg_id = msg.get("msg_id")
        if not is_uuid(msg_id):
            return reply("FETCH", 400, "Invalid msg_id")
        mail = self.store.fetch_mail(sess.user, msg_id)
        if mail is None:
            return reply("FETCH", 404, "No such mail")
        paths = self.store.attachment_paths(msg_id, len(mail["attachments"]))
        if not all(os.path.isfile(p) for p in paths):
            log.error("%s attachments of %s are missing on disk", sess.who, msg_id)
            return reply("FETCH", 451, "Attachment unavailable")
        send_message(sess.conn, reply("FETCH", 200, mail=mail))
        for path in paths:                       # raw bytes right after the JSON reply
            send_file(sess.conn, path)
        log.info("%s fetched %s (%d attachment(s))", sess.who, msg_id, len(paths))
        return None

    def cmd_delete(self, sess, msg):
        msg_id = msg.get("msg_id")
        if not is_uuid(msg_id):
            return reply("DELETE", 400, "Invalid msg_id")
        if not self.store.delete_mail(sess.user, msg_id):
            return reply("DELETE", 404, "No such mail")
        log.info("%s deleted %s", sess.who, msg_id)
        return reply("DELETE", 200)

    # ----------------------------------------------------------- send/relay
    @staticmethod
    def _parse_mail(msg, need_from):
        if not is_uuid(msg.get("msg_id")):
            raise ValueError("msg_id must be a UUID string")
        mail = {"msg_id": msg["msg_id"]}
        if need_from:
            if split_address(msg.get("from")) is None:
                raise ValueError("invalid from address")
            mail["from"] = msg["from"]
        if split_address(msg.get("to")) is None:
            raise ValueError("invalid to address")
        mail["to"] = msg["to"]
        for field in ("subject", "body"):
            if not isinstance(msg.get(field), str):
                raise ValueError("%s must be a string" % field)
            mail[field] = msg[field]
        mail["attachments"] = parse_attachments(msg.get("attachments"))
        return mail

    def cmd_send(self, sess, msg):
        try:
            mail = self._parse_mail(msg, need_from=False)
        except ValueError as exc:
            return reply("SEND", 400, str(exc), **self._id_field(msg))
        msg_id = mail["msg_id"]
        mail["from"] = "%s@%s" % (sess.user, self.domain)
        local, domain = split_address(mail["to"])
        remote_ip = None
        if domain == self.domain:
            if not self.store.user_exists(local):
                log.info("%s SEND %s: recipient %s not found", sess.who, msg_id, mail["to"])
                return reply("SEND", 550, "Recipient not found", msg_id=msg_id)
            mail["_user"] = local
        else:
            if self.resolver is None:
                return reply("SEND", 451, "No name server configured", msg_id=msg_id)
            try:
                remote_ip = self.resolver.resolve_mail_host(domain)
            except DnsError as exc:
                code = 451 if exc.temporary else 550
                log.warning("%s SEND %s: DNS failure (%d): %s", sess.who, msg_id, code, exc)
                return reply("SEND", code, str(exc), msg_id=msg_id)

        temps, bad = [], None
        try:
            if mail["attachments"]:
                send_message(sess.conn, reply("SEND", 202, msg_id=msg_id))
                temps, bad = self._receive_attachments(sess, mail)
                if bad:
                    log.error("%s SEND %s: sha256 mismatch for %s", sess.who, msg_id, bad)
                    return reply("SEND", 451, "SHA-256 mismatch for attachment %s" % bad,
                                 msg_id=msg_id)
            if remote_ip is None:
                code, message = self._deliver_local(mail, temps)
                ok = code == 250
            else:
                code, message = self._relay_out(remote_ip, mail, temps)
                ok = code == 250
            if ok:
                log.info("%s SEND %s -> %s delivered (%d attachment(s))", sess.who, msg_id,
                         mail["to"], len(mail["attachments"]))
                return reply("SEND", 200, msg_id=msg_id)
            log.warning("%s SEND %s -> %s failed: %d %s", sess.who, msg_id, mail["to"], code, message)
            return reply("SEND", code, message, msg_id=msg_id)
        finally:
            for temp in temps:
                safe_remove(temp)

    def cmd_hello(self, sess, msg):
        domain = msg.get("domain")
        if not isinstance(domain, str) or not domain.strip():
            return reply("HELLO", 400, "Invalid domain")
        sess.state, sess.peer_domain = PEER, domain.strip().lower().rstrip(".")
        log.info("%s HELLO from domain %s", sess.who, sess.peer_domain)
        return reply("HELLO", 200)

    def cmd_relay(self, sess, msg):
        try:
            mail = self._parse_mail(msg, need_from=True)
        except ValueError as exc:
            return reply("RELAY", 400, str(exc), **self._id_field(msg))
        msg_id = mail["msg_id"]
        if split_address(mail["from"])[1] != sess.peer_domain:
            log.warning("%s RELAY %s: from-domain does not match HELLO domain", sess.who, msg_id)
            return reply("RELAY", 403, "from domain does not match HELLO", msg_id=msg_id)
        local, domain = split_address(mail["to"])
        if domain != self.domain:
            return reply("RELAY", 550, "Unknown domain", msg_id=msg_id)
        if not self.store.user_exists(local):
            return reply("RELAY", 550, "Recipient not found", msg_id=msg_id)
        mail["_user"] = local

        temps = []
        try:
            if mail["attachments"]:
                send_message(sess.conn, reply("RELAY", 202, msg_id=msg_id))
                temps, bad = self._receive_attachments(sess, mail)
                if bad:
                    log.error("%s RELAY %s: sha256 mismatch for %s", sess.who, msg_id, bad)
                    return reply("RELAY", 451, "SHA-256 mismatch for attachment %s" % bad,
                                 msg_id=msg_id)
            code, message = self._deliver_local(mail, temps)
            if code == 250:
                log.info("%s RELAY %s from %s stored for %s", sess.who, msg_id, mail["from"], mail["to"])
                return reply("RELAY", 250, msg_id=msg_id)
            return reply("RELAY", code, message, msg_id=msg_id)
        finally:
            for temp in temps:
                safe_remove(temp)

    # ------------------------------------------------------------- helpers
    def _receive_attachments(self, sess, mail):
        """Read all attachment bytes into temp files. Returns (temps, bad_name).
        Timeouts / disconnects clean up, log with the msg_id and propagate."""
        temps, bad = [], None
        try:
            for att in mail["attachments"]:
                temp = self.store.new_temp_path()
                temps.append(temp)
                digest = recv_file(sess.conn, att["size"], temp)
                if digest != att["sha256"] and bad is None:
                    bad = att["name"]       # keep reading: stream must stay in sync
            return temps, bad
        except BaseException as exc:
            for temp in temps:
                safe_remove(temp)
            log.error("%s attachment transfer failed msg_id=%s reason=%s: %s", sess.who,
                      mail["msg_id"], type(exc).__name__, exc)
            raise

    def _deliver_local(self, mail, temps):
        try:
            result = self.store.store_mail(mail, temps)
        except OSError as exc:
            log.error("storage error for %s: %s", mail["msg_id"], exc)
            return 451, "Temporary storage error"
        if result == "conflict":
            return 409, "msg_id already used with different content"
        if result == "duplicate":
            log.info("duplicate delivery of %s ignored", mail["msg_id"])
        return 250, None

    def _relay_out(self, ip, mail, temps):
        """Server-to-server delivery. Never retries. Returns (code, message)
        where 250 means success."""
        relay = {"type": "RELAY", "msg_id": mail["msg_id"], "from": mail["from"], "to": mail["to"],
                 "subject": mail["subject"], "body": mail["body"],
                 "attachments": mail["attachments"]}
        sock = None
        try:
            sock = socket.create_connection((ip, self.peer_port), timeout=IO_TIMEOUT)
            send_message(sock, {"type": "HELLO", "domain": self.domain})
            hello = recv_message(sock)
            if hello.get("type") != "HELLO" or hello.get("code") != 200:
                return 451, "Destination server refused HELLO (%s)" % hello.get("code")
            send_message(sock, relay)
            answer = recv_message(sock)
            if answer.get("code") == 202 and temps:
                for temp in temps:
                    send_file(sock, temp)
                answer = recv_message(sock)
            code = answer.get("code")
            if code == 250:
                return 250, None
            reason = answer.get("message") or "destination error"
            if code in (409, 550, 451):
                return code, reason
            return 451, "Destination server error %s: %s" % (code, reason)
        except (OSError, ProtocolError) as exc:
            reason = "timed out" if isinstance(exc, TimeoutError) else str(exc) or type(exc).__name__
            log.error("relay of %s to %s failed: %s", mail["msg_id"], ip, reason)
            return 451, "Destination server unreachable or did not answer (%s)" % reason
        finally:
            if sock is not None:
                sock.close()


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    domain = os.environ.get("DOMAIN")
    if not domain:
        sys.exit("DOMAIN environment variable is required")
    server = MailServer(
        domain=domain,
        data_dir=os.environ.get("DATA_DIR", "/data"),
        host=os.environ.get("BIND_HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "2525")),
        ns_host=os.environ.get("NAME_SERVER"),
        ns_port=int(os.environ.get("DNS_PORT", "53")),
        peer_port=int(os.environ.get("PEER_PORT", "2525")),
        idle_timeout=float(os.environ.get("IDLE_TIMEOUT", "300")),
        accounts=os.environ.get("ACCOUNTS", ""),
    )
    server.bind()
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.stop, daemon=True).start())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
