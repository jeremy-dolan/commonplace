#!/usr/bin/env python3
"""Checkpoint a working tree (such as a synced cloud folder) into its separate local Git directory."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import time
import traceback
from datetime import datetime

LABEL = "net.jeremydolan.commonplace.checkpoint"
REMIND_AFTER = 24 * 60 * 60  # seconds between "still failing" notifications


class CheckpointError(Exception):
    pass


def log(message, *, error=False):
    print(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}",
          file=sys.stderr if error else sys.stdout, flush=True)


def git(args, *command, check=True):
    # Do not inherit overrides that could direct Git at another repository/index.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        result = subprocess.run(
            [args.git, "-C", str(args.work_tree), "-c", "core.hooksPath=/dev/null",
             "--no-optional-locks", *command],
            env=env, capture_output=True, timeout=45,
        )
    except subprocess.TimeoutExpired as exc:
        raise CheckpointError(f"git {command[0]} timed out; inspect the index before retrying") from exc
    if check and result.returncode:
        detail = os.fsdecode(result.stderr).strip() or os.fsdecode(result.stdout).strip()
        raise CheckpointError(f"git {command[0]} failed ({result.returncode}): {detail}")
    return result


def output(args, *command):
    return git(args, *command).stdout


def status(args):
    # NUL-delimited paths support spaces, newlines and non-UTF-8 filenames.
    # Disable rename detection so the deletion guard counts actual removed paths.
    raw = output(args, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
    return [(entry[:2].decode("ascii"), os.fsdecode(entry[3:]))
            for entry in raw.split(b"\0") if entry]


def find_git_dir(args):
    """Fill in args.git_dir from the working tree's .git file if it wasn't given."""
    if not args.work_tree.is_dir():
        raise CheckpointError(f"working tree {args.work_tree} is missing")
    if args.git_dir is None:
        result = git(args, "rev-parse", "--absolute-git-dir", check=False)
        if result.returncode:
            raise CheckpointError(f"{args.work_tree} is not a Git working tree")
        args.git_dir = Path(os.fsdecode(result.stdout).rstrip("\n")).resolve()
    # The lock, log and state live next to the Git directory, so it must be outside
    # the working tree or they would be checkpointed (and synced) themselves.
    if args.git_dir == args.work_tree or args.work_tree in args.git_dir.parents:
        raise CheckpointError("Git directory is inside the working tree; "
                              "set it up with git init --separate-git-dir")


def verify_repo(args):
    if not args.work_tree.is_dir() or not args.git_dir.is_dir():
        raise CheckpointError("expected working tree or Git directory is missing")
    actual_tree = Path(os.fsdecode(output(args, "rev-parse", "--show-toplevel")).rstrip("\n")).resolve()
    actual_git = Path(os.fsdecode(output(args, "rev-parse", "--absolute-git-dir")).rstrip("\n")).resolve()
    if actual_tree != args.work_tree or actual_git != args.git_dir:
        raise CheckpointError("Git repository/working tree does not match configured paths")
    if git(args, "symbolic-ref", "-q", "HEAD", check=False).returncode != 0:
        raise CheckpointError("HEAD is detached; refusing to checkpoint")
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge",
                   "rebase-apply", "sequencer", "BISECT_LOG", "index.lock"):
        if (args.git_dir / marker).exists():
            raise CheckpointError(f"Git operation in progress ({marker})")


def check_deletions(args, deleted, tracked):
    # Always protect against losing the entire tree, even in a tiny repository.
    suspicious = deleted > 0 and (deleted >= tracked or (deleted >= 10 and 2 * deleted >= tracked))
    if suspicious:
        message = f"large deletion detected: {deleted}/{tracked} tracked paths removed"
        if not args.allow_large_deletions:
            raise CheckpointError(message + "; inspect the working tree; use --allow-large-deletions only if intentional")
        log("WARNING: " + message + " (explicit override)", error=True)


def checkpoint(args):
    verify_repo(args)
    rows = status(args)
    if any(xy != "??" and xy[0] != " " for xy, _ in rows):
        raise CheckpointError("index already has staged or unmerged changes; resolve them manually")
    if not rows:
        if args.dry_run:
            log("No changes")
        return
    tracked = len([p for p in output(args, "ls-files", "-z").split(b"\0") if p])
    check_deletions(args, sum(xy[1] == "D" for xy, _ in rows), tracked)
    if args.dry_run:
        log("Would checkpoint:")
        for xy, path in rows:
            print(f"  {xy} {path!r}")
        return
    try:
        git(args, "add", "-A", "--", ":/")
        staged = [(xy, path) for xy, path in status(args) if xy != "??" and xy[0] != " "]
        if not staged:
            return  # A change may have disappeared since the initial status.
        if any(xy in ("DD", "AU", "UD", "UA", "DU", "AA", "UU") for xy, _ in staged):
            raise CheckpointError("unmerged paths appeared during staging")
        added = sum(xy[0] == "A" for xy, _ in staged)
        deleted = sum(xy[0] == "D" for xy, _ in staged)
        modified = len(staged) - added - deleted
        check_deletions(args, deleted, tracked)
        message = f"Checkpoint: {added} added, {modified} modified, {deleted} deleted"
        # No interactive signing or hooks in an unattended checkpoint.
        git(args, "commit", "--no-gpg-sign", "-m", message)
        revision = os.fsdecode(output(args, "rev-parse", "--short", "HEAD")).strip()
        log(f"{revision} {message}")
    except CheckpointError as exc:
        # Never reset the index blindly: a human may have staged changes meanwhile.
        raise CheckpointError(f"{exc}; staging may have occurred; inspect git status before retrying") from exc


def notify(message):
    """Show a macOS notification. Returns True if osascript accepted it."""
    # Pass the message as an argument rather than splicing it into AppleScript source.
    script = ["-e", "on run argv",
              "-e", 'display notification (item 1 of argv) with title "Commonplace checkpoint"',
              "-e", "end run"]
    try:
        result = subprocess.run(["/usr/bin/osascript", *script, message[:300]],
                                capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"WARNING: notification failed: {exc}", error=True)
        return False
    if result.returncode:
        log(f"WARNING: notification failed: {os.fsdecode(result.stderr).strip()}", error=True)
        return False
    return True


def track_failures(state_path, error, *, send=notify, now=None):
    """Notify when checkpoints start failing, once a day while they keep failing,
    and when they recover. Clean runs that were already working stay silent."""
    now = time.time() if now is None else now
    try:
        state = json.loads(state_path.read_text())
        if not isinstance(state, dict):
            state = {}
    except FileNotFoundError:
        state = {}
    except (OSError, ValueError) as exc:
        log(f"WARNING: ignoring unreadable {state_path}: {exc}", error=True)
        state = {}
    failing = state.get("failing") is True
    if error is None:
        if not failing:
            return
        message = "Checkpoints are working again."
        new_state = {"failing": False}
    else:
        if failing and now - state.get("notified", 0) < REMIND_AFTER:
            return
        since = state.get("since", now) if failing else now
        if failing:
            started = datetime.fromtimestamp(since).strftime("%b %-d %H:%M")
            message = f"Still failing (since {started}): {error}"
        else:
            message = f"Checkpoint failed: {error}"
        new_state = {"failing": True, "since": since, "notified": now}
    if not send(message):
        return  # Leave the state alone so the next run tries again.
    try:
        tmp = state_path.with_name(state_path.name + ".tmp")
        tmp.write_text(json.dumps(new_state) + "\n")
        tmp.replace(state_path)
    except OSError as exc:
        log(f"WARNING: could not save {state_path}: {exc}", error=True)


PLIST = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def launchctl(*command):
    return subprocess.run(["/bin/launchctl", *command], capture_output=True, text=True, timeout=30)


def job_loaded():
    return launchctl("print", f"gui/{os.getuid()}/{LABEL}").returncode == 0


def launch_agent_config(args):
    log_path = str(args.git_dir.parent / "checkpoint.log")
    return {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "checkpoint",
                             "--work-tree", str(args.work_tree), "--git-dir", str(args.git_dir),
                             "--notify"],
        "StartInterval": 3600,  # hourly
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }


def install(args):
    if sys.platform != "darwin":
        raise CheckpointError("LaunchAgents are supported only on macOS")
    find_git_dir(args)
    verify_repo(args)
    config = launch_agent_config(args)
    if args.show:
        sys.stdout.write(plistlib.dumps(config).decode())
        return
    if PLIST.exists() or job_loaded():
        raise CheckpointError(f"{LABEL} is already installed; run uninstall first")
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    with PLIST.open("xb") as f:
        plistlib.dump(config, f)
    result = launchctl("bootstrap", f"gui/{os.getuid()}", str(PLIST))
    if result.returncode:
        PLIST.unlink()  # Don't leave a plist that launchd would load at next login.
        raise CheckpointError(f"launchctl bootstrap failed: {(result.stderr or result.stdout).strip()}; "
                              "nothing was installed")
    print(f"Installed and started {LABEL}")
    print(f"  plist:      {PLIST}")
    print("  runs:       now, then hourly and at each login")
    print(f"  work tree:  {args.work_tree}")
    print(f"  Git dir:    {args.git_dir}")
    print(f"  log:        {config['StandardOutPath']}")
    print(f"To remove it: python3 {Path(__file__).resolve()} uninstall")


def uninstall(args):
    loaded, present = job_loaded(), PLIST.exists()
    if not loaded and not present:
        print(f"{LABEL} is not installed; nothing to do")
        return
    if loaded:
        result = launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
        if result.returncode:
            raise CheckpointError(f"launchctl bootout failed: {(result.stderr or result.stdout).strip()}")
        print(f"Stopped {LABEL}")
    if present:
        PLIST.unlink()
        print(f"Removed {PLIST}")
    print("Git history, the log and the notification state were left in place")


def show_status(args):
    loaded, present = job_loaded(), PLIST.exists()
    if not loaded and not present:
        print(f"LaunchAgent:  not installed ({LABEL})")
        return
    if loaded and present:
        info = launchctl("print", f"gui/{os.getuid()}/{LABEL}").stdout
        # Top-level fields of launchctl print are indented by exactly one tab.
        fields = dict(re.findall(r"^\t(state|runs|last exit code) = (.*)$", info, re.MULTILINE))
        print(f"LaunchAgent:  installed and loaded; last exit code {fields.get('last exit code', 'unknown')}, "
              f"{fields.get('runs', '?')} runs since load")
    elif present:
        print("LaunchAgent:  plist present but not loaded; launchd will start it at next login")
    else:
        print("LaunchAgent:  loaded but its plist is missing; it will not come back after logout")
    if not present:
        return
    with PLIST.open("rb") as f:
        arguments = plistlib.load(f).get("ProgramArguments", [])
    def option(name):
        return Path(arguments[arguments.index(name) + 1]) if name in arguments[:-1] else None
    work_tree, git_dir = option("--work-tree"), option("--git-dir")
    print(f"Work tree:    {work_tree}")
    print(f"Git dir:      {git_dir}")
    if git_dir is None:
        return
    git_path = shutil.which("git")
    if git_path:
        result = subprocess.run([git_path, "--git-dir", str(git_dir), "log", "-1", "--format=%h %cr: %s"],
                                capture_output=True, text=True, timeout=30)
        print(f"Last commit:  {result.stdout.strip() if result.returncode == 0 else 'none'}")
    try:
        state = json.loads((git_dir.parent / "checkpoint-state.json").read_text())
    except (OSError, ValueError):
        state = {}
    if isinstance(state, dict) and state.get("failing") is True:
        started = datetime.fromtimestamp(state.get("since", 0)).strftime("%b %-d %H:%M")
        print(f"Failures:     failing since {started}")
    else:
        print("Failures:     none recorded")
    log_path = git_dir.parent / "checkpoint.log"
    try:
        lines = log_path.read_text(errors="replace").splitlines()
        last_line = lines[-1] if lines else "(empty)"
    except FileNotFoundError:
        last_line = "(no log yet)"
    except OSError as exc:
        last_line = f"(unreadable: {exc})"
    print(f"Log:          {log_path}")
    print(f"Last log:     {last_line}")


def run(args):
    error = None
    try:
        find_git_dir(args)
        if not args.git_dir.is_dir():
            raise CheckpointError("Git directory is missing")
        with (args.git_dir.parent / "checkpoint.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if args.dry_run:
                    log("Another checkpoint is running; skipped")
                return 0  # Not a result, so it doesn't change the failure state.
            checkpoint(args)
    except (CheckpointError, OSError) as exc:
        log(f"ERROR: {exc}", error=True)
        error = exc
    except Exception as exc:  # A bug in this script shouldn't fail silently either.
        log(f"ERROR: unexpected {type(exc).__name__}: {exc}", error=True)
        traceback.print_exc()
        error = exc
    # Scheduled runs always pass --git-dir, so the state file has a home even if
    # the working tree has gone missing.
    if args.notify and args.git_dir is not None:
        track_failures(args.git_dir.parent / "checkpoint-state.json", error)
    return 1 if error else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", metavar="command")

    paths = argparse.ArgumentParser(add_help=False)
    paths.add_argument("--work-tree", type=Path, required=True,
                       help="the folder to checkpoint")
    paths.add_argument("--git-dir", type=Path,
                       help="its separate Git directory (default: where the working tree's .git file points)")

    checkpoint_parser = commands.add_parser(
        "checkpoint", parents=[paths], help="take a checkpoint now",
        description="Commit any changes in the working tree as a checkpoint.")
    checkpoint_parser.add_argument("--dry-run", action="store_true", help="show changes without staging or committing")
    checkpoint_parser.add_argument("--allow-large-deletions", action="store_true",
                            help="manual override for intentional bulk deletions")
    checkpoint_parser.add_argument("--notify", action="store_true",
                            help="show a macOS notification when checkpoints start failing, daily while they "
                            "keep failing, and when they recover (the LaunchAgent uses this)")

    install_parser = commands.add_parser(
        "install", parents=[paths], help="install and start the hourly LaunchAgent",
        description=f"Write {PLIST} and start it with launchctl bootstrap. It runs immediately, "
                    "then hourly and at each login.")
    install_parser.add_argument("--show", action="store_true",
                                help="print the LaunchAgent plist without installing anything")

    commands.add_parser(
        "uninstall", help="stop the LaunchAgent and remove its plist",
        description="Stop the job with launchctl bootout and delete its plist. "
                    "Git history, the log and the notification state are kept.")

    commands.add_parser(
        "status", help="show whether the LaunchAgent is installed and working",
        description="Report the LaunchAgent's state, its paths, the last checkpoint commit, "
                    "whether scheduled runs are failing, and the last log line.")

    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
        return 2
    if args.command in ("uninstall", "status"):
        handler = uninstall if args.command == "uninstall" else show_status
    else:
        args.work_tree = args.work_tree.expanduser().resolve()
        if args.git_dir is not None:
            args.git_dir = args.git_dir.expanduser().resolve()
        # Under launchd, PATH is /usr/bin:/bin:/usr/sbin:/sbin, so this finds Apple's Git.
        args.git = shutil.which("git")
        if not args.git:
            parser.error("git executable not found")
        if args.command == "checkpoint":
            return run(args)
        handler = install
    try:
        handler(args)
        return 0
    except (CheckpointError, OSError, subprocess.TimeoutExpired) as exc:
        log(f"ERROR: {exc}", error=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
