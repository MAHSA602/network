"""Command-line MiniMail client.   python -m client.cli --host mail-a --port 2525"""
import argparse
import getpass
import shlex
import sys

from client.client import ClientError, MiniMailClient

HELP = """commands:
  register <user> [password]
  login <user> [password]
  send <to> <subject> <body> [file ...]     (quote text with spaces; no args = prompts)
  list
  read <n|msg_id>        show a mail (marks it read) and save its attachments
  delete <n|msg_id>
  help | quit"""


def show(resp):
    code = resp.get("code")
    ok = code in (200, 202)
    print(("OK %s" % code) if ok else "ERROR %s: %s" % (code, resp.get("message", "")))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="localhost")
    ap.add_argument("--port", type=int, default=2525)
    ap.add_argument("--downloads", default="downloads")
    args = ap.parse_args(argv)
    cl = MiniMailClient(args.host, args.port, args.downloads)
    last = []
    print("MiniMail client -> %s:%d   (type 'help')" % (args.host, args.port))
    while True:
        try:
            line = input("minimail%s> " % ("(%s)" % cl.user if cl.user else ""))
        except (EOFError, KeyboardInterrupt):
            print()
            break
        try:
            parts = shlex.split(line)
        except ValueError as exc:
            print("parse error:", exc)
            continue
        if not parts:
            continue
        cmd, rest = parts[0].lower(), parts[1:]
        try:
            if cmd in ("quit", "exit"):
                break
            elif cmd == "help":
                print(HELP)
            elif cmd in ("register", "login"):
                user = rest[0] if rest else input("user: ")
                password = rest[1] if len(rest) > 1 else getpass.getpass("password: ")
                show(getattr(cl, cmd)(user, password))
            elif cmd == "send":
                if len(rest) >= 3:
                    to, subject, body, files = rest[0], rest[1], rest[2], rest[3:]
                else:
                    to = input("to: ")
                    subject = input("subject: ")
                    print("body (end with a line containing only '.'):")
                    lines = []
                    while (l := input()) != ".":
                        lines.append(l)
                    body = "\n".join(lines)
                    files = shlex.split(input("attachments (paths, optional): "))
                resp = cl.send(to, subject, body, files)
                show(resp)
                if resp.get("code") == 451:
                    print("(temporary failure: sending the same mail again re-uses its id)")
            elif cmd == "list":
                resp = cl.list()
                if resp.get("code") != 200:
                    show(resp)
                    continue
                last = resp["messages"]
                if not last:
                    print("(empty)")
                for i, m in enumerate(last, 1):
                    print("%2d. [%s] %s  from %s  %s" % (i, " " if m["read"] else "N",
                          m["msg_id"], m["from"], m["subject"]))
            elif cmd in ("read", "delete"):
                if not rest:
                    print("usage: %s <n|msg_id>" % cmd)
                    continue
                ref = rest[0]
                msg_id = last[int(ref) - 1]["msg_id"] if ref.isdigit() and 0 < int(ref) <= len(last) else ref
                if cmd == "delete":
                    show(cl.delete(msg_id))
                    continue
                resp, saved, errors = cl.fetch(msg_id)
                if resp.get("code") != 200:
                    show(resp)
                    continue
                m = resp["mail"]
                print("From:    %s\nTo:      %s\nSubject: %s\n\n%s" % (m["from"], m["to"], m["subject"], m["body"]))
                for p in saved:
                    print("attachment saved:", p)
                for e in errors:
                    print("ATTACHMENT ERROR:", e)
        except ClientError as exc:
            print("ERROR:", exc)
        except (IndexError, ValueError) as exc:
            print("bad input:", exc)
    cl.quit()


if __name__ == "__main__":
    sys.exit(main())
