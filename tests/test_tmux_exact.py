#!/usr/bin/env python3
"""A session name must match exactly: `tmux -t foo` resolves to `foo-bar` by prefix when `foo`
is asleep, and a WhatsApp line meant for one was typed into the other (2026-12-16)."""
import os, shutil, subprocess, tempfile, types, unittest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin", "wa-threads")
SOCK = "tmux-exact-test-%d" % os.getpid()


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class ExactTarget(unittest.TestCase):
    def setUp(self):
        old = os.environ.get("HOME"); self.addCleanup(lambda: os.environ.__setitem__("HOME", old))
        os.environ["HOME"] = tempfile.mkdtemp(); os.makedirs(os.path.join(os.environ["HOME"], ".claude"))
        m = types.ModuleType("wa"); m.__dict__["__name__"] = "wa"
        exec(compile(open(SRC).read().split("\na = p.parse_args()")[0], "wa-threads", "exec"), m.__dict__)
        m.socket_for = lambda s: SOCK
        self.m = m
        subprocess.run(["tmux", "-L", SOCK, "new-session", "-d", "-s", "gull-career", "cat"], check=True)
        self.addCleanup(lambda: subprocess.run(["tmux", "-L", SOCK, "kill-server"], capture_output=True))

    def pane(self):
        return subprocess.run(["tmux", "-L", SOCK, "capture-pane", "-p", "-t", "=gull-career:"],
                              capture_output=True, text=True).stdout

    def test_an_absent_session_is_not_found_through_a_longer_name(self):
        self.assertTrue(self.m.tmux_has("gull-career"))
        self.assertFalse(self.m.tmux_has("gull"))

    def test_a_line_for_an_absent_session_is_not_typed_into_its_namesake(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.m.deliver("gull", "meant for gull only")
        self.assertNotIn("meant for gull only", self.pane())


if __name__ == "__main__":
    unittest.main()
