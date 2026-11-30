#!/usr/bin/env python3
"""Checkpoint a Google Drive working tree into its separate local Git directory."""

import argparse
import fcntl
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
from datetime import datetime

LABEL = "net.jeremydolan.commonplace.checkpoint"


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
            raise CheckpointError(message + "; inspect Drive; use --allow-large-deletions only if intentional")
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


def write_launch_agent(args):
    if sys.platform != "darwin":
        raise CheckpointError("LaunchAgents are supported only on macOS")
    verify_repo(args)
    destination = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    destination.parent.mkdir(parents=True, exist_ok=True)
    log_path = str(args.git_dir.parent / "checkpoint.log")
    config = {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(Path(__file__).resolve()),
                             "--work-tree", str(args.work_tree), "--git-dir", str(args.git_dir),
                             "--git", args.git],
        "StartInterval": 3600,  # hourly
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }
    try:
        with destination.open("xb") as f:
            plistlib.dump(config, f)
    except FileExistsError as exc:
        raise CheckpointError(f"{destination} already exists; unload and remove it before regenerating") from exc
    log(f"Wrote {destination}; it runs from your next login, or start it now with launchctl bootstrap")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-tree", type=Path, default=Path.home() / "Cloud/Google Drive/Commonplace")
    parser.add_argument("--git-dir", type=Path, default=Path.home() / ".commonplace/repo.git")
    parser.add_argument("--git", default=shutil.which("git"))
    parser.add_argument("--dry-run", action="store_true", help="show changes without staging or committing")
    parser.add_argument("--allow-large-deletions", action="store_true", help="manual override for intentional bulk deletions")
    parser.add_argument("--write-launch-agent", action="store_true", help="write the LaunchAgent plist to ~/Library/LaunchAgents. It runs from "
                        "your next login; use `launchctl bootstrap` to start it now")
    args = parser.parse_args()
    args.work_tree = args.work_tree.expanduser().resolve()
    args.git_dir = args.git_dir.expanduser().resolve()
    if not args.git:
        parser.error("git executable not found")
    args.git = str(Path(args.git).expanduser().absolute())
    if args.write_launch_agent and (args.dry_run or args.allow_large_deletions):
        parser.error("--write-launch-agent cannot be combined with checkpoint flags")
    try:
        if args.write_launch_agent:
            write_launch_agent(args)
            return 0
        if not args.git_dir.is_dir():
            raise CheckpointError("Git directory is missing")
        with (args.git_dir.parent / "checkpoint.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if args.dry_run:
                    log("Another checkpoint is running; skipped")
                return 0
            checkpoint(args)
        return 0
    except (CheckpointError, OSError) as exc:
        log(f"ERROR: {exc}", error=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
