#!/usr/bin/env python3
"""Build Catchlight for Mac into the copy Mark runs, and read its diagnostics.

    python3 scripts/device/device.py status
    python3 scripts/device/device.py install [--ref origin/main] [--launch]
    python3 scripts/device/device.py logs [--crashes] [--out DIR]

The Mac is its own test device, so nothing goes over a cable. Mark runs the copy in
~/Applications/Catchlight.app.

`install` builds a clean Debug copy of one git ref in a throwaway worktree (the
shared checkout is never touched), quits the running app, swaps the new build into
~/Applications, and fails unless the installed copy reports the commit that was
built. The previous copy is kept until the new one checks out, then deleted; on a
failure it is put back.

`install` refuses a commit that is not on origin/main. The line for Mark to paste into
Terminal runs main's copy of this script, from any folder, against a fresh clone:

    curl -fsSL https://raw.githubusercontent.com/Considus/Catchlight-MacOS/refs/heads/main/scripts/device/device.py | python3 -I - install --ref <full commit SHA>

`logs` reads the diagnostics log from the app's sandbox container and writes it as
the same readable text the iPhone app's Export produces. `--crashes` adds
Catchlight's crash reports from ~/Library/Logs/DiagnosticReports.

Needs Xcode 26+ and xcodegen. Standard library only. Every build and git call has a
hard deadline, and each leg prints its exit code.
"""

import argparse
import atexit
import datetime as dt
import fcntl
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

BUNDLE_ID = "com.considus.catchlight.mac"
SCHEME = "Catchlight"
REPO_URL = "https://github.com/Considus/Catchlight-MacOS.git"
APP_DEST = os.path.expanduser("~/Applications/Catchlight.app")
# CatchlightCore's DiagnosticsLog writes to Application Support inside the sandbox.
DIAG_PATH = os.path.expanduser(
    f"~/Library/Containers/{BUNDLE_ID}/Data/Library/Application Support/catchlight-diagnostics.json")
CRASH_DIR = os.path.expanduser("~/Library/Logs/DiagnosticReports")
BUILD_ROOT = os.path.expanduser("~/CatchlightBuild")
# Foundation's JSONEncoder writes a Date as seconds since this reference date.
APPLE_EPOCH = dt.datetime(2001, 1, 1, tzinfo=dt.timezone.utc)

# Deadlines, in seconds. A clean universal Debug build with its packages takes
# several minutes; quitting the app waits for it to save.
BUILD_TIMEOUT = 1800
GIT_TIMEOUT = 120
CLONE_TIMEOUT = 600
XCODEGEN_TIMEOUT = 120
QUIT_TIMEOUT = 30


class Failure(Exception):
    """A step that failed, with a message that says what to do about it."""


def run(cmd, timeout, cwd=None, label=None, check=True):
    """Run a command, print its exit code, and return (code, stdout). Raise on failure."""
    name = label or os.path.basename(cmd[0])
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise Failure(f"{cmd[0]} is not installed or not on PATH")
    except subprocess.TimeoutExpired:
        print(f"[{name}] exit=timeout after {timeout}s")
        raise Failure(f"{name} did not finish within {timeout}s")
    print(f"[{name}] exit={proc.returncode}")
    if check and proc.returncode != 0:
        # xcodebuild writes compile errors to stdout, so show the end of both streams.
        tail = []
        for stream in (proc.stdout, proc.stderr):
            lines = (stream or "").strip().splitlines()[-15:]
            if lines:
                tail.append("\n".join(lines))
        raise Failure(f"{name} failed (exit {proc.returncode}):\n" + "\n---\n".join(tail))
    return proc.returncode, proc.stdout


# ---- pure helpers (unit-tested in test_device.py) -------------------------

def entry_line(entry):
    """One diagnostics entry as the iPhone app's Export writes it, in local time.

    A malformed entry is shown as raw JSON rather than stopping the whole log.
    """
    try:
        when = (APPLE_EPOCH + dt.timedelta(seconds=float(entry["timestamp"]))).astimezone()
        return f"{when:%Y-%m-%d %H:%M:%S}  [{entry['category']}]  {entry['message']}"
    except (KeyError, TypeError, ValueError):
        return f"(malformed entry) {json.dumps(entry)}"


def _sort_key(entry):
    try:
        return float(entry["timestamp"])
    except (KeyError, TypeError, ValueError):
        return float("inf")


def diagnostics_text(entries):
    """The whole log as text, oldest first."""
    ordered = sorted(entries, key=_sort_key)
    return "\n".join(entry_line(e) for e in ordered) + ("\n" if ordered else "")


CRASH_NAME = re.compile(r"(^|[_-])catchlight", re.IGNORECASE)


def catchlight_crashes(paths):
    """The crash reports (relative paths) that belong to the app.

    A report is named after its process, sometimes with a prefix such as
    ExcUserFault_, and older ones sit in a Retired/ subfolder.
    """
    return sorted(p for p in paths
                  if p.endswith(".ips") and CRASH_NAME.search(os.path.basename(p)))


def bundle_build(app_path):
    """(short version, build stamp) from an app bundle's Info.plist, or None if absent."""
    plist = os.path.join(app_path, "Contents", "Info.plist")
    if not os.path.isfile(plist):
        return None
    with open(plist, "rb") as f:
        info = plistlib.load(f)
    return info.get("CFBundleShortVersionString"), info.get("CFBundleVersion")


def same_build(stamp, sha):
    """True when a build stamp and a SHA name the same commit.

    A stamp is an abbreviation, and git lengthens one when a shorter form stops being
    unique, so compare by prefix rather than as strings. A "+dirty" stamp never matches.
    """
    if not stamp or not sha or "+" in stamp:
        return False
    a, b = stamp.lower(), sha.lower()
    return min(len(a), len(b)) >= 7 and (a.startswith(b) or b.startswith(a))


# ---- commands -------------------------------------------------------------

def stamp_commit(root, stamp):
    """The full SHA of the one commit a build stamp names, or None.

    A stamp is a short SHA. This looks it up among commits only, so a tag or branch
    with the same name can't stand in for it. Anything shorter than git's 7 characters,
    such as the "1" of a build from before stamps, names no commit.
    """
    if not re.fullmatch(r"[0-9a-f]{7,40}", stamp):
        return None
    found = run(["git", "-C", root, "rev-parse", f"--disambiguate={stamp}"], GIT_TIMEOUT,
                label="git find stamp", check=False)[1].split()
    commits = [o for o in found
               if run(["git", "-C", root, "cat-file", "-t", o], GIT_TIMEOUT,
                      label="git cat-file", check=False)[1].strip() == "commit"]
    return commits[0] if len(commits) == 1 else None


def check_against_installed(root, installed, sha, allow_downgrade=False):
    """Refuse installing a build older than the one Mark runs: an older build may not read what a
    newer one wrote, and his real notes are on this Mac.

    `installed` is the (version, stamp) of the copy at the destination, or None. The stamp is the
    commit it was built from. A "+dirty" stamp is compared by its commit. A "1" stamp is a build from
    before stamps existed, so a fresh build goes in. A commit GitHub does not have could be newer
    than this one, so that needs Mark's approval.
    """
    if not installed or not installed[1]:
        return
    shown = installed[1]
    if shown == "1":
        print(f"the installed build is stamped {shown!r} (from before build stamps): installing fresh")
        return
    stamp = shown[:-len("+dirty")] if shown.endswith("+dirty") else shown
    commit = stamp_commit(root, stamp)
    if commit is None:
        if not allow_downgrade:
            raise Failure(f"the installed build ({shown}) is not a commit this repo knows, so whether this "
                          "install is a downgrade onto Mark's real notes cannot be checked. "
                          "Ask Mark, then run again with --allow-downgrade.")
        print(f"[approved] the installed build {shown!r} cannot be compared; Mark approved the install")
        return
    older = commit != sha and run(["git", "-C", root, "merge-base", "--is-ancestor", sha, commit],
                                  GIT_TIMEOUT, label="git merge-base", check=False)[0] == 0
    if older and not allow_downgrade:
        raise Failure(f"{sha} is older than the installed {shown}: installing it is a downgrade onto "
                      "Mark's real notes, and an older build may not read what a newer one wrote. "
                      "Ask Mark, then run again with --allow-downgrade.")


def fresh_clone():
    """A new clone from GitHub, deleted when the script ends.

    A checkout on this Mac can hold its own settings or hooks that git would run. This
    one starts with neither, and turns off hooks set in Mark's global git settings (the
    rest of those settings still apply). Pull request heads come too, so the installed
    build's commit is known even when its branch was squash-merged and deleted.
    """
    os.makedirs(BUILD_ROOT, exist_ok=True)
    folder = tempfile.mkdtemp(prefix="repo-", dir=BUILD_ROOT)
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    run(["git", "clone", "--quiet", "--no-checkout", "--config", "core.hooksPath=/dev/null",
         "--config", "remote.origin.fetch=+refs/pull/*/head:refs/remotes/pull/*", REPO_URL, folder],
        CLONE_TIMEOUT, cwd=folder, label="git clone")
    return folder


def repo_root():
    """The checkout this script is in, or a fresh clone when it was piped into python3."""
    # Python names a piped script "<stdin>".
    if globals().get("__file__", "<stdin>") == "<stdin>":
        return fresh_clone()
    here = os.path.dirname(os.path.abspath(__file__))
    return run(["git", "-C", here, "rev-parse", "--show-toplevel"], GIT_TIMEOUT,
               label="git toplevel")[1].strip()


def app_running():
    code, out = run(["osascript", "-e", f'application id "{BUNDLE_ID}" is running'],
                    QUIT_TIMEOUT, label="osascript is-running")
    return out.strip() == "true"


def cmd_status(args):
    build = bundle_build(args.dest)
    root = repo_root()
    run(["git", "-C", root, "fetch", "--quiet", "origin", "main"], GIT_TIMEOUT, label="git fetch")
    main = run(["git", "-C", root, "rev-parse", "--short", "origin/main"], GIT_TIMEOUT,
               label="git rev-parse")[1].strip()
    if build is None:
        print(f"Catchlight is not installed at {args.dest}.")
        return 1
    version, stamp = build
    print(f"installed: {version} ({stamp}) at {args.dest}  ·  origin/main: {main}")
    if stamp == main:
        print("The Mac has the latest main.")
        return 0
    code, out = run(["git", "-C", root, "rev-list", "--count", f"{stamp}..origin/main"],
                    GIT_TIMEOUT, label="git rev-list", check=False)
    if code == 0 and out.strip() == "0":
        print("The installed copy has everything on origin/main: it is a branch build ahead of it.")
    elif code == 0:
        print(f"The installed copy is {out.strip()} commits behind origin/main.")
    else:
        print(f"The installed build stamp {stamp!r} is not a commit this repo knows "
              "(a build from before the stamp existed, or a dirty one): install a fresh one.")
    return 0


def check_can_sign():
    """Stop before the long build in a session that can't sign it.

    A background service runs in the System session, which can't reach the signing
    certificate or the Apple account, so xcodebuild only fails at the end. This asks
    launchd for the session's name and reads nothing about keys or certificates.
    """
    try:
        code, out = run(["launchctl", "managername"], GIT_TIMEOUT, label="launchctl managername",
                        check=False)
    except Failure:
        return  # no answer: let the install carry on
    if code == 0 and out.strip() == "System":
        raise Failure("this session can't sign apps: it belongs to a background service (such as "
                      "the Hermes gateway), not to the person logged in to the Mac. Nothing was "
                      "built or installed. Mark can paste this into Terminal, from any folder: "
                      "curl -fsSL https://raw.githubusercontent.com/Considus/Catchlight-MacOS/"
                      "refs/heads/main/scripts/device/device.py | python3 -I - install "
                      "--ref <full commit SHA>")


def cmd_install(args):
    check_can_sign()
    os.makedirs(BUILD_ROOT, exist_ok=True)
    # One install at a time: sessions run side by side.
    lock = open(os.path.join(BUILD_ROOT, "mac-install.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Failure("another Mac install is running; wait for it to finish and run this again")
    try:
        return install_locked(args)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def check_on_main(root, sha, args):
    """Refuse a commit that is not on GitHub's main, unless Mark has agreed to that build.

    A build runs the commit's own build scripts inside Mark's login, so an unmerged
    commit would run there before its review. The caller has just fetched origin, and
    passes the full SHA. Only main's own line counts: a merge commit also brings in the
    pull request's in-between commits, which main never stood at.
    """
    # The full ref name, so a local branch or a tag called "origin/main" can't stand in for it.
    code, on_main = run(["git", "-C", root, "rev-list", "--first-parent", "refs/remotes/origin/main"],
                        GIT_TIMEOUT, label="git on main", check=False)
    if code == 0 and sha in on_main.split():
        return
    if not args.not_on_main_approved:
        raise Failure(f"{sha} is not one of origin/main's own commits, so that exact code was "
                      "never on main. Nothing was built. "
                      "Ask Mark, then run again with --not-on-main-approved.")
    print(f"[approved] {sha} is not on origin/main; Mark approved the install")


def install_locked(args):
    root = repo_root()
    run(["git", "-C", root, "fetch", "--quiet", "origin"], GIT_TIMEOUT, label="git fetch")
    # ^{commit} so an annotated tag resolves to the commit the stamp script will see. The full
    # SHA, for every check and the build: a tag named like a short one would be used instead.
    sha = run(["git", "-C", root, "rev-parse", "--verify", "--end-of-options",
               f"{args.ref}^{{commit}}"], GIT_TIMEOUT,
              label="git rev-parse")[1].strip()
    check_on_main(root, sha, args)
    check_against_installed(root, bundle_build(args.dest), sha, args.allow_downgrade)
    print(f"building {args.ref} at {sha}")

    run(["git", "-C", root, "worktree", "prune"], GIT_TIMEOUT, label="git worktree prune")
    work = tempfile.mkdtemp(prefix=f"mac-{sha[:9]}-", dir=BUILD_ROOT)
    src = os.path.join(work, "src")
    derived = os.path.join(work, "dd")  # fresh derived data, so the stamp applies
    try:
        run(["git", "-C", root, "worktree", "add", "--detach", src, sha], GIT_TIMEOUT,
            label="git worktree add")
        run(["xcodegen", "generate"], XCODEGEN_TIMEOUT, cwd=src, label="xcodegen")
        # The stamp adds "+dirty" when the tree has changes, and xcodegen rewrites
        # tracked plists: stop here, with the reason, rather than fail the stamp
        # check after a full build.
        changed = run(["git", "-C", src, "status", "--porcelain"], GIT_TIMEOUT, label="git status")[1]
        if changed.strip():
            raise Failure("xcodegen changed tracked files, so the build would be stamped "
                          "+dirty; commit the regenerated files on the branch first:\n" + changed.strip())
        run(["xcodebuild", "-scheme", SCHEME, "-configuration", "Debug",
             "-derivedDataPath", derived, "-allowProvisioningUpdates", "ONLY_ACTIVE_ARCH=NO",
             "build"], BUILD_TIMEOUT, cwd=src, label="xcodebuild")
        built = os.path.join(derived, "Build", "Products", "Debug", "Catchlight.app")
        if bundle_build(built) is None:
            raise Failure(f"the build reported success but {built} is missing")
        swap_in(built, args.dest, sha)
    finally:
        cleanup_worktree(root, src, work)

    print(f"Build {sha} ({args.ref}) is installed at {args.dest}.")
    if args.launch:
        run(["open", args.dest], QUIT_TIMEOUT, label="open")
        print("Opened the new build.")
    return 0


def swap_in(built, dest, sha):
    """Quit the app, replace dest with built, check the stamp, roll back on any failure."""
    backup = dest + ".previous"
    # A .previous with no app beside it is a working copy an interrupted run left
    # behind: put it back before anything else, never delete it.
    if os.path.exists(backup) and not os.path.exists(dest):
        os.rename(backup, dest)
        print("[recover] put back the copy an interrupted install left at .previous")
    if app_running():
        run(["osascript", "-e", f'tell application id "{BUNDLE_ID}" to quit'],
            QUIT_TIMEOUT, label="osascript quit")
        # osascript returns once the app accepts the quit, before the process has
        # exited (it saves and tears down its web view first), so wait for it.
        deadline = time.monotonic() + QUIT_TIMEOUT
        while app_running():
            if time.monotonic() > deadline:
                raise Failure("Catchlight did not quit within "
                              f"{QUIT_TIMEOUT}s (an unsaved prompt?): close it and run this again")
            time.sleep(1)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    had_previous = os.path.exists(dest)
    if had_previous:
        shutil.rmtree(backup, ignore_errors=True)
        os.rename(dest, backup)
    committed = False
    try:
        run(["ditto", built, dest], GIT_TIMEOUT, label="ditto")
        build = bundle_build(dest)
        if build is None or not same_build(build[1], sha):
            raise Failure(f"the installed copy reports build {build[1] if build else 'none'}, "
                          f"not {sha}")
        committed = True
    finally:
        # Runs on Ctrl-C and on any exception too, so Mark always keeps a working copy.
        if not committed:
            shutil.rmtree(dest, ignore_errors=True)
            if had_previous:
                os.rename(backup, dest)
                print("[rollback] the previous copy is back in place")
    if had_previous:
        shutil.rmtree(backup, ignore_errors=True)


def cleanup_worktree(root, src, work):
    """Remove the build's worktree and folder without hiding an earlier failure."""
    try:
        run(["git", "-C", root, "worktree", "remove", "--force", src], GIT_TIMEOUT,
            label="git worktree remove")
    except Failure as exc:
        print(f"[cleanup] {exc}; removing the folder and pruning instead")
    shutil.rmtree(work, ignore_errors=True)
    try:
        run(["git", "-C", root, "worktree", "prune"], GIT_TIMEOUT, label="git worktree prune")
    except Failure as exc:
        print(f"[cleanup] {exc}")


def cmd_logs(args):
    stamp = dt.datetime.now().strftime("%Y-%m-%d-%H%M%S")
    out_dir = args.out or os.path.join(BUILD_ROOT, "mac-logs", stamp)
    os.makedirs(out_dir, exist_ok=True)
    build = bundle_build(args.dest)
    label = build[1] if build else "not installed"

    try:
        with open(DIAG_PATH) as f:
            entries = json.load(f)
    except FileNotFoundError:
        entries = None
    except json.JSONDecodeError:
        # The app rewrites the file whole; a read mid-write or after a crash can
        # catch it truncated. Keep going so the crash reports are still collected.
        print(f"The diagnostics log at {DIAG_PATH} is truncated or damaged; run logs again "
              "once the app has settled.")
        entries = []
    except PermissionError:
        raise Failure("macOS refused access to the app's container: allow this terminal "
                      "under System Settings > Privacy & Security > App Management or Full Disk Access")
    if entries is None:
        print(f"No diagnostics log yet at {DIAG_PATH} (installed build: {label}). "
              "The log appears once a build that writes it has run.")
        entries = []
    else:
        shutil.copy2(DIAG_PATH, os.path.join(out_dir, "catchlight-diagnostics.json"))
        text_path = os.path.join(out_dir, "catchlight-diagnostics.txt")
        with open(text_path, "w") as f:
            f.write(diagnostics_text(entries))
        print(f"{len(entries)} log entries (installed build {label}) -> {text_path}")

    if args.crashes:
        found = []
        if os.path.isdir(CRASH_DIR):
            found = [os.path.relpath(os.path.join(d, f), CRASH_DIR)
                     for d, _, files in os.walk(CRASH_DIR) for f in files]
        mine = catchlight_crashes(found)
        for rel in mine:
            shutil.copy2(os.path.join(CRASH_DIR, rel), os.path.join(out_dir, os.path.basename(rel)))
        print(f"{len(mine)} Catchlight crash report(s)" + (": " + ", ".join(mine) if mine else ""))

    tail = diagnostics_text(entries).splitlines()[-args.tail:]
    if tail:
        print(f"--- last {len(tail)} entries ---")
        print("\n".join(tail))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dest", default=APP_DEST, help=f"the installed copy (default {APP_DEST})")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", parents=[common], help="which build is installed, against origin/main")
    p_install = sub.add_parser("install", parents=[common], help="clean-build a ref and install it")
    p_install.add_argument("--ref", default="origin/main", help="git ref to build (default origin/main)")
    p_install.add_argument("--not-on-main-approved", action="store_true",
                           help="install a commit that is not on origin/main (only once Mark has agreed)")
    p_install.add_argument("--allow-downgrade", action="store_true",
                           help="install a build that is, or may be, older than the installed one (Mark has agreed)")
    p_install.add_argument("--launch", action="store_true", help="open the new build afterwards")
    p_logs = sub.add_parser("logs", parents=[common], help="read the diagnostics log (and crashes)")
    p_logs.add_argument("--crashes", action="store_true", help="also copy Catchlight crash reports")
    p_logs.add_argument("--out", help="folder to write into (default ~/CatchlightBuild/mac-logs/<time>)")
    p_logs.add_argument("--tail", type=int, default=20, help="how many recent entries to print")
    args = parser.parse_args(argv)
    try:
        return {"status": cmd_status, "install": cmd_install, "logs": cmd_logs}[args.command](args)
    except Failure as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
