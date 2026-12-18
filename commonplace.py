#!/usr/bin/env python3
"""Keep a revision history of a directory as periodic Git checkpoints."""

import argparse
import configparser
import contextlib
import fcntl
import functools
import json
import math
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timedelta
from typing import NamedTuple

LABEL = "net.jeremydolan.commonplace.checkpoint"
# Everything this tool owns lives here: the config written by install, plus the
# lock, log and notification state used by checkpoints. Created readable only by
# the user, since it usually holds the Git directory too.
HOME_DIR = Path.home() / ".commonplace"
CONFIG = HOME_DIR / "config"
LOCK = HOME_DIR / "checkpoint.lock"
LOG = HOME_DIR / "checkpoint.log"
STATE = HOME_DIR / "checkpoint-state.json"
LAST_CHECK = HOME_DIR / "last-check.json"
PAUSE = HOME_DIR / "paused.json"
MINUTE = 0  # scheduled checkpoints run every hour at this minute, as install writes it
INTERVAL = 60 * 60  # seconds between scheduled checkpoints
STALE_RUNS = 3  # status warns when the last check is older than this many intervals
REMIND_AFTER = 24 * 60 * 60  # seconds between "still failing" or "still paused" notifications
# Seconds before a Git command is stopped. status, add and commit may have to read
# every changed file, which can be slow if a sync service must download it first.
GIT_TIMEOUT = 45
SLOW_GIT_TIMEOUT = 10 * 60
SLOW_GIT_COMMANDS = ("status", "add", "commit", "ls-files", "update-index", "hash-object")
GIT_STOP_GRACE = 10  # seconds Git gets to exit after SIGTERM before SIGKILL
SUBJECT_MAX_FILES = 3  # commit subjects name the files when this few changed
STATUS_MAX_FILES = 10  # status lists this many pending changes, then counts the rest
# The config's rules-from values: where .gitignore/.gitattributes-style rules come from.
RULES_FROM_GIT_DIR = "git-dir-only"
RULES_FROM_BOTH = "git-dir-and-worktree"
CONFIG_KEYS = ("work-tree", "git-dir", "rules-from")
CALENDAR_STREAM = "com.apple.launchd.calendarinterval"  # launchd's name for StartCalendarInterval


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


def git_command(args, *command, discover=False):
    """The command line and environment that run Git in the working tree, on
    the Git directory in args.git_dir.

    Only discover=True lets Git find the repository through the working tree's
    .git, which is in the synced folder and can change at any time: after
    verify_repo has checked it, every command names the Git directory itself.
    An index file in args.index_file replaces the Git directory's own.
    """
    # Do not inherit overrides that could direct Git at another repository/index.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git_dir = getattr(args, "git_dir", None)
    index_file = getattr(args, "index_file", None)
    if index_file is not None and not discover:
        env["GIT_INDEX_FILE"] = str(index_file)
    pin = [] if discover or git_dir is None else [f"--git-dir={git_dir}", f"--work-tree={args.work_tree}"]
    # With rules from the Git directory only, attributes come from an empty tree
    # instead of the working tree's .gitattributes (info/attributes still apply).
    empty_tree = getattr(args, "empty_tree", None)
    attributes = [f"--attr-source={empty_tree}"] if empty_tree and not discover else []
    return ([args.git, *pin, *attributes, "-C", str(args.work_tree), "-c", "core.hooksPath=/dev/null",
             "--no-optional-locks", *command], env)


def git(args, *command, check=True, discover=False, input=None):
    """Run Git as git_command describes, and return the CompletedProcess."""
    timeout = SLOW_GIT_TIMEOUT if command[0] in SLOW_GIT_COMMANDS else GIT_TIMEOUT
    argv, env = git_command(args, *command, discover=discover)
    process = subprocess.Popen(
        argv, env=env, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,  # its own process group, so stop_git can signal its helpers too
    )
    try:
        stdout, stderr = process.communicate(input, timeout=timeout)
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


def status(args, untracked="all"):
    # NUL-delimited paths support spaces, newlines and non-UTF-8 filenames.
    # Disable rename detection so the deletion guard counts actual removed paths.
    raw = output(args, "status", "--porcelain=v1", "-z", f"--untracked-files={untracked}", "--no-renames")
    return [(entry[:2].decode("ascii"), os.fsdecode(entry[3:]))
            for entry in raw.split(b"\0") if entry]


def changes(args):
    """Status rows for what a checkpoint would record: tracked changes, plus
    untracked files as "??" (and a directory holding a Git repository as "dir/").

    With rules from the Git directory only, untracked files are chosen by its
    info/exclude alone; the working tree's .gitignore files are never read.
    """
    if args.rules_from_worktree:
        return status(args)
    exclude = args.git_dir / "info" / "exclude"
    options = [f"--exclude-from={exclude}"] if exclude.is_file() else []  # a missing file is fatal
    raw = output(args, "ls-files", "-z", "--others", *options)
    return status(args, "no") + [("??", os.fsdecode(path)) for path in raw.split(b"\0") if path]


def find_git_dir(args):
    """Fill in args.git_dir from the working tree's .git if it wasn't given."""
    if not args.work_tree.is_dir():
        raise CheckpointError(f"working tree {args.work_tree} is missing")
    if args.git_dir is None:
        result = git(args, "rev-parse", "--absolute-git-dir", check=False, discover=True)
        if result.returncode:
            raise CheckpointError(f"{args.work_tree} is not a Git working tree")
        args.git_dir = Path(os.fsdecode(result.stdout).rstrip("\n")).resolve()


class Config(NamedTuple):
    work_tree: Path
    git_dir: Path
    rules_from_worktree: bool


def read_config():
    """Return the Config, or None if there is no config file."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with CONFIG.open() as f:
            parser.read_file(f)
    except FileNotFoundError:
        return None
    except (OSError, configparser.Error) as exc:
        raise CheckpointError(f"cannot read {CONFIG}: {exc}") from exc
    # Refuse anything unrecognized rather than ignore it: a misspelled or renamed
    # setting would otherwise fall back to its default without a word.
    unknown = [f"[{name}]" for name in parser.sections() if name != "commonplace"]
    if parser.has_section("commonplace"):
        unknown += sorted(set(parser["commonplace"]) - set(CONFIG_KEYS))
    if unknown:
        raise CheckpointError(f"{CONFIG}: unknown {', '.join(unknown)}; "
                              f"the settings are {', '.join(CONFIG_KEYS)} in [commonplace]")
    try:
        section = parser["commonplace"]
        work_tree, git_dir = (Path(section[key]).expanduser().resolve() for key in ("work-tree", "git-dir"))
        rules_from = section.get("rules-from", RULES_FROM_BOTH)
        if rules_from not in (RULES_FROM_BOTH, RULES_FROM_GIT_DIR):
            raise CheckpointError(f"{CONFIG}: rules-from must be {RULES_FROM_GIT_DIR} or {RULES_FROM_BOTH}")
        return Config(work_tree, git_dir, rules_from == RULES_FROM_BOTH)
    except KeyError as exc:
        raise CheckpointError(f"{CONFIG} has no {exc} setting") from exc


def config_text(work_tree, git_dir, rules_from_worktree=True):
    return ("# Written by `commonplace install`. Safe to edit; every command, including\n"
            "# the scheduled checkpoint, reads it each time it runs.\n"
            "[commonplace]\n"
            f"work-tree = {work_tree}\n"
            f"git-dir = {git_dir}\n"
            f"# {RULES_FROM_GIT_DIR}: ignore .gitignore and .gitattributes files in the\n"
            "# working tree; only the Git directory's info/exclude and info/attributes\n"
            f"# decide what is checkpointed and how. {RULES_FROM_BOTH}: use both.\n"
            f"rules-from = {RULES_FROM_BOTH if rules_from_worktree else RULES_FROM_GIT_DIR}\n")


def resolve_paths(args):
    """Take the working tree and Git directory from the options, else from the config.

    If the config takes rules from the Git directory only, so does a run that
    names the configured working tree with --work-tree, so a manual checkpoint
    can't use the working tree's rules.
    """
    if args.work_tree is None and args.git_dir is not None:
        raise CheckpointError("--git-dir needs --work-tree")
    try:
        config = read_config()
    except CheckpointError:
        if args.work_tree is None:
            raise
        config = None  # Explicit paths don't need the config.
    if args.work_tree is None:
        if config is None:
            raise CheckpointError(f"no working tree configured in {CONFIG}; pass --work-tree, "
                                  "or record one with commonplace install --work-tree DIR")
        args.work_tree, args.git_dir = config.work_tree, config.git_dir
    find_git_dir(args)
    if config and (args.work_tree, args.git_dir) == (config.work_tree, config.git_dir):
        args.rules_from_worktree = args.rules_from_worktree and config.rules_from_worktree


def verify_repo(args):
    if not args.work_tree.is_dir() or not args.git_dir.is_dir():
        raise CheckpointError("expected working tree or Git directory is missing")
    # Check that the working tree's .git still refers to the expected Git
    # directory. Later commands don't rely on it, but a mismatch means the
    # configuration or the working tree has changed and needs a look.
    actual_tree, actual_git = (
        Path(os.fsdecode(git(args, "rev-parse", option, discover=True).stdout).rstrip("\n")).resolve()
        for option in ("--show-toplevel", "--absolute-git-dir"))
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
    if not args.rules_from_worktree:
        use_git_dir_rules(args)


def use_git_dir_rules(args):
    """Make later Git commands take attributes from the Git directory only, by
    setting args.empty_tree for git_command's --attr-source."""
    # info/exclude and info/attributes must be outside the working tree too.
    if args.git_dir.is_relative_to(args.work_tree):
        raise CheckpointError("taking rules from the Git directory only needs a Git directory "
                              "outside the working tree")
    args.empty_tree = os.fsdecode(output(args, "hash-object", "-t", "tree", "--no-filters",
                                         "/dev/null")).strip()
    result = git(args, "rev-parse", "--git-dir", check=False)
    if result.returncode:
        raise CheckpointError("taking rules from the Git directory only needs Git 2.41 or later "
                              "for --attr-source: "
                              + os.fsdecode(result.stderr).strip())


def too_many_deletions(deleted, tracked):
    # Always protect against losing the entire tree, even in a tiny repository.
    return deleted > 0 and (deleted >= tracked or (deleted >= 10 and 2 * deleted >= tracked))


def check_deletions(args, deleted, tracked, count_moved):
    """Refuse a large deletion unless overridden. A deleted path whose exact
    content reappears at a new path was moved or renamed, not lost, so it
    doesn't count. count_moved() may read every new file, so it is called only
    when the deletions alone would be refused."""
    if not too_many_deletions(deleted, tracked):
        return
    moved = count_moved()
    deleted -= moved
    if not too_many_deletions(deleted, tracked):
        return
    message = f"large deletion detected: {deleted} of {tracked} tracked paths removed"
    if moved:
        message += f" ({moved} more moved or renamed)"
    if not args.allow_large_deletions:
        raise CheckpointError(message + "; inspect the working tree; if it is intentional, run "
                              "commonplace checkpoint --allow-large-deletions")
    log("WARNING: " + message + " (explicit override)", error=True)


def pair_moves(removed, added):
    """Pair removed paths with added paths of the same content, each used once,
    as [(old, new)]. removed maps paths to object IDs; added is (path, ID) pairs.
    Among added paths with the same content, one with the same name is preferred."""
    candidates = {}
    for path, oid in added:
        candidates.setdefault(oid, []).append(path)
    pairs = []
    for old in sorted(removed):
        paths = candidates.get(removed[old])
        if paths:
            name = old.rsplit("/", 1)[-1]
            new = next((p for p in paths if p.rsplit("/", 1)[-1] == name), paths[0])
            paths.remove(new)
            pairs.append((old, new))
    return pairs


def unstaged_moves(args, rows):
    """Pair deleted tracked files with untracked files of the same content."""
    deleted = {path for xy, path in rows if xy[1] == "D"}
    new = [path for xy, path in rows if xy == "??" and not path.endswith("/")]
    if not deleted or not new:
        return []
    removed = {}
    for entry in output(args, "ls-files", "-s", "-z").split(b"\0"):
        if entry:
            info, path = entry.split(b"\t", 1)
            if os.fsdecode(path) in deleted:
                removed[os.fsdecode(path)] = info.split()[1]
    # hash-object applies the same attributes and filters as git add would.
    # --stdin-paths reads one path per line but unquotes C-style quoted lines,
    # so quote every path, escaping bytes as octal, to pass any filename.
    quoted = b"".join(
        b'"' + b"".join(bytes([c]) if 0x20 <= c < 0x7f and c not in b'"\\' else b"\\%03o" % c
                        for c in os.fsencode(path)) + b'"\n'
        for path in new)
    result = git(args, "hash-object", "--stdin-paths", check=False, input=quoted)
    ids = result.stdout.split()
    if result.returncode or len(ids) != len(new):
        return []  # e.g. a file vanished meanwhile; count nothing as moved
    return pair_moves(removed, zip(new, ids))


def staged_moves(args):
    """Pair staged deletions with staged additions of the same content. Cheap:
    Git already has every object ID, so no file is read."""
    raw = output(args, "diff", "--cached", "--raw", "-z", "--no-renames", "--no-abbrev")
    removed, added = {}, []
    # Entries are ":oldmode newmode oldid newid status\0path\0".
    entries = raw.split(b"\0")
    for header, path in zip(entries[0::2], entries[1::2]):
        fields = header.split()
        if len(fields) == 5:
            if fields[4] == b"D":
                removed[os.fsdecode(path)] = fields[2]
            elif fields[4] == b"A":
                added.append((os.fsdecode(path), fields[3]))
    return pair_moves(removed, added)


def check_nested_repos(rows):
    # With --untracked-files=all, status lists untracked files one by one; only
    # a directory holding its own Git repository is listed as "dir/". git add
    # would record just that repository's current commit, not its files.
    nested = [path for xy, path in rows if xy == "??" and path.endswith("/")]
    if nested:
        raise CheckpointError(f"Git repository inside the working tree ({', '.join(map(repr, nested))}): "
                              "a checkpoint would record only its current commit, not its files; "
                              "remove its .git, or exclude it in the Git directory's info/exclude")


def check_identity(args):
    for ident in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        result = git(args, "var", ident, check=False)
        if result.returncode:
            reason = os.fsdecode(result.stderr).strip().splitlines()[-1:] or ["unknown"]
            raise CheckpointError(f"no usable Git identity ({reason[0]}); "
                                  "set user.name and user.email with git config --global")


def line_counts(args):
    """Map each staged path to (insertions, deletions), or None for binary files."""
    raw = output(args, "diff", "--cached", "--numstat", "-z", "--no-renames")
    counts = {}
    for entry in raw.split(b"\0"):
        if entry:
            inserted, deleted, path = entry.split(b"\t", 2)
            counts[os.fsdecode(path)] = None if inserted == b"-" else (int(inserted), int(deleted))
    return counts


def commit_message(staged, lines, moves=()):
    """Describe each file with its line counts when few changed, else count them.

    New files are marked +name and removed ones -name, with --stat-like
    insertions and deletions after each, e.g. "+Log.md (+12), Notes.md (+2 -4)".
    A file moved without edits counts once, as moved: "a.md -> b.md" when it
    stays in its folder, with full paths when it changes folders.
    """
    moved = {path for pair in moves for path in pair}
    rest = [(xy, path) for xy, path in staged if path not in moved]
    if len(rest) + len(moves) > SUBJECT_MAX_FILES:
        added = sum(xy[0] == "A" for xy, _ in rest)
        deleted = sum(xy[0] == "D" for xy, _ in rest)
        counts = f"+{added} ~{len(rest) - added - deleted} -{deleted}"
        if moves:
            counts += f", {len(moves)} moved"
        return f"{len(rest) + len(moves)} files ({counts})"
    parts = []
    for old, new in moves:
        if old.rpartition("/")[0] == new.rpartition("/")[0]:
            old, new = old.rsplit("/", 1)[-1], new.rsplit("/", 1)[-1]
        parts.append(f"{old} -> {new}".replace("\n", " "))
    for xy, path in rest:
        name = {"A": "+", "D": "-"}.get(xy[0], "") + path.rsplit("/", 1)[-1].replace("\n", " ")
        counts = lines.get(path, (0, 0))
        if counts is None:
            name += " (binary)"
        elif any(counts):
            name += " (" + " ".join(f"{sign}{n}" for sign, n in zip("+-", counts) if n) + ")"
        parts.append(name)
    return ", ".join(parts)


def stage(args, rows):
    if args.rules_from_worktree:
        git(args, "add", "-A", "--", ":/")
        return
    # git add always applies .gitignore files, so stage the untracked files that
    # changes() chose with update-index, which applies no ignore rules and takes
    # the paths literally. --remove skips any that have disappeared since.
    # Tracked files aren't affected by ignore rules, so add -u is safe for them.
    # Without a pathspec it covers the whole tree, and unlike ":/" it can't fail
    # by matching nothing when the index is empty.
    git(args, "add", "-u")
    new = b"".join(os.fsencode(path) + b"\0" for xy, path in rows if xy == "??")
    if new:
        git(args, "update-index", "--add", "--remove", "-z", "--stdin", input=new)


def checkpoint(args):
    """Commit any changes; return a summary of what happened (None for a dry run)."""
    verify_repo(args)
    rows = changes(args)
    if any(xy != "??" and xy[0] != " " for xy, _ in rows):
        raise CheckpointError("index already has staged or unmerged changes; resolve them manually")
    if not rows:
        if args.dry_run:
            log("No changes")
            return None
        return "no changes"
    tracked = len([p for p in output(args, "ls-files", "-z").split(b"\0") if p])
    # Hashing the new files can be slow, so do it at most once, and only if needed.
    moves = functools.cache(lambda: unstaged_moves(args, rows))
    check_deletions(args, sum(xy[1] == "D" for xy, _ in rows), tracked, lambda: len(moves()))
    # Refuse anything that would fail or go wrong after staging here, before
    # staging, since a failed checkpoint that leaves the index staged blocks the
    # next ones until someone resolves it.
    check_nested_repos(rows)
    check_identity(args)
    if args.dry_run:
        log("Would checkpoint:")
        # Moves are listed like git status lists staged renames.
        moved = {path for pair in moves() for path in pair}
        for old, new in moves():
            print(f"  R  {old!r} -> {new!r}")
        for xy, path in rows:
            if path not in moved:
                print(f"  {xy} {path!r}")
        if moved:
            print("(R marks renames without edits; Git's fuzzy rename detection may also match "
                  "mildly edited files)")
        return None
    try:
        stage(args, rows)
        staged = [(xy, path) for xy, path in status(args, "no") if xy[0] != " "]
        if not staged:
            return "no changes"  # A change may have disappeared since the initial status.
        if any(xy in ("DD", "AU", "UD", "UA", "DU", "AA", "UU") for xy, _ in staged):
            raise CheckpointError("unmerged paths appeared during staging")
        moves = staged_moves(args)
        added = sum(xy[0] == "A" for xy, _ in staged) - len(moves)
        deleted = sum(xy[0] == "D" for xy, _ in staged) - len(moves)
        modified = len(staged) - added - deleted - 2 * len(moves)
        check_deletions(args, deleted + len(moves), tracked, lambda: len(moves))
        files = len(staged) - len(moves)
        message = commit_message(staged, line_counts(args) if files <= SUBJECT_MAX_FILES else {}, moves)
        # No interactive signing or hooks in an unattended checkpoint.
        git(args, "commit", "--no-gpg-sign", "-m", message)
        revision = os.fsdecode(output(args, "rev-parse", "--short", "HEAD")).strip()
        log(f"{revision} {message}")
        moved = f", {len(moves)} moved" if moves else ""
        return f"committed {revision} ({added} added, {modified} modified, {deleted} deleted{moved})"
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


def clock(seconds):
    """A Unix time as local date and time, e.g. "Dec 17 14:00"."""
    return datetime.fromtimestamp(seconds).strftime("%b %-d %H:%M")


def timestamp(value, default=None):
    """value if it is a usable Unix time, else default. The state files are
    JSON that anyone can edit, so their fields can't be trusted to be numbers."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 2 ** 33:
        return value
    return default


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
        if failing and now - timestamp(state.get("notified"), 0) < REMIND_AFTER:
            return
        since = timestamp(state.get("since"), now) if failing else now
        if failing:
            started = clock(since)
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


def read_json(path):
    """Return the JSON object stored at path, or {} if it is missing or unreadable."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record_check(path, error, result, *, now=None):
    """Remember when the last checkpoint ran and how it went, for status."""
    now = time.time() if now is None else now
    if error is None:
        record = {"time": now, "ok": True, "result": result}
    else:
        previous = read_json(path)
        since = timestamp(previous.get("failing_since"), now) if previous.get("ok") is False else now
        record = {"time": now, "ok": False, "result": str(error), "failing_since": since}
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(record) + "\n")
        tmp.replace(path)
    except OSError as exc:
        log(f"WARNING: could not save {path}: {exc}", error=True)


def write_json(path, data):
    """Replace the JSON file at path atomically."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data) + "\n")
    tmp.replace(path)


@contextlib.contextmanager
def checkpoint_lock():
    """Hold the lock that checkpoints hold while they run, waiting for any
    running checkpoint to finish."""
    HOME_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Waiting for the running checkpoint to finish...", flush=True)
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


class Pause(NamedTuple):
    since: float
    until: float | None  # None: until resumed
    reminded: float | None  # when the last "still paused" notification was shown


def read_pause(path, now=None):
    """The pause recorded at path, or None if there is none or it has expired.
    A file that can't be parsed still counts as a pause that lasts until
    resumed, since it was written to stop checkpoints."""
    now = time.time() if now is None else now
    try:
        modified = path.stat().st_mtime
    except FileNotFoundError:
        return None
    data = read_json(path)
    pause = Pause(timestamp(data.get("since"), modified), timestamp(data.get("until")),
                  timestamp(data.get("reminded")))
    return None if pause.until is not None and pause.until <= now else pause


def pause_duration(text):
    """Seconds in a duration such as 30m, 2h or 1d, for argparse."""
    match = re.fullmatch(r"([1-9][0-9]{0,3})([mhd])", text)
    if not match:
        raise argparse.ArgumentTypeError(f"invalid duration {text!r}: use a number and m, h or d, "
                                         "e.g. 30m, 2h or 1d")
    return int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]]


def pause_lines(pause):
    """Describe a pause: since when, until when."""
    until = "until resumed with commonplace resume" if pause.until is None else f"until {clock(pause.until)}"
    return [f"since {clock(pause.since)}, {until}", "scheduled checkpoints are skipped; manual ones still run"]


def pause_checkpoints(args):
    """Stop scheduled checkpoints, after any running checkpoint finishes."""
    now = time.time()
    with checkpoint_lock():
        current = read_pause(PAUSE, now)
        # Pausing again changes when it ends, not when checkpoints stopped, and
        # counts as a reminder: you know it is paused.
        record = {"since": current.since if current else now,
                  "until": None if args.duration is None else now + args.duration}
        if current:
            record["reminded"] = now
        write_json(PAUSE, record)
    lines = pause_lines(read_pause(PAUSE, now) or Pause(now, None, None))
    print(f"Auto-commits paused {lines[0]}")
    print(f"({lines[1]})")


def resume_checkpoints(args):
    """Lift a pause, after any running checkpoint finishes."""
    with checkpoint_lock():
        paused = read_pause(PAUSE) is not None
        PAUSE.unlink(missing_ok=True)  # also removes an expired pause
    print("Auto-commits resumed" if paused else "Auto-commits were not paused")


def remind_paused(path, pause, *, send=notify, now=None):
    """Notify once a day while scheduled checkpoints stay paused. Call with the
    checkpoint lock held, so resume can't remove the pause meanwhile."""
    now = time.time() if now is None else now
    if now - (pause.reminded or pause.since) < REMIND_AFTER:
        return
    if not send(f"Auto-commits paused since {clock(pause.since)}; run 'commonplace resume' to restart them."):
        return  # Leave the record alone so the next run tries again.
    try:
        write_json(path, {**pause._asdict(), "reminded": now})
    except OSError as exc:
        log(f"WARNING: could not save {path}: {exc}", error=True)


PLIST = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def launchctl(*command):
    return subprocess.run(["/bin/launchctl", *command], capture_output=True, text=True, timeout=30)


def parse_job(text):
    """The top-level "key = value" fields of launchctl print's description of
    a job, e.g. {"state": "not running", "runs": "50", "run interval": "3600 seconds"},
    plus "calendar": the StartCalendarInterval entries, e.g. [{"Minute": 0}], if any.
    Its format isn't a stable interface, so every field is optional."""
    fields = {}
    triggers = []
    triggers_block = False  # inside "event triggers = {"
    trigger = None  # the event trigger being read
    for line in text.splitlines():
        if line.startswith("\t") and not line.startswith("\t\t") and " = " in line:
            key, value = line[1:].split(" = ", 1)
            if value != "{":  # a nested block, such as the arguments
                fields[key] = value
            triggers_block = key == "event triggers"
        elif not line.startswith("\t\t"):
            triggers_block = False
        elif not triggers_block:
            continue
        elif re.fullmatch(r"\t\t[^\t].* => \{", line):
            trigger = {"stream": None, "descriptor": {}}
            triggers.append(trigger)
        elif trigger and (match := re.fullmatch(r"\t\t\tstream = (.*)", line)):
            trigger["stream"] = match[1]
        elif trigger and (match := re.fullmatch(r'\t\t\t\t"(\w+)" => ([0-9]+)', line)):
            trigger["descriptor"][match[1]] = int(match[2])
    calendar = [t["descriptor"] for t in triggers if t["stream"] == CALENDAR_STREAM]
    if calendar:
        fields["calendar"] = calendar
    return fields


def job_info():
    """launchd's record of the job (see parse_job), or None if it isn't loaded."""
    result = launchctl("print", f"gui/{os.getuid()}/{LABEL}")
    return None if result.returncode else parse_job(result.stdout)


def job_loaded():
    return job_info() is not None


def job_interval(job):
    """The job's run interval in seconds as launchd has it, or None."""
    match = re.fullmatch(r"([0-9]+) seconds?", job.get("run interval", ""))
    return int(match[1]) if match and int(match[1]) > 0 else None


def job_minute(job):
    """The minute of each hour the job runs at, if launchd has it scheduled
    hourly by the calendar, as install does; else None."""
    match job.get("calendar"):
        case [{"Minute": int(minute)} as entry] if len(entry) == 1 and 0 <= minute < 60:
            return minute
    return None


def job_period(job):
    """Roughly how many seconds apart the job's scheduled runs are, or None."""
    return job_interval(job) or (INTERVAL if job_minute(job) is not None else None)


def next_run(minute, after):
    """The first time after the Unix time after that falls at minute past an hour."""
    run = datetime.fromtimestamp(after).replace(minute=minute, second=0, microsecond=0)
    if run.timestamp() <= after:
        run += timedelta(hours=1)
    return run.timestamp()


def job_lines(job, present):
    """Describe the loaded job from launchd's own record: its schedule, then
    how many times it ran and how the last run ended."""
    when = []
    interval, minute = job_interval(job), job_minute(job)
    if minute is not None:
        when.append("every hour " + ("on the hour" if minute == 0 else f"at :{minute:02d}"))
    elif job.get("calendar"):
        when.append("on a calendar schedule")
    if interval:
        every = duration(interval)
        when.append("every " + (every[2:] if every.startswith("1 ") else every))
    if "runatload" in job.get("properties", "").split(" | "):
        when.append("at login")
    schedule = "runs " + " and ".join(when) if when else "no schedule found"
    if job.get("state") == "running":
        schedule += " (running now)"
    if present:
        lines = [f"loaded; {schedule}"]
    else:
        lines = ["loaded but its plist is missing; it will not come back after logout", schedule]
    history = []
    runs = job.get("runs")
    if runs is not None:
        history.append({"0": "has not run", "1": "ran once"}.get(runs, f"ran {runs} times")
                       + " since it was loaded")
    if "last exit code" in job:
        history.append(f"last exit code {job['last exit code']}")
    if history:
        lines.append("; ".join(history))
    return lines


def launch_agent_config():
    # No paths here: the job reads the working tree and Git directory from CONFIG.
    return {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "checkpoint", "--notify"],
        "StartCalendarInterval": {"Minute": MINUTE},
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
    }


def rules_description(rules_from_worktree):
    """Lines saying where ignore and attribute rules come from: the Git repo,
    then the working tree."""
    if rules_from_worktree:
        return ["Git repo (info/exclude and info/attributes)",
                "working tree (.gitignore and .gitattributes files)"]
    return ["Git repo only (info/exclude and info/attributes)",
            ".gitignore and .gitattributes are untrusted and have no effect"]


def install(args):
    if sys.platform != "darwin":
        raise CheckpointError("LaunchAgents are supported only on macOS")
    resolve_paths(args)
    verify_repo(args)
    plist = launch_agent_config()
    text = config_text(args.work_tree, args.git_dir, args.rules_from_worktree)
    if args.show:
        print(f"# {CONFIG}")
        sys.stdout.write(text)
        print(f"\n# {PLIST}")
        sys.stdout.write(plistlib.dumps(plist).decode())
        return
    if PLIST.exists() or job_loaded():
        raise CheckpointError(f"{LABEL} is already installed; run uninstall first")
    # Write the config before starting the job: its first run happens immediately.
    HOME_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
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
    first, *more = rules_description(args.rules_from_worktree)
    print(f"  rules from: {first}")
    for line in more:
        print(f"              {line}")
    print(f"  plist:      {PLIST}")
    print("  runs:       now, then every hour on the hour and at each login")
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


def duration(seconds):
    """A whole number of days, hours or minutes if it is one, e.g. "1 hour", "90 minutes"."""
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        if seconds >= size and seconds % size == 0:
            n = seconds // size
            return f"{n} {unit}{'' if n == 1 else 's'}"
    return f"{seconds} seconds"


def span(seconds):
    """A length of time in its largest whole unit, e.g. "22 minutes"."""
    seconds = max(1, int(seconds))
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'' if n == 1 else 's'}"


def ago(seconds):
    return "just now" if int(seconds) <= 0 else f"{span(seconds)} ago"


def until(seconds):
    """A time to come, in minutes rounded up, so it agrees with clock times
    shown to the minute: at 14:00:14, 15:00 is "in 1 hour", not 59 minutes."""
    return f"in {span(math.ceil(seconds / 60) * 60)}"


def tilde(path):
    """Show a path under the home folder as ~/..."""
    try:
        return "~/" + str(Path(path).relative_to(Path.home()))
    except ValueError:
        return str(path)


def human_size(kib):
    for unit in ("KiB", "MiB", "GiB"):
        if kib < 1024 or unit == "GiB":
            return f"{kib} {unit}" if unit == "KiB" else f"{kib:.1f} {unit}"
        kib /= 1024


# Status marks and ANSI colours for each kind of pending change. The marks match
# the counts in commit subjects, e.g. "5 files (+2 ~3 -0)"; a move is listed
# "> old -> new", as subjects show it.
CHANGE_STYLES = {"added": ("+", "32"), "modified": ("~", "33"), "deleted": ("-", "31"),
                 "moved": (">", "36")}


def paint(text, code, color):
    return f"\x1b[{code}m{text}\x1b[0m" if color else text


def printable(path):
    """The path with control characters escaped, so it stays on one line and
    can't send the terminal escape sequences."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in path)


def move_target(old, new):
    """The new path of a move, shortened to its name when the folder is the
    same; a path in another folder stays whole, so it can't be read as relative
    to the old one."""
    folder, _, name = new.rpartition("/")
    return name if folder == old.rpartition("/")[0] else new


def pending_changes(args, color=False):
    """Describe what the next checkpoint would commit, or why it would refuse:
    a summary, then any warning and a line for each changed path (the first
    STATUS_MAX_FILES).
    A file moved without edits counts once, as moved, as in the commit."""
    rows = changes(args)
    moves = unstaged_moves(args, rows)
    moved = {path for pair in moves for path in pair}
    files = [("moved", f"{printable(old)} -> {printable(move_target(old, new))}") for old, new in moves]
    for xy, path in rows:
        if xy == "AD" or path in moved:
            continue  # "AD": staged as new, then deleted, so nothing to commit.
        kind = "added" if xy == "??" or xy[0] == "A" else "deleted" if "D" in xy else "modified"
        files.append((kind, printable(path)))
    counts = {kind: sum(k == kind for k, _ in files) for kind in CHANGE_STYLES}
    pending = ", ".join(paint(f"{n} {kind}", CHANGE_STYLES[kind][1], color)
                        for kind, n in counts.items() if n) or "none"
    files.sort(key=lambda file: file[1])
    lines = []
    if any(xy != "??" and xy[0] != " " for xy, _ in rows):
        lines.append("WARNING: the index has staged changes, so checkpoints will refuse until they are resolved")
    lines += [paint(f"{CHANGE_STYLES[kind][0]} {path}", CHANGE_STYLES[kind][1], color)
             for kind, path in files[:STATUS_MAX_FILES]]
    if len(files) > STATUS_MAX_FILES:
        lines.append(f"  ...and {len(files) - STATUS_MAX_FILES} more")
    return pending, lines


def message_lines(message):
    """Split a "first; then; then" message into its parts: the first, then the
    rest indented under it."""
    parts = [part.strip() for part in re.split(r"; |\n", str(message)) if part.strip()]
    return parts[:1] + ["  " + part for part in parts[1:]]


def show_status(args):
    def field(label, value, *more):
        """Print a labelled value, the labels right-aligned on their colons, then
        any more lines aligned under the value."""
        print(f"{label + ':':>17} {value}")
        for line in more:
            print(f"{'':>17} {line}")

    try:
        config = read_config()
    except CheckpointError as exc:
        config = None
        field("Working tree", *message_lines(exc))
    else:
        if config is None:
            field("Working tree", "not configured; record one with commonplace install --work-tree DIR")
    if config:
        work_tree, git_dir, rules_from_worktree = config
        field("Working tree", tilde(work_tree))
        field("Git repo", tilde(git_dir))
        field("Rules allowed in", *rules_description(rules_from_worktree))

    job = job_info()
    loaded, present = job is not None, PLIST.exists()
    if loaded:
        field("LaunchAgent", *job_lines(job, present))
    elif present:
        field("LaunchAgent", "installed but not loaded; launchd will start it at next login")
    else:
        field("LaunchAgent", "not installed")

    try:
        paused = read_pause(PAUSE)
    except OSError as exc:
        paused = None
        field("Paused", f"unknown: {exc}")
    else:
        if paused:
            field("Paused", *pause_lines(paused))

    last = read_json(LAST_CHECK)
    checked = timestamp(last.get("time"))
    # The job records every run, even with no changes, so an old record means it
    # isn't running. launchd skips runs while the Mac sleeps and catches up on
    # wake, so a long sleep can explain it until the next run.
    stale = []
    stale_after = STALE_RUNS * ((job_period(job) if loaded else None) or INTERVAL)
    if loaded and checked is not None and time.time() - checked > stale_after:
        stale = message_lines(f"WARNING: no check in over {duration(stale_after)}; the job may "
                              "have stopped running (normal just after the Mac wakes from a long sleep)")
    if checked is None:
        field("Last check", "none recorded yet")
    elif last.get("ok") is True:
        field("Last check", f"{ago(time.time() - checked)}, {last.get('result')}", *stale)
    else:
        since = timestamp(last.get("failing_since"), checked)
        failing = (f" (failing since {clock(since)})"
                   if since < checked else "")
        # Mark and indent the reason, so it reads as why that check failed, not
        # as current state; "ERROR:" matches how the log shows it.
        reason = message_lines(f"ERROR: {last.get('result')}")
        field("Last check", f"{ago(time.time() - checked)}, failed{failing}:",
              *("    " + line for line in reason), *stale)
        field("Log", tilde(LOG))
    minute = job_minute(job) if loaded else None
    if minute is not None:
        now = time.time()
        if paused and paused.until is None:
            field("Next checkpoint", "the first hour after you resume")
        else:
            # The first scheduled run once any pause has ended.
            run = next_run(minute, max(now, paused.until - 1) if paused else now)
            note = ", after the pause ends" if paused else ""
            field("Next checkpoint", f"{datetime.fromtimestamp(run).strftime('%H:%M')} "
                                     f"({until(run - now)}){note}")

    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    def section(heading, lines):
        print(f"\n{heading}")
        for line in lines:
            print(f"  {line}")

    git_path = shutil.which("git")
    if not config or not git_path:
        if config:
            section("Pending changes: unknown", ["git not found"])
        return
    repo = argparse.Namespace(git=git_path, work_tree=work_tree, git_dir=git_dir,
                              rules_from_worktree=rules_from_worktree)
    try:
        verify_repo(repo)
        summary, pending = pending_changes(repo, color)
    except CheckpointError as exc:
        summary, pending = "unknown", message_lines(exc)

    def git_dir_output(*command):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        result = subprocess.run([git_path, "--git-dir", str(git_dir), *command],
                                capture_output=True, text=True, env=env, timeout=GIT_TIMEOUT)
        return result.stdout if result.returncode == 0 else None

    counts = git_dir_output("count-objects", "-v")
    if counts:
        sizes = dict(line.split(": ", 1) for line in counts.splitlines() if ": " in line)
        field("Repository size", human_size(int(sizes.get("size", 0)) + int(sizes.get("size-pack", 0))))
    # What the next checkpoint would commit, then what the last ones did.
    section(f"Pending changes: {summary}", pending)
    history = git_dir_output("log", "-n", "5", "--graph", f"--color={'always' if color else 'never'}",
                             "--format=%C(yellow)%h%C(reset) %s %C(dim)(%cr)%C(reset)")
    if history:
        section("Recent commits:", history.splitlines())

def show_commit(args):
    """Show a commit with git show, by replacing this process with Git, so the
    pager, colours, Ctrl-C and exit status are Git's own."""
    resolve_paths(args)
    if not args.rules_from_worktree:
        use_git_dir_rules(args)  # diffs then ignore the working tree's .gitattributes
    # --end-of-options and "--" make the revision only a revision, never an
    # option or a path.
    argv, env = git_command(args, "show", "--end-of-options", args.revision, "--")
    if "GIT_PAGER" in os.environ:
        env["GIT_PAGER"] = os.environ["GIT_PAGER"]  # a display preference, safe to keep
    sys.stdout.flush()
    os.execve(argv[0], argv, env)


def show_diff(args):
    """Show what the next checkpoint would commit, as a diff from the latest
    checkpoint, through Git's pager; return Git's exit status.

    Git works on a throwaway copy of the index, where new files are marked
    intent-to-add so git diff shows them in full. The real index is never
    written, and no file contents are stored: add -N records only the empty
    file's object, once. Unlike show, Git runs as a child process, so the
    copy can be deleted when it exits.
    """
    resolve_paths(args)
    if not args.rules_from_worktree:
        use_git_dir_rules(args)  # diffs then ignore the working tree's .gitattributes
    with tempfile.TemporaryDirectory(prefix="commonplace-diff-") as temp:
        # Git replaces the index by renaming a new file over it, so the copy is
        # always one whole version, even if a checkpoint is running. copy2 keeps
        # its modification time, which Git compares with files' to catch ones
        # changed, without changing size, just after the index was written.
        index = args.git_dir / "index"
        args.index_file = Path(temp) / "index"
        if index.exists():
            shutil.copy2(index, args.index_file)
        rows = changes(args)  # the same choice of new files a checkpoint makes
        try:
            check_nested_repos(rows)
        except CheckpointError as exc:
            print(f"Not shown: {exc}", file=sys.stderr)
        # Literal pathspecs, so a name like "*.md" matches only itself; --force,
        # since changes() has applied the ignore rules (with git-dir-only rules,
        # without the working tree's .gitignore, which git add would apply).
        new = b"".join(b":(literal)" + os.fsencode(path) + b"\0"
                       for xy, path in rows if xy == "??" and not path.endswith("/"))
        if new:
            git(args, "add", "--intent-to-add", "--force", "--pathspec-from-file=-",
                "--pathspec-file-nul", input=new)
        if git(args, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode == 0:
            base = "HEAD"
        else:  # no checkpoint yet: everything is new
            base = os.fsdecode(output(args, "hash-object", "-t", "tree", "--no-filters", "/dev/null")).strip()
        argv, env = git_command(args, "diff", base, "--")
        if "GIT_PAGER" in os.environ:
            env["GIT_PAGER"] = os.environ["GIT_PAGER"]  # a display preference, safe to keep
        sys.stdout.flush()
        sys.stderr.flush()
        process = subprocess.Popen(argv, env=env)
        # Ctrl-C reaches Git and its pager, which handle it; wait for them, so
        # the copy outlives Git and the prompt returns only after the pager.
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            code = process.wait()
        finally:
            signal.signal(signal.SIGINT, previous)
    return code if code >= 0 else 128 - code  # killed by a signal: as a shell reports it


def print_work_tree(args):
    config = read_config()
    if config is None:
        raise CheckpointError(f"no working tree configured in {CONFIG}; "
                              "record one with commonplace install --work-tree DIR")
    print(config.work_tree)


def is_configured_repo(args):
    """Whether args name the configured repository, or none is configured yet."""
    try:
        config = read_config()
    except CheckpointError:
        return False
    return config is None or (config.work_tree, config.git_dir) == (args.work_tree, args.git_dir)


def run(args):
    # Only the configured repository's results are recorded and notified, so a
    # one-off checkpoint of another folder can't hide its failures. Paths from
    # the config are that repository, even if resolving them failed.
    configured = args.work_tree is None
    error = result = paused = None
    with contextlib.ExitStack() as stack:
        try:
            resolve_paths(args)
            if not args.git_dir.is_dir():
                raise CheckpointError("Git directory is missing")
            HOME_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock = stack.enter_context(LOCK.open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if args.dry_run:
                    log("Another checkpoint is running; skipped")
                return 0  # Not a result, so it doesn't change the failure state.
            # A pause stops scheduled runs (the LaunchAgent passes --notify);
            # manual checkpoints still run.
            if args.notify and not args.dry_run and (configured or is_configured_repo(args)):
                paused = read_pause(PAUSE)
            if paused:
                remind_paused(PAUSE, paused)
                result = "skipped: auto-commits are paused"
            else:
                result = checkpoint(args)
        except (CheckpointError, OSError) as exc:
            log(f"ERROR: {exc}", error=True)
            error = exc
        except Exception as exc:  # A bug in this script shouldn't fail silently either.
            log(f"ERROR: unexpected {type(exc).__name__}: {exc}", error=True)
            traceback.print_exc()
            error = exc
        # Still holding the lock (if it was taken), so a checkpoint that starts
        # now can't record its result before this one's. A dry run proves
        # nothing about staging and committing, so it records nothing either.
        if not args.dry_run and (configured or is_configured_repo(args)):
            record_check(LAST_CHECK, error, result)
            if args.notify and not paused:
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
                       help="its Git directory (default: the one the working tree's .git refers to)")
    paths.add_argument("--no-rules-from-worktree", dest="rules_from_worktree", action="store_false",
                       help="ignore .gitignore and .gitattributes files in the working tree; only the "
                            "Git directory's info/exclude and info/attributes decide what is checkpointed "
                            f"and how. install saves this in the config as rules-from = {RULES_FROM_GIT_DIR}, "
                            "so manual checkpoints of that working tree use it too")

    checkpoint_parser = commands.add_parser(
        "checkpoint", parents=[paths], help="take a checkpoint now",
        description="Commit any changes in the working tree as a checkpoint.")
    checkpoint_parser.add_argument("-n", "--dry-run", action="store_true", help="show changes without staging or committing")
    checkpoint_parser.add_argument("--allow-large-deletions", action="store_true",
                            help="manual override for intentional bulk deletions")
    checkpoint_parser.add_argument("--notify", action="store_true",
                            help="show a macOS notification when checkpoints start failing, daily while they "
                            "keep failing, and when they recover; the LaunchAgent uses this, and a pause "
                            "skips only runs with it")

    install_parser = commands.add_parser(
        "install", parents=[paths], help="install and start the hourly LaunchAgent",
        description=f"Record the working tree in {CONFIG}, write {PLIST} and start it with "
                    "launchctl bootstrap. It runs immediately, then every hour on the hour and at each "
                    "login; if the Mac is asleep on the hour, it runs when it wakes.")
    install_parser.add_argument("--show", action="store_true",
                                help="print the config and plist without writing or installing anything")

    commands.add_parser(
        "uninstall", help="stop the LaunchAgent and remove its plist",
        description="Stop the job with launchctl bootout and delete its plist. "
                    "The config, Git history, log and notification state are kept.")

    commands.add_parser(
        "status", help="show config, schedule, last check, pending changes and commits",
        description="Report the working tree, its Git directory and where rules come from; the "
                    "LaunchAgent's schedule and runs, as launchd has them; the last check and its "
                    "result; what the next checkpoint would commit; the repository's size; and the "
                    "most recent commits. Running commonplace with no command shows the same.")

    show_parser = commands.add_parser(
        "show", parents=[paths], help="show a commit: its message and changes",
        description="Show a commit with git show, as Git would in the working tree: by default "
                    "the latest checkpoint, else the one named, e.g. a hash from status's recent "
                    "commits, or HEAD~1 for the one before the latest.")
    show_parser.add_argument("revision", nargs="?", default="HEAD",
                             help="any Git revision (default: HEAD)")

    commands.add_parser(
        "diff", parents=[paths], help="show what the next checkpoint would commit, as a diff",
        description="Show the changes since the latest checkpoint, as git diff would, including "
                    "new files in full: what the next checkpoint would commit. Nothing is staged.")

    pause_parser = commands.add_parser(
        "pause", help="stop scheduled checkpoints until resumed",
        description="Stop scheduled checkpoints, until you run resume or for the time given; "
                    "manual checkpoints still run. Any checkpoint already running finishes first, "
                    "so once this returns none is running. While paused, the scheduled job shows a "
                    "macOS notification once a day.")
    pause_parser.add_argument("duration", nargs="?", type=pause_duration,
                              help="how long to pause, e.g. 30m, 2h or 1d (default: until resumed)")

    commands.add_parser(
        "resume", help="restart scheduled checkpoints",
        description="Lift a pause; the next scheduled checkpoint runs as usual.")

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
    if args.command in ("uninstall", "status", "pause", "resume", "worktree"):
        handler = {"uninstall": uninstall, "status": show_status, "pause": pause_checkpoints, "resume": resume_checkpoints,
                   "worktree": print_work_tree}[args.command]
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
        handler = {"show": show_commit, "diff": show_diff}.get(args.command, install)
    try:
        return handler(args) or 0  # only diff returns a status of its own
    except (CheckpointError, OSError, subprocess.TimeoutExpired) as exc:
        log(f"ERROR: {exc}", error=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
