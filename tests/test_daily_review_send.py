#!/usr/bin/env python3
"""daily-review's outbound-mail line, against the real SendGrid numbers of the 9 Dec 2026
drip outage (281 sent against ~13,300 a day). SendGrid is stubbed; nothing leaves the box."""
import datetime, json, os, tempfile, types, unittest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin", "daily-review")
DAYS = {"2026-12-02": 0, "2026-12-03": 0, "2026-12-04": 0, "2026-12-05": 943, "2026-12-06": 4414,
        "2026-12-07": 13334, "2026-12-08": 13273, "2026-12-09": 281, "2026-12-10": 13360}


def load(home):
    os.environ["HOME"] = home
    m = types.ModuleType("dr"); m.__dict__["__name__"] = "dr"
    exec(compile(open(SRC).read(), "daily-review", "exec"), m.__dict__)
    def stats(start, end):
        a, b = datetime.date.fromisoformat(start), datetime.date.fromisoformat(end)
        return {(a + datetime.timedelta(days=i)).isoformat(): DAYS.get((a + datetime.timedelta(days=i)).isoformat(), 0)
                for i in range((b - a).days + 1)}
    m.sendgrid_stats = stats
    return m


class SendCheck(unittest.TestCase):
    def setUp(self):
        self.old = os.environ.get("HOME"); self.home = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.home, ".claude"))
        json.dump({"send_watch_owner": "drip-owner"}, open(os.path.join(self.home, ".claude/owner.json"), "w"))
        self.m = load(self.home)

    def tearDown(self):
        os.environ["HOME"] = self.old

    def test_outage_day_is_flagged_with_its_owner(self):
        low, line = self.m.send_check(datetime.date(2026, 12, 9))
        self.assertTrue(low); self.assertIn("281", line); self.assertIn("drip-owner", line)

    def test_normal_day_is_not(self):
        low, line = self.m.send_check(datetime.date(2026, 12, 10))
        self.assertFalse(low); self.assertIn("13,360", line)

    def test_before_a_daily_send_exists_nothing_is_flagged(self):
        self.assertFalse(self.m.send_check(datetime.date(2026, 12, 5))[0])

    def test_unreadable_stats_say_so_and_never_flag(self):
        self.m.sendgrid_stats = lambda a, b: "SendGrid stats HTTP 401"
        low, line = self.m.send_check(datetime.date(2026, 12, 9))
        self.assertFalse(low); self.assertIn("could not check", line)


if __name__ == "__main__":
    unittest.main(verbosity=1)
