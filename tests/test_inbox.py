#!/usr/bin/env python3
"""inbox-server (the phone drop) and dispatch (handing work on). Nothing is typed into a real
session: `tell`, `bc-threads` and `open-item` are stubbed, and HOME is a temp dir."""
import base64, json, os, re, tempfile, threading, types, unittest, urllib.error, urllib.request
from http.server import ThreadingHTTPServer

BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin")
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 300
JPG = b"\xff\xd8\xff\xe0" + b"\0" * 300


def load(name, home):
    os.environ["HOME"] = home
    for k in ("INBOX_DIR", "INBOX_TOKEN_FILE"): os.environ.pop(k, None)
    m = types.ModuleType(name.replace("-", "_")); m.__dict__["__name__"] = m.__name__
    exec(compile(open(os.path.join(BIN, name)).read(), name, "exec"), m.__dict__)
    return m


def multipart(fields):
    b = "----t3st"; out = b""
    for name, val, fn in fields:
        disp = 'form-data; name="%s"' % name + ('; filename="%s"' % fn if fn else "")
        out += b"--" + b.encode() + b"\r\nContent-Disposition: " + disp.encode() + b"\r\n\r\n"
        out += (val if isinstance(val, bytes) else val.encode()) + b"\r\n"
    return "multipart/form-data; boundary=" + b, out + b"--" + b.encode() + b"--\r\n"


class Parse(unittest.TestCase):
    def setUp(self):
        self.old = os.environ.get("HOME"); self.home = tempfile.mkdtemp(); self.m = load("inbox-server", self.home)
    def tearDown(self): os.environ["HOME"] = self.old

    def test_multipart_two_images_note_and_hint(self):
        ct, body = multipart([("image", PNG, "a.png"), ("image", JPG, "b.jpg"), ("note", "look at this alert", None), ("to", "new", None)])
        note, hint, imgs = self.m.parse_body(ct, body)
        self.assertEqual((note, hint, len(imgs)), ("look at this alert", "new", 2))

    def test_json_base64_and_raw_image(self):
        j = json.dumps({"image": "data:image/png;base64," + base64.b64encode(PNG).decode(), "text": "hi"}).encode()
        self.assertEqual(self.m.parse_body("application/json", j)[0], "hi")
        self.assertEqual(len(self.m.parse_body("application/json", j)[2]), 1)
        self.assertEqual(len(self.m.parse_body("image/png", PNG)[2]), 1)

    def test_save_and_line(self):
        iid, paths = self.m.save_item("route this", "", [PNG], {"ip": "x"}, inbox=os.path.join(self.home, "inbox"))
        d = os.path.dirname(paths[0])
        self.assertEqual(oct(os.stat(d).st_mode & 0o777), "0o700")
        self.assertTrue(os.path.exists(os.path.join(d, "note.txt")))
        line = self.m.notify_line(iid, paths, "route this", "")
        self.assertTrue(line.startswith(self.m.PREFIX))
        self.assertIn(paths[0].replace(self.home, "~", 1), line)
        self.assertIn("authorises no email send", line)
        # the box typed it, so bc-threads must not read it as a person at the pane
        self.assertIn('"%s"' % self.m.PREFIX, open(os.path.join(BIN, "bc-threads")).read())


class Http(unittest.TestCase):
    def setUp(self):
        self.old = os.environ.get("HOME"); self.home = tempfile.mkdtemp()
        self.m = load("inbox-server", self.home)
        tok = os.path.join(self.home, "token"); open(tok, "w").write("s3cret\n")
        self.m.TOKEN_FILE = tok; self.m.INBOX = os.path.join(self.home, "inbox"); os.makedirs(self.m.INBOX)
        self.told = []; self.m.tell = lambda line: (self.told.append(line) or True, "-> told")
        self.m.spawn = lambda f, *a: f(*a)                       # deliver inline, so the test can see it
        self.m.time.sleep = lambda s: None
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self.m.H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d/" % self.srv.server_address[1]
    def tearDown(self): self.srv.shutdown(); os.environ["HOME"] = self.old

    def post(self, q, ct, body):
        req = urllib.request.Request(self.url + q, data=body, headers={"Content-Type": ct})
        try:
            with urllib.request.urlopen(req) as r: return r.status, r.read().decode()
        except urllib.error.HTTPError as e: return e.code, e.read().decode()

    def test_token_gate(self):
        self.assertEqual(self.post("", "image/png", PNG)[0], 403)
        self.assertEqual(self.post("?k=wrong", "image/png", PNG)[0], 403)
        self.assertEqual(self.told, [])
        self.assertEqual(os.listdir(self.m.INBOX), [])

    def test_drop_is_filed_and_told(self):
        ct, body = multipart([("image", PNG, "a.png"), ("note", "vercel alert, who owns this", None)])
        code, text = self.post("?k=s3cret", ct, body)
        self.assertEqual(code, 200, text)
        (iid,) = os.listdir(self.m.INBOX)
        self.assertIn(iid, text)
        self.assertTrue(os.path.exists(os.path.join(self.m.INBOX, iid, "1.png")))
        import time
        for _ in range(40):                                   # the router is told after the phone has its answer
            if "told" in json.load(open(os.path.join(self.m.INBOX, iid, "meta.json"))): break
            time.sleep(0.05)
        self.assertTrue(json.load(open(os.path.join(self.m.INBOX, iid, "meta.json")))["told"])
        self.assertEqual(len(self.told), 1); self.assertIn("vercel alert", self.told[0])

    def test_router_first_then_head_session(self):
        calls = []
        def run(cmd, **k):
            calls.append(cmd[2]); return types.SimpleNamespace(returncode=0 if cmd[2] == "_dashboard" else 1, stdout="", stderr="no such session")
        ok, out = load("inbox-server", self.home).tell("x", run=run)
        self.assertTrue(ok); self.assertEqual(calls, ["inbox", "_dashboard"])

    def test_empty_drop_refused(self):
        self.assertEqual(self.post("?k=s3cret", "text/plain", b"")[0], 400)


class Dispatch(unittest.TestCase):
    def setUp(self):
        self.old = os.environ.get("HOME"); self.home = tempfile.mkdtemp(); self.d = load("dispatch", self.home)
        self.d.INBOX = os.path.join(self.home, "inbox")
    def tearDown(self): os.environ["HOME"] = self.old

    def drop(self, name, routed=False):
        p = os.path.join(self.d.INBOX, name); os.makedirs(p)
        open(os.path.join(p, "1.png"), "wb").write(PNG)
        json.dump({"images": ["1.png"], "told": True}, open(os.path.join(p, "meta.json"), "w"))
        if routed: json.dump([{"to": "x"}], open(os.path.join(p, "routed.json"), "w"))

    def test_existing_line_carries_images_and_item(self):
        s = self.d.existing_line("check the 02:00 spike", [os.path.join(self.home, "inbox/a/1.png")], "oi-60")
        self.assertTrue(s.startswith(self.d.TELL_PREFIX))
        self.assertIn("~/inbox/a/1.png", s); self.assertIn("open-item done oi-60", s)
        self.assertIn('"%s"' % self.d.TELL_PREFIX, open(os.path.join(BIN, "bc-threads")).read())
        self.assertNotIn("AskUserQuestion", s)                       # not from the phone: no owner prompt
        self.assertIn("AskUserQuestion", self.d.existing_line("x", [], "oi-1", phone=True))
        self.assertIn("owner-alert", self.d.new_brief("GOAL: x", [], None, phone=True))

    def test_new_brief_lists_images(self):
        b = self.d.new_brief("GOAL: x\n", [os.path.join(self.home, "i/1.png")], "oi-61")
        self.assertIn("IMAGES", b); self.assertIn("- ~/i/1.png", b); self.assertIn("TRACKED as oi-61", b)

    def test_unrouted_and_mark(self):
        self.drop("20261213-0400-aaaa"); self.drop("20261213-0401-bbbb", routed=True)
        self.assertEqual([r[0] for r in self.d.unrouted()], ["20261213-0400-aaaa"])
        self.d.mark_routed("20261213-0400-aaaa", {"to": "s", "item": "oi-1"})
        self.assertEqual(self.d.unrouted(), [])

    def test_close_without_a_session(self):
        import subprocess, sys
        self.drop("20261213-0403-dddd")
        env = dict(os.environ, INBOX_DIR=self.d.INBOX)
        r = subprocess.run([sys.executable, os.path.join(BIN, "dispatch"), "--close", "20261213-0403-dddd", "a test"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.d.unrouted(), [])
        self.assertEqual(json.load(open(os.path.join(self.d.INBOX, "20261213-0403-dddd", "routed.json")))[0]["closed"], "a test")

    def test_from_defaults_to_the_drop_images(self):
        self.drop("20261213-0402-cccc")
        a = types.SimpleNamespace(image=None, from_id="20261213-0402-cccc")
        self.assertEqual([os.path.basename(p) for p in self.d.images_from(a)], ["1.png"])


class OwnerAlert(unittest.TestCase):
    def setUp(self):
        self.old = os.environ.get("HOME"); self.home = tempfile.mkdtemp(); self.o = load("owner-alert", self.home)
    def tearDown(self): os.environ["HOME"] = self.old

    def test_throttle(self):
        self.assertEqual(self.o.throttled({}, "s", 10000), "")
        self.assertIn("ago", self.o.throttled({"last": {"s": 9800}}, "s", 10000))
        self.assertEqual(self.o.throttled({"last": {"s": 9000}}, "s", 10000), "")
        self.assertIn("last hour", self.o.throttled({"sent": [9990] * 12}, "t", 10000))

    def test_compose_and_no_owner(self):
        self.assertEqual(self.o.compose("a  question\n", "gulliver", "https://x/y"), "gulliver: a question https://x/y")
        import subprocess, sys
        r = subprocess.run([sys.executable, os.path.join(BIN, "owner-alert"), "x", "--session", "s"], capture_output=True,
                           text=True, env=dict(os.environ, HOME=self.home))
        self.assertNotEqual(r.returncode, 0); self.assertIn("no alert_whatsapp", r.stderr)


if __name__ == "__main__":
    unittest.main()
