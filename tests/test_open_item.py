#!/usr/bin/env python3
"""open-item reminders: a due item reaches its owner once, through `bc-threads tell` (stubbed
here), and a closed or future item never does.

    python3 tests/test_open_item.py
"""
import json, os, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "bin", "open-item")
FAKE = r'''import json, os, sys
open(os.environ["FAKE_LOG"], "a").write(json.dumps(sys.argv[1:]) + "\n")
sys.exit(1 if os.environ.get("FAKE_FAIL") else 0)
'''


class RemindTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        fake = os.path.join(self.tmp, "fake_tell.py"); open(fake, "w").write(FAKE)
        self.log = os.path.join(self.tmp, "told.jsonl")
        self.env = dict(os.environ, OPEN_ITEMS_FILE=os.path.join(self.tmp, "items.json"),
                        OPEN_ITEM_TELL="%s %s" % (sys.executable, fake), FAKE_LOG=self.log)
        self.env.pop("TMUX", None); self.env.pop("FAKE_FAIL", None)

    def run_(self, *args, fail=False):
        env = dict(self.env, **({"FAKE_FAIL": "1"} if fail else {}))
        return subprocess.run([sys.executable, SRC] + list(args), env=env, capture_output=True, text=True)

    def told(self):
        try: return [json.loads(l) for l in open(self.log)]
        except FileNotFoundError: return []

    def item(self, iid):
        return json.load(open(self.env["OPEN_ITEMS_FILE"]))["items"][iid]

    def test_a_due_item_is_told_to_its_owner_once(self):
        self.run_("add", "re-run the gate", "--session", "s1", "--due", "2020-01-01 13:07")
        self.run_("remind"); self.run_("remind")
        told = self.told()
        self.assertEqual(len(told), 1)
        self.assertEqual(told[0][0], "s1")
        self.assertIn("open-item oi-1", told[0][1]); self.assertIn("re-run the gate", told[0][1])
        self.assertTrue(self.item("oi-1").get("reminded_at"))

    def test_a_future_item_waits(self):
        self.run_("add", "later", "--session", "s1", "--due", "2099-01-01 00:00")
        self.run_("remind")
        self.assertEqual(self.told(), [])

    def test_an_item_closed_before_its_time_is_never_reminded(self):
        self.run_("add", "done early", "--session", "s1", "--due", "2020-01-01")
        self.run_("done", "oi-1", "reported on the thread")
        self.run_("remind")
        self.assertEqual(self.told(), [])

    def test_an_undeliverable_reminder_goes_to_dashboard_after_three_tries(self):
        self.run_("add", "wake me", "--session", "asleep1", "--due", "2020-01-01")
        for _ in range(4): self.run_("remind", fail=True)
        targets = [t[0] for t in self.told()]
        self.assertEqual(targets, ["asleep1", "asleep1", "asleep1", "_dashboard"])
        self.assertTrue(self.item("oi-1").get("remind_failed"))

    def test_setting_a_new_due_time_rearms_the_reminder(self):
        self.run_("add", "again", "--session", "s1", "--due", "2020-01-01")
        self.run_("remind")
        self.run_("due", "oi-1", "2020-01-02 09:00")
        self.assertFalse(self.item("oi-1").get("reminded_at"))
        self.run_("remind")
        self.assertEqual(len(self.told()), 2)

    def test_an_unreadable_time_is_refused(self):
        r = self.run_("add", "x", "--session", "s1", "--due", "next tuesday")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(self.env["OPEN_ITEMS_FILE"]))


if __name__ == "__main__":
    unittest.main(verbosity=1)
