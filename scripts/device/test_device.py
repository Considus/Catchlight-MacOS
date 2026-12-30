#!/usr/bin/env python3
"""Tests for the pure parts of device.py: log text, crash filtering, reading a bundle.

    python3 scripts/device/test_device.py

Building, installing and quitting the app are proved by running the commands.
"""

import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import device  # noqa: E402


class DiagnosticsText(unittest.TestCase):
    def setUp(self):
        self._tz = os.environ.get("TZ")
        os.environ["TZ"] = "UTC"
        time.tzset()

    def tearDown(self):
        if self._tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._tz
        time.tzset()

    def test_reference_date_and_order(self):
        # 0 s is 2001-01-01 00:00:00 UTC (Foundation's reference date);
        # 812678400 s later is 2026-10-03 00:00:00 UTC.
        entries = [{"timestamp": 812678400, "category": "sync", "message": "pass complete"},
                   {"timestamp": 0, "category": "storage", "message": "[CCIOS-101] first"}]
        self.assertEqual(device.diagnostics_text(entries),
                         "2001-01-01 00:00:00  [storage]  [CCIOS-101] first\n"
                         "2026-10-03 00:00:00  [sync]  pass complete\n")

    def test_a_bad_entry_is_shown_raw_and_sorted_last(self):
        text = device.diagnostics_text([{"category": "storage"},
                                        {"timestamp": 0, "category": "storage", "message": "ok"}])
        self.assertEqual(text, '2001-01-01 00:00:00  [storage]  ok\n'
                               '(malformed entry) {"category": "storage"}\n')


class SigningSession(unittest.TestCase):
    """A background service's session can't sign, so install says so before it builds."""

    def setUp(self):
        self.calls = []
        self._run = device.run

    def tearDown(self):
        device.run = self._run

    def session(self, name, code=0):
        def fake(cmd, *a, **k):
            self.calls.append(cmd)
            return code, name + "\n"
        device.run = fake

    def test_the_system_session_is_refused(self):
        self.session("System")
        with self.assertRaisesRegex(device.Failure, "Terminal"):
            device.check_can_sign()

    def test_the_refusal_gives_the_line_to_paste(self):
        self.session("System")
        with self.assertRaises(device.Failure) as caught:
            device.check_can_sign()
        self.assertIn("refs/heads/main", str(caught.exception))
        self.assertNotIn("same command", str(caught.exception))

    def test_a_lookup_that_cannot_run_does_not_block(self):
        def fake(cmd, *a, **k):
            raise device.Failure("launchctl managername did not finish within 120s")
        device.run = fake
        device.check_can_sign()

    def test_the_login_session_passes(self):
        self.session("Aqua")
        device.check_can_sign()

    def test_an_unanswered_lookup_does_not_block(self):
        self.session("", code=1)
        device.check_can_sign()

    def test_install_stops_before_anything_else(self):
        self.session("System")
        self.assertEqual(device.main(["install"]), 1)
        self.assertEqual(self.calls, [["launchctl", "managername"]])


class CrashFilter(unittest.TestCase):
    def test_keeps_only_catchlight_reports(self):
        paths = ["Catchlight-2026-10-03-202322.ips", "Retired/Catchlight-2026-09-01-080000.ips",
                 "com.apple.WebKit.WebContent-2026-10-03-202330.ips", "NotCatchlight-2026.ips",
                 "Catchlight-2026-10-03.diag"]
        self.assertEqual(device.catchlight_crashes(paths),
                         ["Catchlight-2026-10-03-202322.ips", "Retired/Catchlight-2026-09-01-080000.ips"])


class OnMain(unittest.TestCase):
    """install builds only a commit that is on origin/main, unless Mark has approved it."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.repo = os.path.realpath(tmp.name)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")

        def git(*a):
            return subprocess.run(["git", "-C", cls.repo, *a], capture_output=True, text=True,
                                  check=True, env=env).stdout.strip()

        def commit(name):
            git("commit", "-q", "--allow-empty", "-m", name)
            return git("rev-parse", "HEAD")
        git("init", "-q", "-b", "main")
        cls.older = commit("older")
        git("checkout", "-q", "-b", "pull-request")
        cls.in_between = commit("in between")
        git("checkout", "-q", "main")
        git("merge", "-q", "--no-ff", "-m", "tip", "pull-request")
        cls.tip = git("rev-parse", "HEAD")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        cls.unmerged = commit("unmerged")
        # A local branch with the remote's name must not count as main.
        git("update-ref", "refs/heads/origin/main", "HEAD")
        # Nor may a tag named like the tip's short SHA stand in for the tip.
        git("tag", git("rev-parse", "--short", cls.tip), cls.unmerged)

    def args(self, approved=False):
        return type("Args", (), {"ref": "x", "device": None, "dest": "/nonexistent/Catchlight.app",
                                 "not_on_main_approved": approved, "allow_downgrade": False,
                                 "data_change_approved": False, "launch": False})()

    def test_commits_on_main_pass(self):
        device.check_on_main(self.repo, self.older, self.args())
        device.check_on_main(self.repo, self.tip, self.args())

    def test_an_unmerged_commit_is_refused(self):
        with self.assertRaisesRegex(device.Failure, "--not-on-main-approved"):
            device.check_on_main(self.repo, self.unmerged, self.args())

    def test_a_merged_pull_requests_in_between_commit_is_refused(self):
        with self.assertRaisesRegex(device.Failure, "--not-on-main-approved"):
            device.check_on_main(self.repo, self.in_between, self.args())

    def test_marks_approval_lets_it_through(self):
        device.check_on_main(self.repo, self.unmerged, self.args(approved=True))

    def test_a_missing_main_is_refused(self):
        with tempfile.TemporaryDirectory() as empty:
            subprocess.run(["git", "init", "-q", empty], check=True)
            with self.assertRaises(device.Failure):
                device.check_on_main(empty, self.tip, self.args())

    def test_install_refuses_before_it_builds(self):
        calls = []

        def fake(cmd, *a, check=True, **k):
            calls.append(cmd)
            code, out = (1, "") if "rev-list" in cmd else (0, self.unmerged)
            return code, out
        saved = {n: getattr(device, n) for n in ("run", "repo_root")}
        device.run = fake
        device.repo_root = lambda: self.repo
        try:
            with self.assertRaisesRegex(device.Failure, "--not-on-main-approved"):
                device.install_locked(self.args())
        finally:
            for name, value in saved.items():
                setattr(device, name, value)
        self.assertEqual([c for c in calls if "worktree" in c or c[0] != "git"], [])

    def test_install_builds_the_full_sha_it_checked(self):
        built = []
        real = device.run

        def fake(cmd, *a, **k):
            if "worktree" in cmd and "add" in cmd:
                built.append(cmd[-1])
                raise device.Failure("stop before the build")
            return real(["true"] if "fetch" in cmd else cmd, *a, **k)
        stubs = {"run": fake, "repo_root": lambda: self.repo, "BUILD_ROOT": None}
        args = self.args()
        args.ref = self.tip
        with tempfile.TemporaryDirectory() as tmp:
            saved = {n: getattr(device, n) for n in stubs}
            for name, value in dict(stubs, BUILD_ROOT=tmp).items():
                setattr(device, name, value)
            try:
                with self.assertRaisesRegex(device.Failure, "stop before the build"):
                    device.install_locked(args)
            finally:
                for name, value in saved.items():
                    setattr(device, name, value)
        self.assertEqual(built, [self.tip])


class PipedIntoPython(unittest.TestCase):
    """The line Mark pastes pipes main's script into python3, so no checkout is trusted."""

    def test_it_uses_a_fresh_clone_and_deletes_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = os.path.realpath(tmp)
            remote, here = os.path.join(tmp, "remote"), os.path.join(tmp, "here")
            os.mkdir(here)
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
            for cmd in (["init", "-q", "-b", "main", remote],
                        ["-C", remote, "commit", "-q", "--allow-empty", "-m", "merged"],
                        ["-C", remote, "update-ref", "refs/pull/7/head", "HEAD"]):
                subprocess.run(["git", *cmd], check=True, env=env)
            # Files planted in the current folder must not be used in place of the real ones.
            for name in ("argparse.py", "<stdin>"):
                with open(os.path.join(here, name), "w") as f:
                    f.write("raise SystemExit('ran a planted file')\n")
            with open(device.__file__) as f:
                source = f.read().split('if __name__ == "__main__":')[0]
            # A hook from the global git settings must not run in the clone.
            hooks, marker = os.path.join(tmp, "hooks"), os.path.join(tmp, "hook-ran")
            os.mkdir(hooks)
            with open(os.path.join(hooks, "post-checkout"), "w") as f:
                f.write(f"#!/bin/sh\ntouch '{marker}'\n")
            os.chmod(os.path.join(hooks, "post-checkout"), 0o755)
            with open(os.path.join(tmp, "gitconfig"), "w") as f:
                f.write(f"[core]\n\thooksPath = {hooks}\n")
            source += (f"REPO_URL = {remote!r}\nBUILD_ROOT = {os.path.join(tmp, 'build')!r}\n"
                       "root = repo_root()\n"
                       "refs = subprocess.run(['git', '-C', root, 'for-each-ref', '--format=%(refname)'],\n"
                       "                      capture_output=True, text=True, check=True).stdout.split()\n"
                       "run(['git', '-C', root, 'worktree', 'add', '--detach', root + '/wt', 'origin/main'], 60)\n"
                       "print(json.dumps([root, refs]))\n")
            proc = subprocess.run([sys.executable, "-I", "-"], input=source, cwd=here,
                                  capture_output=True, text=True,
                                  env=dict(os.environ, GIT_CONFIG_GLOBAL=os.path.join(tmp, "gitconfig")))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            root, refs = json.loads(proc.stdout.splitlines()[-1])
            self.assertEqual(os.path.dirname(root), os.path.join(tmp, "build"))
            self.assertIn("refs/remotes/origin/main", refs)
            self.assertIn("refs/remotes/pull/7", refs)
            self.assertFalse(os.path.exists(root))
            self.assertFalse(os.path.exists(marker))


class BundleBuild(unittest.TestCase):
    def test_reads_version_and_stamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = os.path.join(tmp, "Catchlight.app")
            os.makedirs(os.path.join(app, "Contents"))
            with open(os.path.join(app, "Contents", "Info.plist"), "wb") as f:
                plistlib.dump({"CFBundleShortVersionString": "0.1.0", "CFBundleVersion": "3b5246e"}, f)
            self.assertEqual(device.bundle_build(app), ("0.1.0", "3b5246e"))

    def test_missing_bundle_is_none(self):
        self.assertIsNone(device.bundle_build("/nonexistent/Catchlight.app"))


def fake_app(path, stamp):
    os.makedirs(os.path.join(path, "Contents"))
    with open(os.path.join(path, "Contents", "Info.plist"), "wb") as f:
        plistlib.dump({"CFBundleShortVersionString": "0.1.0", "CFBundleVersion": stamp}, f)


class SwapIn(unittest.TestCase):
    """The previous copy survives a failed or interrupted install."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dest = os.path.join(self.tmp.name, "Applications", "Catchlight.app")
        self.built = os.path.join(self.tmp.name, "built", "Catchlight.app")
        fake_app(self.dest, "aaaaaaa")
        self._running, device.app_running = device.app_running, lambda: False

    def tearDown(self):
        device.app_running = self._running
        self.tmp.cleanup()

    def test_good_build_replaces_the_copy(self):
        fake_app(self.built, "bbbbbbb")
        device.swap_in(self.built, self.dest, "bbbbbbb")
        self.assertEqual(device.bundle_build(self.dest), ("0.1.0", "bbbbbbb"))
        self.assertFalse(os.path.exists(self.dest + ".previous"))

    def test_a_short_stamp_matches_the_full_sha_but_a_dirty_one_does_not(self):
        fake_app(self.built, "bbbbbbb")
        device.swap_in(self.built, self.dest, "b" * 40)
        self.assertEqual(device.bundle_build(self.dest), ("0.1.0", "bbbbbbb"))
        fake_app(self.built + "2", "bbbbbbb+dirty")
        with self.assertRaises(device.Failure):
            device.swap_in(self.built + "2", self.dest, "b" * 40)

    def test_wrong_stamp_puts_the_previous_copy_back(self):
        fake_app(self.built, "ccccccc")
        with self.assertRaises(device.Failure):
            device.swap_in(self.built, self.dest, "bbbbbbb")
        self.assertEqual(device.bundle_build(self.dest), ("0.1.0", "aaaaaaa"))

    def test_interrupt_mid_copy_puts_the_previous_copy_back(self):
        fake_app(self.built, "bbbbbbb")
        real_run = device.run

        def interrupted(cmd, *a, **k):
            if cmd[0] == "ditto":
                raise KeyboardInterrupt
            return real_run(cmd, *a, **k)
        device.run = interrupted
        try:
            with self.assertRaises(KeyboardInterrupt):
                device.swap_in(self.built, self.dest, "bbbbbbb")
        finally:
            device.run = real_run
        self.assertEqual(device.bundle_build(self.dest), ("0.1.0", "aaaaaaa"))

    def test_a_copy_stranded_at_previous_is_recovered_not_deleted(self):
        os.rename(self.dest, self.dest + ".previous")
        fake_app(self.built, "ccccccc")
        with self.assertRaises(device.Failure):
            device.swap_in(self.built, self.dest, "bbbbbbb")
        self.assertEqual(device.bundle_build(self.dest), ("0.1.0", "aaaaaaa"))


class AgainstTheInstalled(unittest.TestCase):
    """check_against_installed on a throwaway repo: A is the older commit, B the newer."""
    @classmethod
    def setUpClass(cls):
        cls.repo = tempfile.mkdtemp()
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")

        def git(*a):
            return subprocess.run(["git", "-C", cls.repo, *a], capture_output=True, text=True, check=True, env=env).stdout.strip()
        git("init", "-q", "-b", "main")
        for name in ("a", "b"):
            open(os.path.join(cls.repo, name + ".txt"), "w").write(name)
            git("add", "-A")
            git("commit", "-q", "-m", name)
            setattr(cls, name, git("rev-parse", "HEAD"))
        # A tag named like B's short SHA, on a commit unrelated to either.
        orphan = git("commit-tree", "-m", "orphan", git("rev-parse", "HEAD^{tree}"))
        git("tag", cls.b[:7], orphan)

    def test_a_stamp_names_its_commit_and_a_shorter_one_names_none(self):
        self.assertEqual(device.stamp_commit(self.repo, self.b[:7]), self.b)
        self.assertIsNone(device.stamp_commit(self.repo, self.b[:6]))

    def check(self, stamp, sha, **kw):
        device.check_against_installed(self.repo, ("1.0", stamp), sha, **kw)

    def test_an_older_build_than_the_installed_one_is_refused(self):
        with self.assertRaises(device.Failure) as caught:
            self.check(self.b[:7], self.a)
        self.assertIn("downgrade", str(caught.exception))

    def test_the_flag_the_same_build_and_a_newer_one_pass(self):
        self.check(self.b, self.a, allow_downgrade=True)
        self.check(self.b, self.b)
        self.check(self.a, self.b)

    def test_a_dirty_stamp_is_compared_by_its_commit(self):
        with self.assertRaises(device.Failure):
            self.check(self.b + "+dirty", self.a)
        self.check(self.a + "+dirty", self.b)

    def test_an_unknown_commit_needs_marks_approval(self):
        for stamp in ("deadbee", "deadbee+dirty"):
            with self.assertRaisesRegex(device.Failure, "--allow-downgrade"):
                self.check(stamp, self.a)
            self.check(stamp, self.a, allow_downgrade=True)

    def test_a_pre_stamp_or_missing_build_installs_fresh(self):
        self.check("1", self.a)
        device.check_against_installed(self.repo, None, self.a)


if __name__ == "__main__":
    unittest.main(verbosity=2)
