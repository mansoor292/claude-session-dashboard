#!/usr/bin/env python3
"""wa-threads places: a sleeping owner reads ASLEEP, not MISSING."""
import json, os, tempfile, types, unittest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin", "wa-threads")


class OwnerState(unittest.TestCase):
    def test_labels(self):
        old = os.environ.get("HOME"); home = tempfile.mkdtemp(); os.environ["HOME"] = home
        try:
            os.makedirs(os.path.join(home, ".claude"))
            json.dump({"s1": {"cwd": "/"}, "s2": {"quarantine": True}}, open(os.path.join(home, ".claude", "sleeping.json"), "w"))
            m = types.ModuleType("wa"); m.__dict__["__name__"] = "wa"
            src = open(SRC).read().split("\na = p.parse_args()")[0]       # the script runs its CLI at the bottom
            exec(compile(src, "wa-threads", "exec"), m.__dict__)
            m.tmux_has = lambda n: n == "s0"
            self.assertEqual([m.owner_state(n) for n in ("s0", "s1", "s2", "s3")], ["alive", "ASLEEP", "QUARANTINED", "GONE"])
        finally:
            os.environ["HOME"] = old


if __name__ == "__main__":
    unittest.main()
