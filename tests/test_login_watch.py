#!/usr/bin/env python3
"""login-watch: each alert once, no alarm from a pane that only quotes the error.

    python3 tests/test_login_watch.py
"""
import json, os, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.join(HERE, "..", "bin", "login-watch")
ERR = "● Login reached its time limit · Please run /login"


def run(d, now, status, panes):
    json.dump(status, open(os.path.join(d, "status.json"), "w"))
    json.dump(panes, open(os.path.join(d, "panes.json"), "w"))
    log = os.path.join(d, "sent.log"); open(log, "w").close()
    for name in ("wa", "bc"):
        p = os.path.join(d, name)
        open(p, "w").write('#!/bin/sh\necho "%s $*" >> %s\n' % (name, log)); os.chmod(p, 0o755)
    env = dict(os.environ, LOGIN_WATCH_STATE=os.path.join(d, "state.json"), LOGIN_WATCH_NOW=str(now),
               LOGIN_WATCH_STATUS_FILE=os.path.join(d, "status.json"), LOGIN_WATCH_PANES_FILE=os.path.join(d, "panes.json"),
               LOGIN_WATCH_WA_BIN=os.path.join(d, "wa"), LOGIN_WATCH_BC_BIN=os.path.join(d, "bc"))
    subprocess.run([sys.executable, BIN], env=env, capture_output=True, check=True)
    return [l for l in open(log).read().splitlines() if l]


def iso(ts): return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))


def main():
    now = 1_800_000_000; fails = 0
    def check(name, got, want):
        nonlocal fails
        ok = got == want; fails += not ok
        print(("PASS " if ok else "FAIL ") + name + ("" if ok else ": got %r want %r" % (got, want)))
    with tempfile.TemporaryDirectory() as d:
        up = {"loggedIn": True, "loginExpiresAt": iso(now + 10 * 86400)}
        check("first run: old errors are the baseline", len(run(d, now, up, {"s": ERR})), 0)
        check("a pane quoting the phrase is not an outage",
              len(run(d, now, up, {"s": ERR, "_dashboard": "● The outage: 'Login reached its time limit' everywhere\n  ⎿ grep Login reached its time limit"})), 0)
        soon = {"loggedIn": True, "loginExpiresAt": iso(now + 2 * 86400)}
        sent = run(d, now, soon, {"s": ERR})
        check("3-day warning goes out on WhatsApp and Basecamp", [l.split()[0] for l in sent], ["wa", "bc"])
        check("3-day warning only once", len(run(d, now, soon, {"s": ERR})), 0)
        sent = run(d, now + 1.5 * 86400, soon, {"s": ERR})
        check("1-day warning", len(sent) == 2 and "under 1 day" in sent[0], True)
        sent = run(d, now + 3 * 86400, soon, {"s": ERR + "\n" + ERR})
        check("DOWN on a new error reply", len(sent) == 2 and "has expired" in sent[0], True)
        check("DOWN only once", len(run(d, now + 3 * 86400, soon, {"s": ERR + "\n" + ERR})), 0)
        back = {"loggedIn": True, "loginExpiresAt": iso(now + 33 * 86400)}
        sent = run(d, now + 3.1 * 86400, back, {"s": ERR + "\n" + ERR})
        check("BACK tells _dashboard and both channels", sorted(l.split()[0] + " " + l.split()[1] for l in sent),
              ["bc ping-reply", "bc tell", "wa reply"])
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
