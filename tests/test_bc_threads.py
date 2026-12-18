#!/usr/bin/env python3
"""Regression suite for the bc-threads sweep.

Every case here is a bug that shipped: held mentions replaying, edits never seen, posts
never swept, a quarantined owner woken, an MCP dialog blinking its clock away, a submitted
message mistaken for unsent input, a dismissed mention re-queued, a held mention nobody heard
about. The sweep is loaded as a module with Basecamp, tmux and the dashboard stubbed out, so
a run touches nothing on the box.

    python3 tests/test_bc_threads.py
"""
import json, os, sys, tempfile, types, unittest, argparse, re, warnings
warnings.simplefilter("ignore", ResourceWarning)

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "bin", "bc-threads")
ME = 52994184


def load_module(tmp):
    os.environ["BC_THREADS_FILE"] = os.path.join(tmp, "bc-threads.json")
    os.environ["BC_HISTORY_FILE"] = os.path.join(tmp, "bc-history.jsonl")
    os.environ["BC_TRANSCRIPTS_DIR"] = os.path.join(tmp, "transcripts")
    os.environ["BC_HELD_FILE"] = os.path.join(tmp, "held-tells.json")
    src = open(SRC).read()
    cut = src.rfind("\n", 0, src.index("argparse.ArgumentParser("))
    m = types.ModuleType("bct")
    exec(compile(src[:cut], "bc-threads", "exec"), m.__dict__)
    m.SLEEPING = os.path.join(tmp, "sleeping.json")
    m.GAPS = os.path.join(tmp, "gaps.jsonl")
    return m


def mention(text, who=ME):
    return ('<bc-attachment sgid="x" content-type="application/vnd.basecamp.mention">'
            '<figure>gid://bc3/Person/%d</figure></bc-attachment> %s' % (who, text))


def comment(cid, thread, text, at="2026-10-16T10:00:00.000Z", updated=None, creator=(1, "Christy"),
            project="26534091", kind="Todo", title="Thread"):
    return {"id": cid, "created_at": at, "updated_at": updated or at,
            "creator": {"id": creator[0], "name": creator[1]}, "bucket": {"id": project, "name": "P"},
            "parent": {"id": thread, "title": title, "type": kind, "url": ""},
            "content": mention(text), "app_url": "https://bc/%s" % cid}


class Harness:
    """Stubs for everything that leaves the process."""

    def __init__(self, m, sessions, places, parents=None, last=100):
        self.m, self.sessions, self.deliveries, self.spawns, self.parents = m, sessions, [], [], parents or {}
        self.comments, self.posts = [], []
        m.sessions = lambda: {n: dict(alive=True, status=s, bridge="b") for n, s in self.sessions.items()}
        m.tmux_has = lambda n: n in self.sessions or n == "_dashboard"
        m.pane_blocked = lambda s: False
        m.ensure_bridge = lambda n, wait=30: True
        m.deliver = lambda n, t: self.deliveries.append((n, t))
        m.sweep_comments = lambda limit: list(self.comments)
        m.sweep_posts = lambda: list(self.posts)
        m.whoami = lambda reg: {"id": ME, "name": "AI"}
        m.parent_id = lambda reg, proj, rid, url="": self.parents.get(str(rid), "")
        m.sync_transcript = lambda reg, p, t, title="", url="", write=True, edited=(): ("/tmp/t.md", "1", 1)
        m.dialog_sweep = lambda reg, notify, dry=False: False
        m.orphan_notice = lambda *a, **k: None
        m.ensure_hook = lambda reg, p: None
        m.drop_hook = lambda *a, **k: None
        m.bc = lambda *a, **k: {}
        m.wake = lambda n, wait=120: self.sessions.__setitem__(n, "idle") or True
        m.fetch = lambda p, r: {}
        m.spawn_child = self._spawn
        reg = {"places": places, "parents": {}, "orphans": {}, "edits": {}, "delivered": {},
               "mention_last_id": last, "post_last_id": 0, "transcripts": {}, "self": {"id": ME}}
        m.save(reg)

    def _spawn(self, reg, parent, project, tid, title, url, kind):
        name = parent + "__child"
        self.spawns.append((parent, tid))
        reg["places"][str(tid)] = {"session": name, "kind": kind, "project": project, "title": title}
        self.sessions[name] = "busy"
        return name

    def sweep(self):
        a = argparse.Namespace(no_pings=True, dry_run=False, verbose=False, limit=100, notify="_dashboard")
        self.m.cmd_watch(a)
        return self.m.load()

    def to(self, sess):
        return [t for n, t in self.deliveries if n == sess]


class SweepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.m = load_module(self.tmp)

    # -- held mentions must not replay what was already delivered --------------------
    def test_held_mention_does_not_replay_delivered_ones(self):
        h = Harness(self.m, {"a": "busy", "b": "idle"},
                    {"T1": {"session": "a", "kind": "Todo", "project": "26534091"},
                     "T2": {"session": "b", "kind": "Todo", "project": "26534091"}})
        h.comments = [comment(101, "T1", "for a"), comment(102, "T2", "for b")]
        reg = h.sweep()
        self.assertEqual(len(h.to("b")), 1)
        self.assertEqual(reg["mention_last_id"], 100, "watermark pinned below the held mention")
        self.assertIn("102", reg["delivered"])
        h.sweep(); h.sweep()
        self.assertEqual(len(h.to("b")), 1, "b must not receive 102 again while a's mention is held")
        h.sessions["a"] = "idle"
        reg = h.sweep()
        self.assertEqual(len(h.to("a")), 1)
        self.assertEqual(reg["mention_last_id"], 102)

    # -- an edited comment is seen once more; Basecamp's own seconds-later bump is not ----
    def test_edit_is_redelivered_once_and_a_tiny_bump_is_not(self):
        h = Harness(self.m, {"a": "idle"}, {"T1": {"session": "a", "kind": "Todo", "project": "26534091"}})
        c = comment(101, "T1", "first")
        h.comments = [c]; h.sweep()
        self.assertEqual(len(h.to("a")), 1)
        c["updated_at"] = "2026-10-16T10:00:09.000Z"; h.sweep()
        self.assertEqual(len(h.to("a")), 1, "a 9-second bump is not an edit")
        c["updated_at"] = "2026-10-16T10:05:00.000Z"; c["content"] = mention("first, and please publish")
        h.sweep()
        self.assertEqual(len(h.to("a")), 2, "a real edit is delivered again")
        self.assertIn("EDITED", h.to("a")[1])
        h.sweep()
        self.assertEqual(len(h.to("a")), 2, "but only once")

    # -- a message-board post is swept like a comment and spawns from the board's owner --
    def test_post_with_mention_spawns_from_board_owner(self):
        h = Harness(self.m, {"a": "idle"}, {"B1": {"session": "a", "kind": "Message::Board", "project": "26534091"}},
                    parents={"103": "B1"})
        h.posts = [{"id": 103, "created_at": "2026-10-16T10:00:00.000Z", "updated_at": "2026-10-16T10:00:00.000Z",
                    "creator": {"id": 1, "name": "Christy"}, "bucket": {"id": "26534091"}, "_post": True,
                    "content": "Q & A\n" + mention("where do I add contacts?"), "app_url": "",
                    "parent": {"id": 103, "title": "Q & A", "type": "Message", "url": ""}}]
        reg = h.sweep()
        self.assertEqual(h.spawns, [("a", "103")])
        self.assertEqual(reg["places"]["103"]["session"], "a__child")
        self.assertLess(reg["post_last_id"], 103, "post watermark pinned below the held post")
        h.sessions["a__child"] = "idle"
        reg = h.sweep()
        self.assertEqual(len(h.to("a__child")), 1)
        self.assertEqual(reg["post_last_id"], 103)

    # -- a Campfire mention is delivered in place to the project's session, never spawns ---
    def test_campfire_mention_delivers_in_place_to_project_session(self):
        h = Harness(self.m, {"a": "idle"},
                    {"B1": {"session": "a", "kind": "Message::Board", "project": "11789795"},
                     "T8": {"session": "a", "kind": "Message", "project": "11789795"},
                     "T9": {"session": "a", "kind": "Message", "project": "11789795"}})
        self.m.campfire_of = lambda reg, p: "7001"
        lines = [{"id": 500, "created_at": "2026-11-05T19:53:00.000Z", "creator": {"id": 2, "name": "Christy"},
                  "bucket": {"id": "11789795"}, "content": "post the updates for AI or send them to you?", "app_url": ""}]
        self.m.bc = lambda *a, **k: list(lines) if (len(a) > 2 and "lines.json" in a[2]) else {}
        reg = h.sweep()
        self.assertEqual(h.deliveries, [], "first run learns the newest line and delivers nothing")
        self.assertEqual(reg["campfire_last_id"], 500)
        self.assertEqual(reg["places"]["7001"]["kind"], "Chat::Transcript")
        self.assertEqual(reg["places"]["7001"]["session"], "a", "the board's owner stands for the project")
        lines.append({"id": 501, "created_at": "2026-11-05T20:14:00.000Z", "creator": {"id": 3, "name": "Mansoor"},
                      "bucket": {"id": "11789795"}, "content": mention("grab beachfront updates from my email"), "app_url": ""})
        lines.append({"id": 502, "created_at": "2026-11-05T20:15:00.000Z", "creator": {"id": 3, "name": "Mansoor"},
                      "bucket": {"id": "11789795"}, "content": "no mention here", "app_url": ""})
        reg = h.sweep()
        self.assertEqual(len(h.to("a")), 1, "the mention is delivered to a in place")
        self.assertIn("Campfire", h.to("a")[0])
        self.assertEqual(h.spawns, [], "a owns two leaves, yet a Campfire mention never peels off a child")
        self.assertEqual(reg["campfire_last_id"], 502)
        self.assertEqual(reg["post_last_id"], 0, "campfire lines do not move the post watermark")
        self.assertEqual(self.m.leaves_of(reg, "a"), ["T8", "T9"], "a Campfire is not a leaf")
        # a held campfire mention pins its own watermark
        h.sessions["a"] = "busy"
        lines.append({"id": 503, "created_at": "2026-11-05T20:16:00.000Z", "creator": {"id": 3, "name": "Mansoor"},
                      "bucket": {"id": "11789795"}, "content": mention("and the december one"), "app_url": ""})
        reg = h.sweep()
        self.assertEqual(reg["campfire_last_id"], 502, "held: watermark pinned below 503")
        h.sessions["a"] = "idle"; reg = h.sweep()
        self.assertEqual(len(h.to("a")), 2); self.assertEqual(reg["campfire_last_id"], 503)

    # -- a reply to a Campfire is a chat line, through the same wrapper ---------------------
    def test_reply_to_campfire_posts_a_line(self):
        h = Harness(self.m, {"a": "idle"},
                    {"7001": {"session": "a", "kind": "Chat::Transcript", "project": "11789795", "title": "Campfire"}})
        calls = []
        def fake_bc(*a, **k):
            calls.append(a)
            if a[:2] == ("api", "post"): return {"id": 9001, "bucket": {"id": "11789795"}}
            return {}
        self.m.bc = fake_bc
        self.m.cmd_reply(argparse.Namespace(text="- on it: reading the mailbox now", recording="7001", session="a",
                                            project=None, no_track=False, long=None, proven=None))
        posts = [c for c in calls if c[:2] == ("api", "post")]
        self.assertEqual(len(posts), 1)
        self.assertIn("/buckets/11789795/chats/7001/lines.json", posts[0][2])
        self.assertFalse(any(c[:2] == ("comments", "create") for c in calls), "never a comment on a chat")
        self.assertIn(9001, self.m.load()["places"]["7001"]["ours"])

    # -- reply --no-track on a thread another session owns: say it, never take the thread ---
    # 2026-12-18: a session posted --no-track onto a thread another session owned; the wrapper
    # posted, then fell through to register() and died "REFUSED: already owns thread ...", so the comment
    # id was never recorded against the place. A replier that owned nothing would have TAKEN it.
    def test_reply_no_track_on_owned_thread_keeps_owner_and_records_comment(self):
        for replier in ("b", "c"):            # b owns another thread; c owns none
            h = Harness(self.m, {"owner": "idle", "b": "idle", "c": "idle"},
                        {"7100": {"session": "owner", "kind": "Message", "project": "26534091", "title": "Add products"},
                         "7200": {"session": "b", "kind": "Message", "project": "1", "title": "B's own"}})
            def fake_bc(*a, **k):
                if a[:2] == ("comments", "create"): return {"id": 9101, "bucket": {"id": "26534091"}}
                return {"id": 7100, "type": "Message", "title": "Add products", "app_url": ""}
            self.m.bc = fake_bc
            try:
                self.m.cmd_reply(argparse.Namespace(text="- the list, as he wrote it", recording="7100",
                                                    session=replier, project=None, no_track=True,
                                                    long=None, proven=None))
            except SystemExit as e:
                self.fail("--no-track reply from %s refused after posting: %s" % (replier, e))
            place = self.m.load()["places"]["7100"]
            self.assertEqual(place["session"], "owner", "%s took the thread" % replier)
            self.assertIn(9101, place.get("ours", []), "comment not recorded against the place")

    # -- pings: an explicit empty ping_from means everyone may reach the anchor -------------
    def test_ping_allow_empty_list_means_everyone(self):
        self.assertEqual(self.m.ping_allow({}), [x.lower() for x in self.m.PING_FROM])
        self.assertEqual(self.m.ping_allow({"ping_from": []}), [], "[] = no allowlist = everyone")
        self.assertEqual(self.m.ping_allow({"ping_from": ["Christy Biggs"]}), ["christy biggs"])
        self.assertIn("ping-reply", self.m.ANCHOR_RULE)

    # -- a quarantined owner is no owner: the mention queues, nothing is woken ------------
    def test_quarantined_owner_queues_instead_of_waking(self):
        h = Harness(self.m, {}, {"T1": {"session": "rogue", "kind": "Message", "project": "49228821"}})
        json.dump({"rogue": {"sid": "x", "cwd": "/tmp", "dir": "/tmp", "quarantine": True}}, open(self.m.SLEEPING, "w"))
        h.comments = [comment(101, "T1", "fix it", project="49228821", kind="Message")]
        reg = h.sweep()
        self.assertIn("101", reg["orphans"])
        self.assertIn("quarantined", reg["orphans"]["101"]["why"])
        self.assertEqual(h.deliveries, [])

    # -- a submitted message echoes with the prompt glyph; that is not a dialog ------------
    def test_echoed_message_is_not_an_overlay(self):
        self.assertFalse(self.m.OVERLAY.search("❯ build it here\n  new task? /clear to save 126k tokens"))
        self.assertTrue(self.m.OVERLAY.search("  MCP server “x” requests your input\n  Esc to cancel"))
        self.assertTrue(self.m.OVERLAY.search("Yes, I accept"))
        self.assertTrue(self.m.OVERLAY.search("  \u276f Continue\n  Enter to select \u00b7 Esc to continue"), "the Remote Control menu blocks the pane")

    # -- a mention held past the nag threshold is reported once -------------------------
    def test_long_hold_is_reported_once(self):
        h = Harness(self.m, {"a": "busy"}, {"T1": {"session": "a", "kind": "Todo", "project": "26534091"}})
        h.comments = [comment(101, "T1", "old ask", at="2026-10-16T05:00:00.000Z")]
        self.m.HOLD_NAG_HOURS = 0.01
        h.sweep(); h.sweep()
        nags = [t for n, t in h.deliveries if n == "_dashboard" and "HELD" in t]
        self.assertEqual(len(nags), 1)
        self.assertIn("Christy", nags[0])

    # -- assign wakes a sleeping target; a quarantined one is refused ---------------------
    def test_assign_wakes_sleeper_and_refuses_quarantined(self):
        h = Harness(self.m, {"_dashboard": "idle"}, {})
        h.comments = [comment(101, "T9", "orphan")]; h.sweep()
        json.dump({"zz": {"sid": "x", "cwd": "/tmp", "dir": "/tmp"}, "q": {"sid": "x", "cwd": "/tmp", "dir": "/tmp", "quarantine": True}},
                  open(self.m.SLEEPING, "w"))
        self.m.tmux_has = lambda n: n in h.sessions
        woke = []
        self.m.wake = lambda n, wait=120: (woke.append(n), h.sessions.__setitem__(n, "idle")) and True
        self.m.register = lambda reg, pid, project, session, **k: reg["places"].setdefault(str(pid), {"session": session, "kind": "Todo", "project": project})
        with self.assertRaises(SystemExit): self.m.cmd_assign(argparse.Namespace(cid="101", session="q", fork=False))
        self.m.cmd_assign(argparse.Namespace(cid="101", session="zz", fork=False))
        self.assertEqual(woke, ["zz"])
        self.assertEqual(len(h.to("zz")), 1)

    # -- a to-do assigned to the agent routes like a mention, once -----------------------
    def test_assignment_routes_once(self):
        h = Harness(self.m, {}, {})
        self.m.sweep_assignments = lambda reg: [{"id": 555, "created_at": "2026-10-21T10:00:00.000Z", "updated_at": "2026-10-21T10:00:00.000Z",
            "creator": {"id": 7, "name": "Bibi"}, "bucket": {"id": "49334092"}, "content": "ASSIGNED TO THE AGENT: covers", "app_url": "",
            "_post": True, "_assigned": True, "parent": {"id": 555, "title": "Full Beauty Brands", "type": "Todo", "url": ""}}]
        reg = h.sweep()
        self.assertIn("555", reg["orphans"], "nobody owns it: it queues for a person")
        self.assertIn("555", reg["assigned_seen"])
        n = len(reg["orphans"]); h.sweep()
        self.assertEqual(len(h.m.load()["orphans"]), n, "injected once, not every sweep")

    # -- dismiss finishes a mention for good ---------------------------------------------
    def test_dismiss_marks_handled(self):
        h = Harness(self.m, {}, {})
        h.comments = [comment(101, "T9", "nobody owns this")]
        reg = h.sweep()
        self.assertIn("101", reg["orphans"])
        self.m.cmd_dismiss(argparse.Namespace(cid="101"))
        reg = h.sweep()
        self.assertNotIn("101", reg["orphans"], "a dismissed mention must not re-queue")
        self.assertIn("101", reg["delivered"])


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.m = load_module(self.tmp)
        self.m.parent_id = lambda reg, proj, rid, url="": {"L2": "B1", "999": "LIST"}.get(str(rid), "")
        self.m.superseded_by = lambda tid: {"OLD": "NEW"}.get(str(tid), "")
        self.m.tmux_has = lambda n: True
        self.m.ensure_hook = lambda reg, p: None
        self.reg = {"places": {
            "L1": {"session": "owner", "kind": "Todo", "project": "P"},
            "B1": {"session": "parent", "kind": "Message::Board", "project": "P"},
            "NEW": {"session": "succ", "kind": "Message", "project": "P"},
            "M1": {"session": "multi", "kind": "Todo", "project": "P"},
            "M2": {"session": "multi", "kind": "Todo", "project": "P"},
            "LIST": {"session": "lister", "kind": "Todolist", "project": "P"},
        }, "parents": {}, "spawn_per_task": True}

    def test_owned_leaf_delivers_in_place(self):
        self.assertEqual(self.m.nearest_session(self.reg, "P", "L1")[0::2], ("owner", True))
        self.assertEqual(self.m.nearest_session(self.reg, "P", "L1")[3], "")

    def test_container_spawns_a_child(self):
        s, why, owned, spawn_from = self.m.nearest_session(self.reg, "P", "L2")
        self.assertEqual((s, owned, spawn_from), ("parent", True, "parent"))

    def test_superseded_thread_routes_to_successor_owner(self):
        self.assertEqual(self.m.nearest_session(self.reg, "P", "OLD")[0], "succ")

    def test_multi_thread_owner_is_peeled(self):
        s, why, owned, spawn_from = self.m.nearest_session(self.reg, "P", "M1")
        self.assertEqual((s, spawn_from), ("multi", "multi"))
        self.assertIn("peeling", why)

    def test_unknown_thread_is_not_claimed(self):
        self.assertFalse(self.m.nearest_session(self.reg, "P", "ZZZ")[2])

    def test_forwarded_email_is_a_leaf_and_its_inbox_a_container(self):
        self.reg["places"]["INBOX"] = {"session": "parent", "kind": "Inbox", "project": "P"}
        self.m.parent_id = lambda reg, proj, rid, url="": {"FWD": "INBOX"}.get(str(rid), "")
        s, why, owned, spawn_from = self.m.nearest_session(self.reg, "P", "FWD")
        self.assertEqual((s, owned, spawn_from), ("parent", True, "parent"))
        with self.assertRaises(SystemExit): self.m.assert_one_leaf(self.reg, "owner", "FWD", "Inbox::Forward")

    def test_nested_folder_finds_the_vault_owner(self):
        self.reg["places"]["VAULT"] = {"session": "parent", "kind": "Vault", "project": "P"}
        self.m.parent_id = lambda reg, proj, rid, url="": {"DOC": "FOLDER", "FOLDER": "VAULT"}.get(str(rid), "")
        s, why, owned, spawn_from = self.m.nearest_session(self.reg, "P", "DOC")
        self.assertEqual((s, owned, spawn_from), ("parent", True, "parent"))

    def test_topic_session_may_own_several_threads(self):
        self.reg["topic_sessions"] = {"multi": {"topic": "franchise", "by": "Mansoor"}}
        self.m.assert_one_leaf(self.reg, "multi", "M9", "Todo")          # allowed: declared topic
        s, why, owned, spawn_from = self.m.nearest_session(self.reg, "P", "M1")
        self.assertEqual(spawn_from, "", "a topic session is not peeled")
        self.assertEqual(self.m.audit_violations(self.reg), [])

    def test_project_scope_delivers_everything_in_place(self):
        """A session scoped to a whole project gets every mention there: owned threads are
        not peeled, containers do not fork, unknown threads are claimed, and only there."""
        self.reg["project_sessions"] = {"P": {"session": "multi", "by": "Mansoor"}}
        self.m.quarantined = lambda n: False
        for tid in ("M1", "L2", "ZZZ", "L1"):
            s, why, owned, spawn_from = self.m.nearest_session(self.reg, "P", tid)
            self.assertEqual((s, owned, spawn_from), ("multi", True, ""), tid)
        self.assertFalse(self.m.nearest_session(self.reg, "Q", "ZZZ")[2], "another project is untouched")
        self.m.assert_one_leaf(self.reg, "multi", "M9", "Todo")
        self.assertEqual(self.m.audit_violations(self.reg), [])
        self.assertEqual(self.m.project_session(self.reg, "P"), "multi")

    def test_project_scope_quarantined_queues(self):
        self.reg["project_sessions"] = {"P": {"session": "multi", "by": "Mansoor"}}
        self.m.quarantined = lambda n: n == "multi"
        self.assertFalse(self.m.nearest_session(self.reg, "P", "L1")[2])

    def test_one_leaf_per_session(self):
        with self.assertRaises(SystemExit): self.m.assert_one_leaf(self.reg, "owner", "L9", "Todo")
        with self.assertRaises(SystemExit): self.m.assert_one_leaf(self.reg, "_dashboard", "L9", "Message")
        self.m.assert_one_leaf(self.reg, "owner", "LIST2", "Todolist")      # containers do not count
        self.m.assert_one_leaf(self.reg, "owner", "L1", "Todo")             # re-binding its own thread is fine
        self.m.assert_one_leaf(self.reg, "fresh", "L9", "Todo")


class DeliverTests(unittest.TestCase):
    """deliver() must notice when its keystrokes were not taken."""

    def setUp(self):
        self.m = load_module(tempfile.mkdtemp()); self.keys = []; self.status = "idle"; self.pane = ""
        m = self.m; h = self
        class R:
            def __init__(self, args, **k):
                self.stdout = h.pane
                if "send-keys" in args: h.keys.append(args[-1])
        m.subprocess = types.SimpleNamespace(run=lambda args, **k: R(args, **k), CalledProcessError=Exception)
        m.sessions = lambda: {"s": dict(alive=True, status=h.status)}
        m.time = types.SimpleNamespace(time=m.time.time, sleep=lambda x: None, strftime=m.time.strftime,
                                       gmtime=m.time.gmtime)
        m.transcript_of = lambda n: None              # no transcript: the pane test applies

    def test_taken_when_session_goes_busy(self):
        self.status = "busy"; self.m.deliver("s", "hello there")
        self.assertEqual(self.keys.count("Enter"), 1)

    def test_taken_when_echoed(self):
        self.pane = "\u276f hello there\n"; self.m.deliver("s", "hello there")
        self.assertEqual(self.keys.count("Enter"), 1)

    def test_retyped_once_then_reported(self):
        with self.assertRaises(RuntimeError): self.m.deliver("s", "hello there")
        self.assertEqual(self.keys.count("Enter"), 2)

    # -- 2026-12-02: a forked child was compacting when the mention was typed; the pane went
    #    busy (with the compaction), the delivery was recorded, and the text was swallowed.
    def _transcript(self, entries=()):
        path = os.path.join(tempfile.mkdtemp(), "t.jsonl")
        with open(path, "w") as f:
            for ts, text in entries:
                f.write(json.dumps({"type": "user", "timestamp": ts, "message": {"content": text}}) + "\n")
        self.m.transcript_of = lambda n: path
        return path

    def _append(self, path, text, ts="2999-01-01T00:00:00.000Z"):
        with open(path, "a") as f:
            f.write(json.dumps({"type": "user", "timestamp": ts, "message": {"content": text}}) + "\n")

    def test_busy_compaction_is_not_proof_of_delivery(self):
        self._transcript(); self.status = "busy"
        polls = iter(["busy"] * 5 + ["idle"] * 20 + ["busy"] * 5 + ["idle"] * 20)
        self.m.sessions = lambda: {"s": dict(alive=True, status=next(polls, "idle"))}
        with self.assertRaises(RuntimeError): self.m.deliver("s", "Basecamp \u2014 Worksheet Audit")
        self.assertEqual(self.keys.count("Enter"), 2, "swallowed while busy, so it is typed again")

    def test_taken_when_it_reaches_the_transcript(self):
        path = self._transcript([("2000-01-01T00:00:00.000Z", "Basecamp \u2014 an old one")])
        h = self
        def status():
            if h.keys.count("Enter") == 1 and not getattr(h, "done", False):
                h._append(path, "<pasted_content>Basecamp \u2014   Worksheet Audit, read it</pasted_content>"); h.done = True
            return {"s": dict(alive=True, status="busy")}
        self.m.sessions = status
        self.m.deliver("s", "Basecamp \u2014 Worksheet Audit, read it")
        self.assertEqual(self.keys.count("Enter"), 1)

    def test_queued_behind_a_busy_turn_is_waited_for_not_retyped(self):
        path = self._transcript(); h = self; n = {"i": 0}
        def status():
            n["i"] += 1
            if n["i"] == 40: h._append(path, "Basecamp \u2014 queued one")   # turn ends, queue drains
            return {"s": dict(alive=True, status="busy" if n["i"] < 40 else "idle")}
        self.m.sessions = status
        self.m.deliver("s", "Basecamp \u2014 queued one")
        self.assertEqual(self.keys.count("Enter"), 1, "a long busy spell is waited out, not double-typed")

    def test_an_older_identical_message_does_not_count(self):
        self._transcript([("2000-01-01T00:00:00.000Z", "Basecamp \u2014 same text")])
        with self.assertRaises(RuntimeError): self.m.deliver("s", "Basecamp \u2014 same text")

    # -- 2026-12-14/15, reported by the inbox router: a line typed into a busy session is
    #    queued, not written as a user entry, so it read as lost and was typed twice; and a
    #    line typed into an open AskUserQuestion became the answers to the owner's questions.
    def _entry(self, path, entry):
        with open(path, "a") as f: f.write(json.dumps(entry) + "\n")

    def test_a_line_queued_behind_a_busy_turn_is_taken(self):
        path = self._transcript(); h = self
        def status():
            if h.keys.count("Enter") == 1 and not getattr(h, "done", False):
                h._entry(path, {"type": "queue-operation", "operation": "enqueue", "timestamp": "2999-01-01T00:00:00Z",
                                "content": "<pasted_content id=\"0e38\">\nTask from Mansoor (via _dashboard): Another listing"})
                h.done = True
            return {"s": dict(alive=True, status="busy" if h.keys.count("Enter") < 1 or n["i"] < 200 else "idle")}
        n = {"i": 0}
        def counted():
            n["i"] += 1; return status()
        self.m.sessions = counted
        self.assertEqual(self.m.deliver("s", "Task from Mansoor (via _dashboard): Another listing"), "told")
        self.assertEqual(self.keys.count("Enter"), 1, "queued counts as taken: typed once")

    def test_a_queued_command_attachment_is_taken(self):
        path = self._transcript(); h = self
        def status():
            if h.keys.count("Enter") == 1 and not getattr(h, "done", False):
                h._entry(path, {"type": "attachment", "timestamp": "2999-01-01T00:00:00Z",
                                "attachment": {"type": "queued_command", "prompt": "Inbox line for you"}}); h.done = True
            return {"s": dict(alive=True, status="idle")}
        self.m.sessions = status
        self.assertEqual(self.m.deliver("s", "Inbox line for you"), "told")
        self.assertEqual(self.keys.count("Enter"), 1)

    def test_an_open_question_is_never_typed_into(self):
        self.m.HELD_WAIT = 0
        self.m.sessions = lambda: {"s": dict(alive=True, status="waiting", waiting_for="input needed")}
        self.assertEqual(self.m.deliver("s", "the drop was a mistake"), "held")
        self.assertEqual(self.keys, [], "no keys reach a session whose question is open")
        held = json.load(open(self.m.HELD_FILE))
        self.assertEqual([(i["session"], i["text"]) for i in held], [("s", "the drop was a mistake")])

    def test_a_dialog_in_the_pane_holds_the_line_too(self):
        self.m.HELD_WAIT = 0; self.pane = "  5. Type something.\nEnter to select \u00b7 Esc to cancel"
        self.assertEqual(self.m.deliver("s", "hello there"), "held"); self.assertEqual(self.keys, [])

    def test_the_retype_is_held_when_a_question_opened_meanwhile(self):
        self.m.HELD_WAIT = 0; self._transcript(); n = {"i": 0}
        def status():
            n["i"] += 1
            return {"s": dict(alive=True, status="idle" if n["i"] <= 5 else "waiting")}   # lost while idle, then a question opens
        self.m.sessions = status
        self.assertEqual(self.m.deliver("s", "hello there"), "held")
        self.assertEqual(self.keys.count("Enter"), 1, "never a second typing into the question")

    def test_without_hold_an_open_question_raises(self):
        self.m.HELD_WAIT = 0
        self.m.sessions = lambda: {"s": dict(alive=True, status="waiting")}
        with self.assertRaises(self.m.Held): self.m.deliver("s", "x", hold=False)
        self.assertFalse(os.path.exists(self.m.HELD_FILE))

    # -- 2026-12-16: every new session opens on the /remote-control menu (the launcher types it).
    #    Claude Code reports that as "dialog open", so the first mention to a freshly forked
    #    child was held and would have waited for ever. The menu only shows the link: Esc it.
    RC_MENU = ("\u276f /remote-control\n  Remote Control\n  This session is available in the Claude mobile app\n"
               "    Disconnect this session\n    Show QR code   Scan with your phone\n  \u276f Continue\n"
               "  \u2191/\u2193 to navigate \u00b7 enter to select \u00b7 esc to close\n")

    def test_the_remote_control_menu_is_closed_not_waited_on(self):
        self.m.HELD_WAIT = 0; self.pane = self.RC_MENU; h = self
        def status():
            if "Escape" in h.keys: h.pane = "\u276f hello there\n"
            return {"s": dict(alive=True, status="idle" if "Escape" in h.keys else "waiting", waiting_for="dialog open")}
        self.m.sessions = status
        self.assertEqual(self.m.deliver("s", "hello there"), "told")
        self.assertEqual(self.keys[0], "Escape", "the menu is closed before anything is typed")
        self.assertEqual(self.keys.count("Enter"), 1)

    def test_a_question_below_an_old_menu_is_not_escaped(self):
        self.m.HELD_WAIT = 0
        self.pane = self.RC_MENU + "".join("line %d\n" % i for i in range(12)) + "  1. Yes\nEnter to select \u00b7 Esc to cancel\n"
        self.m.sessions = lambda: {"s": dict(alive=True, status="waiting", waiting_for="input needed")}
        self.assertEqual(self.m.deliver("s", "hello there"), "held")
        self.assertNotIn("Escape", self.keys, "an Esc there would cancel the owner's question")

    def test_prompt_ready(self):
        self.pane = "Resume full session\n  Enter to confirm"; self.assertFalse(self.m.prompt_ready("s"))
        self.pane = "\u276f \n  bypass permissions on"; self.assertTrue(self.m.prompt_ready("s"))


class HeldDrainTests(unittest.TestCase):
    """The watch sweep types a held line once the question that held it is closed."""

    def setUp(self):
        self.m = load_module(tempfile.mkdtemp()); m = self.m
        self.status, self.typed, self.live, self.quar = {"s": "waiting"}, [], {"s", "_dashboard"}, set()
        m.sessions = lambda: {n: dict(alive=True, status=st) for n, st in self.status.items()}
        m.pane_blocked = lambda n: False
        m.tmux_has = lambda n: n in self.live
        m.asleep = lambda n: False
        m.quarantined = lambda n: n in self.quar
        real = m.deliver
        def fake(n, t, hold=True):
            if n != "_dashboard" and m.held_by(n):
                if not hold: raise m.Held(n)
                return real(n, t, hold)
            self.typed.append((n, t)); return "told"
        m.HELD_WAIT = 0; m.deliver = fake
        m.hold_line("s", "the line", "a question or dialog is open")

    def test_kept_while_the_question_is_open(self):
        self.m.drain_held("_dashboard")
        self.assertEqual(self.typed, []); self.assertEqual(len(json.load(open(self.m.HELD_FILE))), 1)

    def test_typed_once_the_question_closes(self):
        self.status["s"] = "idle"; self.m.drain_held("_dashboard")
        self.assertEqual(self.typed, [("s", "the line")]); self.assertEqual(json.load(open(self.m.HELD_FILE)), [])
        self.m.drain_held("_dashboard"); self.assertEqual(len(self.typed), 1, "typed once, not every sweep")

    def test_a_quarantined_session_has_its_line_dropped_and_reported(self):
        self.quar.add("s"); self.m.drain_held("_dashboard")
        self.assertEqual(json.load(open(self.m.HELD_FILE)), [])
        self.assertTrue(any(n == "_dashboard" and "dropped" in t for n, t in self.typed))


class GateTests(unittest.TestCase):
    def setUp(self):
        self.m = load_module(tempfile.mkdtemp())

    def test_prose_wall(self):
        self.assertEqual(self.m.prose_wall("Done.\n- fixed X\n- next: Y"), "")
        self.assertIn("no bullets", self.m.prose_wall(" ".join(["word"] * 120)))
        self.assertIn("words", self.m.prose_wall("\n".join("- item %d with a few more words here" % i for i in range(40))))

    def test_fix_claims(self):
        for s in ("fixed", "it is now live", "should be working", "deployed"):
            self.assertTrue(self.m.CLAIM_RE.search("ok, %s" % s), s)
        self.assertFalse(self.m.CLAIM_RE.search("looking at this now"))


class SocketTests(unittest.TestCase):
    """`_` sessions live on the admin socket by design, but a hand restart can land one on
    the default socket; the lookup must follow the session, or every ping to it is held."""

    def setUp(self):
        self.m = load_module(tempfile.mkdtemp())

    def _stub(self, present):
        def run(args, **kw):
            sock, name = args[2], args[-1].lstrip("=")
            return types.SimpleNamespace(returncode=0 if (sock, name) in present else 1)
        self.m.subprocess.run = run

    def test_underscore_session_found_on_default_socket(self):
        self._stub({("default", "_dashboard")})
        self.assertEqual(self.m.socket_for("_dashboard"), "default")

    def test_underscore_session_prefers_admin(self):
        self._stub({("admin", "_dashboard"), ("default", "_dashboard")})
        self.assertEqual(self.m.socket_for("_dashboard"), "admin")

    def test_plain_session_never_probes(self):
        self._stub(set())
        self.assertEqual(self.m.socket_for("beachfronts"), "default")


class DialogTests(unittest.TestCase):
    """The MCP dialog sweep against a scripted pane and a controllable clock."""

    def setUp(self):
        self.m = load_module(tempfile.mkdtemp())
        self.now = 1_000_000.0
        self.pane = ""
        self.keys = []
        m = self.m
        m.sessions = lambda: {"s": dict(alive=True, status="waiting")}
        m.tmux_has = lambda n: True
        self.sent = []
        m.deliver = lambda n, t: self.sent.append(t)
        m.person_driving = lambda name, hours=6.0: None
        fake_time = types.SimpleNamespace(time=lambda: self.now, sleep=lambda s: None,
                                          strftime=m.time.strftime, gmtime=m.time.gmtime, localtime=m.time.localtime, strptime=m.time.strptime)
        m.time = fake_time
        harness = self

        class R:  # subprocess.run stand-in
            def __init__(self, args, **k):
                self.stdout = harness.pane
                if "send-keys" in args:
                    harness.keys.append(args[-1])
                    if args[-1] == "Right": harness.pane = harness.pane.replace("❯ Accept    Decline", "Accept  ❯ Decline")
        m.subprocess = types.SimpleNamespace(run=lambda args, **k: R(args, **k), CalledProcessError=Exception)
        self.reg = {"dialogs": {}}

    DIALOG = ("  MCP server “claude.ai Supabase” requests your input\n"
              "  This SQL includes destructive operations (DROP, DELETE, TRUNCATE or UPDAT…\n"
              "  Run it on project abc?\n  ❯ Accept    Decline\n  Esc to cancel")

    def test_blink_keeps_clock_and_pings_once_then_declines(self):
        m = self.m
        self.pane = self.DIALOG; m.dialog_sweep(self.reg, "_dashboard")
        self.assertEqual(len(self.sent), 1); self.assertIn("parked on an MCP dialog", self.sent[0])
        since = self.reg["dialogs"]["s"]["since"]
        self.now += 120; self.pane = "❯ \n  bypass permissions on"; m.dialog_sweep(self.reg, "_dashboard")
        self.assertIn("s", self.reg["dialogs"], "a blink must not drop the record")
        self.now += 180; self.pane = self.DIALOG.replace("UPDAT…", "UPDATE without WHERE)"); m.dialog_sweep(self.reg, "_dashboard")
        self.assertEqual(len(self.sent), 1, "a redraw of the same dialog is not a new one")
        self.assertEqual(self.reg["dialogs"]["s"]["since"], since)
        self.now = since + 31 * 60; m.dialog_sweep(self.reg, "_dashboard")
        self.assertTrue(self.reg["dialogs"]["s"]["declined"])
        self.assertEqual(self.keys[-2:], ["Right", "Enter"])
        self.assertTrue(any("Declined" in t for t in self.sent))

    def test_person_driven_session_is_never_declined(self):
        m = self.m; m.person_driving = lambda name, hours=6.0: "2026-11-02T17:43:00"
        self.pane = self.DIALOG; m.dialog_sweep(self.reg, "_dashboard")
        self.assertEqual(len(self.sent), 1); self.assertIn("will NOT decline", self.sent[0])
        self.now += 45 * 60; m.dialog_sweep(self.reg, "_dashboard")
        self.assertNotIn("Enter", self.keys); self.assertEqual(len(self.sent), 1)

    def test_driven_dialog_stays_theirs_after_window_lapses(self):
        m = self.m; calls = {"n": 0}
        def pd(name, hours=6.0):
            calls["n"] += 1; return "2026-11-02T17:43:00" if calls["n"] == 1 else None
        m.person_driving = pd
        self.pane = self.DIALOG; m.dialog_sweep(self.reg, "_dashboard")
        self.now += 400 * 60; m.dialog_sweep(self.reg, "_dashboard")
        self.assertNotIn("Enter", self.keys)

    def test_never_accepts(self):
        m = self.m
        self.pane = self.DIALOG.replace("❯ Accept    Decline", "Accept    Decline")   # cursor nowhere
        m.dialog_sweep(self.reg, "_dashboard")
        self.now += 40 * 60; m.dialog_sweep(self.reg, "_dashboard")
        self.assertNotIn("Enter", self.keys, "Enter is only pressed with the cursor verifiably on Decline")



class TellTests(unittest.TestCase):
    """`bc-threads tell`: a timer's or watch's line reaches a session the way a mention does —
    a sleeping session is woken first, a quarantined one never is (2026-12-03)."""

    def setUp(self):
        self.m = load_module(tempfile.mkdtemp()); self.live, self.sleeping, self.quar = set(), set(), set()
        self.woken, self.told = [], []
        m = self.m
        m.resolve_session = lambda r: r
        m.tmux_has = lambda n: n in self.live
        m.asleep = lambda n: n in self.sleeping
        m.quarantined = lambda n: n in self.quar
        m.wake = lambda n, wait=120: (self.woken.append(n), self.live.add(n)) and True
        m.deliver = lambda n, t: self.told.append((n, t))

    def tell(self, sess, text="Reminder: re-run the gate"):
        self.m.cmd_tell(argparse.Namespace(session=sess, text=text))

    def test_a_live_session_is_told(self):
        self.live.add("s1"); self.tell("s1")
        self.assertEqual(self.told, [("s1", "Reminder: re-run the gate")]); self.assertEqual(self.woken, [])

    def test_a_sleeping_session_is_woken_then_told(self):
        self.sleeping.add("s1"); self.tell("s1")
        self.assertEqual(self.woken, ["s1"]); self.assertEqual(self.told[0][0], "s1")

    def test_a_quarantined_session_is_never_woken(self):
        self.sleeping.add("s1"); self.quar.add("s1")
        with self.assertRaises(SystemExit): self.tell("s1")
        self.assertEqual((self.woken, self.told), ([], []))

    def test_an_unknown_session_is_an_error(self):
        with self.assertRaises(SystemExit): self.tell("nobody")
        self.assertEqual(self.told, [])

    def test_a_held_line_is_reported_not_failed(self):
        self.live.add("s1"); self.m.deliver = lambda n, t: "held"
        import io, contextlib
        out = io.StringIO()
        with contextlib.redirect_stdout(out): self.tell("s1")
        self.assertIn("held for s1", out.getvalue())

    def test_a_delivery_never_taken_fails_loudly(self):
        self.live.add("s1")
        def lost(n, t): raise RuntimeError("delivery to s1 was typed twice and never taken")
        self.m.deliver = lost
        with self.assertRaises(SystemExit) as e: self.tell("s1")
        self.assertIn("never taken", str(e.exception.code))


class TranscriptOpeningTests(unittest.TestCase):
    """The first entry of a transcript is the record the thread hangs off, whatever its kind."""

    def setUp(self):
        self.m = load_module(tempfile.mkdtemp())

    def _bc(self, records):
        def fake(*a, **k):
            path = a[2] if len(a) > 2 else ""
            if "comments.json" in path: return []
            for frag, rec in records.items():
                if frag in path: return rec
            return {"ok": False, "error": "not found"}
        self.m.bc = fake

    def test_todo_description_is_the_first_entry(self):
        self._bc({"/todos/77.json": {"id": 77, "created_at": "2026-11-09T16:22:00.000Z",
                                     "creator": {"name": "Christy"},
                                     "description": "<p>Pull the catalog from <a href='x'>the PDF</a> and prepare the feed.</p>"}})
        reg = {"places": {"77": {"kind": "Todo", "project": "10642794", "session": "v"}}}
        path, first, n = self.m.sync_transcript(reg, "10642794", "77", title="Spring 2027 SEED")
        body = open(path).read()
        self.assertIn("#### 77 · Christy · 2026-11-09 16:22 (to-do)", body)
        self.assertIn("Pull the catalog from", body, "the to-do body is the ask; it must be in the file")
        self.assertEqual(n, 0, "the opening record is not a comment and is never 'new'")

    def test_message_post_still_opens_the_file(self):
        self._bc({"/messages/88.json": {"id": 88, "created_at": "2026-11-01T10:00:00.000Z",
                                        "creator": {"name": "Mansoor"}, "content": "<p>the v2 post</p>"}})
        reg = {"places": {"88": {"kind": "Message", "project": "1", "session": "v"}}}
        path, _, _ = self.m.sync_transcript(reg, "1", "88", title="Post")
        self.assertIn("(post)\n\nthe v2 post", open(path).read())

    def test_kind_unknown_falls_through_to_the_record_that_answers(self):
        self._bc({"/documents/99.json": {"id": 99, "created_at": "2026-11-01T10:00:00.000Z",
                                         "creator": {"name": "Pamela"}, "content": "<p>spec</p>"}})
        path, _, _ = self.m.sync_transcript({"places": {}}, "1", "99", title="Doc")
        self.assertIn("(document)\n\nspec", open(path).read())


class PersonDrivingTests(unittest.TestCase):
    """Only a person's own words make a session person-driven. The box's open-item reminder
    counted as one: emailers-for sat 7.5 h on an expired Supabase confirm (2026-12-10) because
    the sweep took a 'Reminder (open-item ...)' line for Mansoor and never declined."""

    def setUp(self):
        self.m = load_module(tempfile.mkdtemp())
        self.home = tempfile.mkdtemp(); self.old_home = os.environ.get("HOME")
        os.environ["HOME"] = self.home
        cfg = os.path.join(self.home, ".claude"); os.makedirs(os.path.join(cfg, "sessions"))
        cwd = "/home/x/Code/repo"
        json.dump({"tmux": "s:0", "sessionId": "sid", "pid": os.getpid(), "cwd": cwd},
                  open(os.path.join(cfg, "sessions", "1.json"), "w"))
        proj = os.path.join(cfg, "projects", cwd.replace("/", "-")); os.makedirs(proj)
        self.tx = os.path.join(proj, "sid.jsonl")

    def tearDown(self):
        if self.old_home is None: os.environ.pop("HOME", None)
        else: os.environ["HOME"] = self.old_home

    def said(self, text):
        ts = self.m.time.strftime("%Y-%m-%dT%H:%M:%S.000Z", self.m.time.gmtime())
        with open(self.tx, "a") as f:
            f.write(json.dumps({"type": "user", "timestamp": ts, "message": {"role": "user", "content": text}}) + "\n")

    def test_open_item_reminder_is_not_a_person(self):
        self.said("Reminder (open-item oi-44, due 2026-12-09 15:00 UTC; you set it): Confirm the send. Do it now, "
                  "then `open-item done oi-44 \"<what was delivered>\"` or `open-item park oi-44 \"<why>\"`.")
        self.assertIsNone(self.m.person_driving("s"))

    def test_a_person_still_counts(self):
        self.said("drop the scratch schema when you are done")
        self.assertIsNotNone(self.m.person_driving("s"))


class PlacesLabelTests(unittest.TestCase):
    """`places` said GONE for a sleeping owner, and the daily review repeated it (2026-12-12):
    a session that wakes on the next mention read as an orphaned thread."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.m = load_module(self.tmp)
        m = self.m
        m.load = lambda: {"places": {"1": {"session": "napper", "kind": "Message", "project": "9", "title": "T"},
                                     "2": {"session": "jailed", "kind": "Message", "project": "9", "title": "U"},
                                     "3": {"session": "nobody", "kind": "Message", "project": "9", "title": "V"}},
                          "hooks": {}}
        m.sessions = lambda: {}
        m.claude_names = lambda: ({}, {})
        json.dump({"napper": {"why": "idle 3.0d"}, "jailed": {"quarantine": True}}, open(m.SLEEPING, "w"))

    def run_places(self):
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf): self.m.cmd_places(argparse.Namespace())
        return {l.split()[0]: re.search(r"\[([^\]]*)\]", l).group(1) for l in buf.getvalue().splitlines()}

    def test_asleep_quarantined_and_gone_are_told_apart(self):
        self.assertEqual(self.run_places(), {"1": "ASLEEP", "2": "QUARANTINED", "3": "GONE"})


if __name__ == "__main__":
    unittest.main(verbosity=1)
