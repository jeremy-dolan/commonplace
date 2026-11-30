#!/usr/bin/env python3
"""Keep a revision history of a directory as periodic checkpoints in a Git repository stored outside it."""

import argparse
import configparser
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
from datetime import datetime

LABEL = "net.jeremydolan.commonplace.checkpoint"
# Everything this tool owns lives here: the config written by install, plus the
# lock, log and notification state used by checkpoints.
HOME_DIR = Path.home() / ".commonplace"
CONFIG = HOME_DIR / "config"
LOCK = HOME_DIR / "checkpoint.lock"
LOG = HOME_DIR / "checkpoint.log"
STATE = HOME_DIR / "checkpoint-state.json"
REMIND_AFTER = 24 * 60 * 60  # seconds between "still failing" notifications
# Seconds before a Git command is stopped. status, add and commit may have to read
# every changed file, which can be slow if a sync service must download it first.
GIT_TIMEOUT = 45
SLOW_GIT_TIMEOUT = 10 * 60
SLOW_GIT_COMMANDS = ("status", "add", "commit")
GIT_STOP_GRACE = 10  # seconds Git gets to exit after SIGTERM before SIGKILL


class CheckpointError(Exception):
    pass


def log(message, *, error=False):
    print(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}",
          file=sys.stderr if error else sys.stdout, flush=True)


def stop_git(process):
    """Stop Git and any helpers it started (its process group), gently first."""
    # SIGTERM lets Git remove index.lock on the way out; SIGKILL can't be caught
    # and would leave it behind, so it is only the fallback.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break  # Everything in the group has already exited.
        try:
            process.communicate(timeout=GIT_STOP_GRACE)
            return
        except subprocess.TimeoutExpired:
            pass
    # Still not gone (e.g. stuck in an uninterruptible read); stop waiting for it.


def git(args, *command, check=True):
    # Do not inherit overrides that could direct Git at another repository/index.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    timeout = SLOW_GIT_TIMEOUT if command[0] in SLOW_GIT_COMMANDS else GIT_TIMEOUT
    process = subprocess.Popen(
        [args.git, "-C", str(args.work_tree), "-c", "core.hooksPath=/dev/null",
         "--no-optional-locks", *command],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,  # its own process group, so stop_git can signal its helpers too
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        stop_git(process)
        raise CheckpointError(f"git {command[0]} took longer than {timeout}s and was stopped; "
                              "inspect git status before retrying") from None
    except BaseException:
        # In its own session, Git doesn't see the terminal's Ctrl-C; stop it here.
        stop_git(process)
        raise
    result = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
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
    # A Git directory inside a synced working tree gets synced too, which can
    # corrupt it; keeping it outside is the point of --separate-git-dir.
    if args.git_dir == args.work_tree or args.work_tree in args.git_dir.parents:
        raise CheckpointError("Git directory is inside the working tree; "
                              "set it up with git init --separate-git-dir")


def read_config():
    """Return (work_tree, git_dir) from the config, or None if there is no config."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with CONFIG.open() as f:
            parser.read_file(f)
    except FileNotFoundError:
        return None
    except (OSError, configparser.Error) as exc:
        raise CheckpointError(f"cannot read {CONFIG}: {exc}") from exc
    try:
        section = parser["commonplace"]
        return Path(section["work-tree"]).expanduser().resolve(), Path(section["git-dir"]).expanduser().resolve()
    except KeyError as exc:
        raise CheckpointError(f"{CONFIG} has no {exc} setting") from exc


def config_text(work_tree, git_dir):
    return ("# Written by `commonplace install`. Safe to edit; every command, including\n"
            "# the scheduled checkpoint, reads it each time it runs.\n"
            "[commonplace]\n"
            f"work-tree = {work_tree}\n"
            f"git-dir = {git_dir}\n")


def resolve_paths(args):
    """Take the working tree and Git directory from the options, else from the config."""
    if args.work_tree is None:
        if args.git_dir is not None:
            raise CheckpointError("--git-dir needs --work-tree")
        config = read_config()
        if config is None:
            raise CheckpointError(f"no working tree configured in {CONFIG}; pass --work-tree, "
                                  "or record one with commonplace install --work-tree DIR")
        args.work_tree, args.git_dir = config
    find_git_dir(args)


def verify_repo(args):
    if not args.work_tree.is_dir() or not args.git_dir.is_dir():
        raise CheckpointError("expected working tree or Git directory is missing")
    actual_tree = Path(os.fsdecode(output(args, "rev-parse", "--show-toplevel")).rstrip("\n")).resolve()
    actual_git = Path(os.fsdecode(output(args, "rev-parse", "--absolute-git-dir")).rstrip("\n")).resolve()
    if actual_tree != args.work_tree or actual_git != args.git_dir:
        raise CheckpointError("Git repository/working tree does not match configured paths")
    if git(args, "symbolic-ref", "-q", "HEAD", check=False).returncode != 0:
        raise CheckpointError("HEAD is detached; refusing to checkpoint")
    lock = args.git_dir / "index.lock"
    if lock.exists():
        raise CheckpointError(f"{lock} exists. If no git process is running, it is stale (left by a crash "
                              "or a killed git command): delete it and the next checkpoint will continue")
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge",
                   "rebase-apply", "sequencer", "BISECT_LOG"):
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


def launch_agent_config():
    # No paths here: the job reads the working tree and Git directory from CONFIG.
    return {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "checkpoint", "--notify"],
        "StartInterval": 3600,  # hourly
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
    }


def install(args):
    if sys.platform != "darwin":
        raise CheckpointError("LaunchAgents are supported only on macOS")
    resolve_paths(args)
    verify_repo(args)
    plist = launch_agent_config()
    text = config_text(args.work_tree, args.git_dir)
    if args.show:
        print(f"# {CONFIG}")
        sys.stdout.write(text)
        print(f"\n# {PLIST}")
        sys.stdout.write(plistlib.dumps(plist).decode())
        return
    if PLIST.exists() or job_loaded():
        raise CheckpointError(f"{LABEL} is already installed; run uninstall first")
    # Write the config before starting the job: its first run happens immediately.
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_name(CONFIG.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(CONFIG)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    with PLIST.open("xb") as f:
        plistlib.dump(plist, f)
    result = launchctl("bootstrap", f"gui/{os.getuid()}", str(PLIST))
    if result.returncode:
        PLIST.unlink()  # Don't leave a plist that launchd would load at next login.
        raise CheckpointError(f"launchctl bootstrap failed: {(result.stderr or result.stdout).strip()}; "
                              f"the job was not installed (the working tree is recorded in {CONFIG})")
    print(f"Installed and started {LABEL}")
    print(f"  config:     {CONFIG}")
    print(f"  work tree:  {args.work_tree}")
    print(f"  Git dir:    {args.git_dir}")
    print(f"  plist:      {PLIST}")
    print("  runs:       now, then hourly and at each login")
    print(f"  log:        {LOG}")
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
    print("The config, Git history, log and notification state were left in place")


def show_status(args):
    loaded, present = job_loaded(), PLIST.exists()
    if loaded and present:
        info = launchctl("print", f"gui/{os.getuid()}/{LABEL}").stdout
        # Top-level fields of launchctl print are indented by exactly one tab.
        fields = dict(re.findall(r"^\t(state|runs|last exit code) = (.*)$", info, re.MULTILINE))
        print(f"LaunchAgent:  installed and loaded; last exit code {fields.get('last exit code', 'unknown')}, "
              f"{fields.get('runs', '?')} runs since load")
    elif present:
        print("LaunchAgent:  plist present but not loaded; launchd will start it at next login")
    elif loaded:
        print("LaunchAgent:  loaded but its plist is missing; it will not come back after logout")
    else:
        print(f"LaunchAgent:  not installed ({LABEL})")
    try:
        config = read_config()
    except CheckpointError as exc:
        print(f"Config:       {exc}")
        config = None
    else:
        print(f"Config:       {CONFIG if config else 'none yet; install --work-tree DIR records one'}")
    if config:
        work_tree, git_dir = config
        print(f"Work tree:    {work_tree}")
        print(f"Git dir:      {git_dir}")
        git_path = shutil.which("git")
        if git_path:
            result = subprocess.run([git_path, "--git-dir", str(git_dir), "log", "-1", "--format=%h %cr: %s"],
                                    capture_output=True, text=True, timeout=30)
            print(f"Last commit:  {result.stdout.strip() if result.returncode == 0 else 'none'}")
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        state = {}
    if isinstance(state, dict) and state.get("failing") is True:
        started = datetime.fromtimestamp(state.get("since", 0)).strftime("%b %-d %H:%M")
        print(f"Failures:     failing since {started}")
    else:
        print("Failures:     none recorded")
    try:
        lines = LOG.read_text(errors="replace").splitlines()
        last_line = lines[-1] if lines else "(empty)"
    except FileNotFoundError:
        last_line = "(no log yet)"
    except OSError as exc:
        last_line = f"(unreadable: {exc})"
    print(f"Log:          {LOG}")
    print(f"Last log:     {last_line}")


def print_work_tree(args):
    config = read_config()
    if config is None:
        raise CheckpointError(f"no working tree configured in {CONFIG}; "
                              "record one with commonplace install --work-tree DIR")
    print(config[0])


def run(args):
    error = None
    try:
        resolve_paths(args)
        if not args.git_dir.is_dir():
            raise CheckpointError("Git directory is missing")
        HOME_DIR.mkdir(parents=True, exist_ok=True)
        with LOCK.open("a") as lock:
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
    if args.notify:
        track_failures(STATE, error)
    return 1 if error else 0


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Run '%(prog)s COMMAND --help' for a command's options.")
    commands = parser.add_subparsers(dest="command", metavar="command")

    paths = argparse.ArgumentParser(add_help=False)
    paths.add_argument("--work-tree", type=Path,
                       help=f"the folder to checkpoint (default: the one recorded in {CONFIG})")
    paths.add_argument("--git-dir", type=Path,
                       help="its separate Git directory (default: where the working tree's .git file points)")

    checkpoint_parser = commands.add_parser(
        "checkpoint", parents=[paths], help="take a checkpoint now",
        description="Commit any changes in the working tree as a checkpoint.")
    checkpoint_parser.add_argument("-n", "--dry-run", action="store_true", help="show changes without staging or committing")
    checkpoint_parser.add_argument("--allow-large-deletions", action="store_true",
                            help="manual override for intentional bulk deletions")
    checkpoint_parser.add_argument("--notify", action="store_true",
                            help="show a macOS notification when checkpoints start failing, daily while they "
                            "keep failing, and when they recover (the LaunchAgent uses this)")

    install_parser = commands.add_parser(
        "install", parents=[paths], help="install and start the hourly LaunchAgent",
        description=f"Record the working tree in {CONFIG}, write {PLIST} and start it with "
                    "launchctl bootstrap. It runs immediately, then hourly and at each login.")
    install_parser.add_argument("--show", action="store_true",
                                help="print the config and plist without writing or installing anything")

    commands.add_parser(
        "uninstall", help="stop the LaunchAgent and remove its plist",
        description="Stop the job with launchctl bootout and delete its plist. "
                    "The config, Git history, log and notification state are kept.")

    commands.add_parser(
        "status", help="show whether the LaunchAgent is installed and working",
        description="Report the LaunchAgent's state, its paths, the last checkpoint commit, "
                    "whether scheduled runs are failing, and the last log line.")

    commands.add_parser(
        "worktree", help="print the configured working tree",
        description=f"Print the working tree recorded in {CONFIG}, for use in aliases and scripts, "
                    """e.g. alias cdc='cd "$(commonplace worktree)"'.""")

    args = parser.parse_args()
    if args.command is None:
        # A bare command only reads, so it's safe to show status rather than help.
        try:
            show_status(args)
        except (CheckpointError, OSError, subprocess.TimeoutExpired) as exc:
            log(f"ERROR: {exc}", error=True)
            return 1
        print(f"\nRun '{parser.prog} --help' for commands.")
        return 0
    if args.command in ("uninstall", "status", "worktree"):
        handler = {"uninstall": uninstall, "status": show_status, "worktree": print_work_tree}[args.command]
    else:
        if args.work_tree is not None:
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
