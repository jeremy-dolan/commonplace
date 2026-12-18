# commonplace

commonplace maintains a revision history of a directory by automatically
recording Git checkpoints every hour, on the hour, so changes
can be reviewed and reverted. It was designed to back up and track edits to my
personal knowledge base (a collection of Markdown files shared with multiple AI
agents via Google Drive), but works on any directory.

Python 3.9+ and Git (2.41+ to [take rules from the Git directory
only](#where-rules-come-from)); no
third-party dependencies. The scheduler is macOS launchd.

## Quick start

```sh
# Once: create the repository, put the tool on your PATH, review the first
# snapshot, then schedule it.
mkdir -p -m 700 ~/.commonplace && mkdir -p ~/.local/bin
git init --separate-git-dir ~/.commonplace/repo.git ~/Cloud/'Google Drive'/Commonplace
ln -s ~/code/commonplace/commonplace.py ~/.local/bin/commonplace
commonplace checkpoint --work-tree ~/Cloud/'Google Drive'/Commonplace --no-rules-from-worktree --dry-run
commonplace install --work-tree ~/Cloud/'Google Drive'/Commonplace --no-rules-from-worktree

# Day to day: no options needed.
commonplace status                  # is it installed and working?
commonplace checkpoint              # take a checkpoint now
commonplace checkpoint -n           # see what would be committed (--dry-run)
commonplace show                    # inspect the latest checkpoint
commonplace show HEAD~1             # ...or any other commit
commonplace diff                    # see changes since the latest checkpoint
commonplace pause                   # stop scheduled checkpoints (or: pause 2h)
commonplace resume                  # ...and restart them

# To stop the hourly job (keeps history and config):
commonplace uninstall
```

Running `commonplace` with no command shows the same report as
`commonplace status`; `commonplace --help` lists the commands.

## Setup

These steps happen once.

**1. Create the repository.** The directory must be the top level of a Git
working tree, and a Git identity must be configured (your global one is fine).
The tool doesn't create the repository. Both ordinary repositories and
repositories with a separate Git directory are supported.

For a directory managed by a cloud sync service, a separate Git directory is
recommended, to keep the repository's internals and revision history outside
the synchronized directory. A sync service can copy a repository mid-commit or
create conflicting copies of its files, corrupting it. And history kept inside
the directory is only as safe as the directory: whatever deletes or damages the
files (a sync error, a careless agent, a compromised account) can take the
history with it, and anyone the folder is shared with can read every past
version, including deleted content. Kept outside, the history is an independent
backup and security checkpoint. For example:

```sh
mkdir -p -m 700 ~/.commonplace
git init --separate-git-dir ~/.commonplace/repo.git ~/Cloud/'Google Drive'/Commonplace
```

`git init` doesn't create the Git directory's parent, so `mkdir` does, readable
only by you since the history includes every past version of every file. For
an existing `~/.commonplace`, run `chmod 700 ~/.commonplace`. The `git init`
leaves a small `.git` file in the working tree pointing to the Git directory,
which the tool follows to find it.

**2. Link the script onto your `PATH`** as `commonplace` (here `~/.local/bin`):

```sh
mkdir -p ~/.local/bin
ln -s ~/code/commonplace/commonplace.py ~/.local/bin/commonplace
```

The link runs the script with the first `python3` on your `PATH`.

**3. Exclude what you don't want checkpointed.** Edit `info/exclude` in the
Git directory (here `~/.commonplace/repo.git/info/exclude`) to add local-only
ignore patterns.
Suggested starting point (adjust to your needs):

```gitignore
.DS_Store
*.pdf
*.zip
*.tmp
```

These patterns only exclude untracked files. If a PDF is already tracked, it
will still be checkpointed; removing it from the index does not erase its past
versions. Other binary types are not automatically excluded.

For a synced or shared folder, use `--no-rules-from-worktree` in the next two
steps, so that `info/exclude` is the only source of ignore rules: `.gitignore`
files in the folder have no effect (see [Where rules come from](#where-rules-come-from)).

**4. Review the first snapshot.** Until `install` has recorded the working
tree, commands need `--work-tree`:

```sh
wt=~/Cloud/'Google Drive'/Commonplace
commonplace checkpoint --work-tree "$wt" --no-rules-from-worktree --dry-run
```

A dry run lists changes but does not stage or commit them, showing a moved
file as `R  'old' -> 'new'`. Only files moved with identical content are shown
this way. Git records no renames in a commit: `git log`, `git diff` and
`git status` detect them when they show changes, and they also pair files
that were moved and edited, so they may show more renames than the dry run.
A dry run still checks repository identity, the lock, and deletion
safeguards. Adjust the excludes until the list looks right.

**5. Install the hourly job.** Preview what it will write first if you like;
`--show` changes nothing:

```sh
commonplace install --work-tree "$wt" --no-rules-from-worktree --show
commonplace install --work-tree "$wt" --no-rules-from-worktree
```

`install` does three things:

- records the working tree, its Git directory and where rules come from in
  `~/.commonplace/config`, which every command reads from then on;
- writes `~/Library/LaunchAgents/net.jeremydolan.commonplace.checkpoint.plist`;
- starts it with `launchctl bootstrap`, so the first checkpoint runs
  immediately. After that it runs every hour on the hour, and at each login.
  If the Mac is asleep on the hour, launchd runs it once when it wakes.

It prints what it installed, refuses if the job is already installed, and
removes the plist again if launchd won't start it.

The plist contains only absolute paths to Python and this script (the real
file, not the link); the job reads the working tree and Git directory from the
config on every run. The Python is the one that ran `install`, which through
the link is the first `python3` on your `PATH` (e.g. Homebrew's). For the job to
use a different Python, such as Apple's, which Homebrew upgrades don't affect,
run `install` with it directly:

```sh
/usr/bin/python3 ~/code/commonplace/commonplace.py install --work-tree "$wt" --no-rules-from-worktree
```

Do not move the script or remove that Python installation while the job is
installed. If macOS denies the job access to the synced folder, inspect the log
and resolve the relevant filesystem permission; no blanket permissions are
automatically granted.

## Everyday use

Once installed, the job runs by itself. Clean runs produce no log output, and
you only hear from it if something goes wrong (see
[Failure notifications](#failure-notifications)).

Check on it:

```sh
commonplace status
```

```text
    Working tree: ~/Cloud/Google Drive/Commonplace
        Git repo: ~/.commonplace/repo.git
Rules allowed in: Git repo only (info/exclude and info/attributes)
                  .gitignore and .gitattributes are untrusted and have no effect
     LaunchAgent: loaded; runs every hour on the hour and at login
                  ran 50 times since it was loaded; last exit code 0
      Last check: 22 minutes ago, no changes
 Next checkpoint: 13:00 (in 38 minutes)
 Repository size: 2.4 MiB

Pending changes: 1 added, 1 modified, 1 moved
  + Areas/Home/Maintenance history.md
  ~ Resources/Journals/Film Log.md
  > Projects/Home Reconfiguration/Room measurements.md -> Room and furniture measurements.md

Recent commits:
  * 3f9c2a1 Film Log.md (+3 -1) (14 minutes ago)
  * 8b07d4e 5 files (+2 ~3 -0) (2 hours ago)
  * c41e6b9 Reading Log.md (+12), -Draft.md (-40) (5 hours ago)
  * 07a2f5d +Kevin MacLeod.md (+18) (22 hours ago)
  * e95b318 4 files (+0 ~4 -0) (2 days ago)
```

The LaunchAgent line comes from launchd itself (`launchctl print`): the
schedule it actually has loaded, how many times it has run since it was loaded
(usually since login), and the last run's exit code. The last check is the
most recent checkpoint run of the configured working tree, scheduled or manual
(dry runs and one-off checkpoints of other folders don't count). If it failed,
status shows the error, how long checkpoints have been failing, and where the
log is. If the job is loaded but nothing has run for over three of its
intervals, status warns that it may have stopped; that is normal just after the
Mac wakes from a long sleep, until the next run. The next checkpoint is the
next hour on the hour, or the first one after a pause ends; a manual checkpoint
doesn't change it. Pending changes
are what the next checkpoint would commit, counted and then listed (the first
ten, marked + added, ~ modified, - deleted, > moved), with a warning if staged
changes in the index will make it refuse. As in the commit, a file moved or
renamed without edits counts once, as moved; a move within its folder shows
just the new name.

Inspect a checkpoint, with its full diff, through Git's pager. With no
argument it shows the latest; otherwise give any Git revision, such as a hash
from the recent commits above:

```sh
commonplace show
commonplace show HEAD~1
commonplace show 8b07d4e
```

This runs `git show` on the configured repository, so your Git settings for
colour, pager and diffs apply. With rules from the Git directory only, the
working tree's `.gitattributes` has no effect on the diff here either.

See what has changed since the latest checkpoint, as a diff, also through
Git's pager:

```sh
commonplace diff
```

Unlike a plain `git diff`, this includes new files in full, chosen by the same
rules as checkpoints: it shows what the next checkpoint would commit.

Take a checkpoint now, for example before a big reorganization, or preview one:

```sh
commonplace checkpoint
commonplace checkpoint --dry-run
```

A manual checkpoint prints its result and errors in the terminal. To trigger
the scheduled job itself instead, or for more detail on it:

```sh
launchctl kickstart "gui/$(id -u)/net.jeremydolan.commonplace.checkpoint"
launchctl print "gui/$(id -u)/net.jeremydolan.commonplace.checkpoint"
tail -f ~/.commonplace/checkpoint.log
```

Pause scheduled checkpoints, for example while you restore or reorganize files
and check the result before it is recorded:

```sh
commonplace pause                   # until you resume
commonplace pause 2h                # or for a while: 30m, 2h, 1d
commonplace resume
```

If a checkpoint is running, `pause` waits for it to finish, so once it returns
nothing will commit behind your back. The job keeps its schedule but skips the
checkpoint, and status shows the pause and "skipped" as the last check. Manual
`commonplace checkpoint` still works while paused, so you can record the
result yourself once it looks right. Pausing again changes when the pause ends
but not when it started. While paused, the job shows a macOS notification once
a day, so a forgotten pause doesn't quietly stop your history. A pause is kept
in `~/.commonplace/paused.json`; deleting that file resumes too.

Print the configured working tree, for use in aliases and scripts:

```sh
commonplace worktree
alias cdc='cd "$(commonplace worktree)"'
open "$(commonplace worktree)"      # in Finder
```

## Changing or removing the job

The config holds three settings in `[commonplace]`: `work-tree`, `git-dir` and
`rules-from`. Every command refuses a config with any other setting or
section, so a misspelled one can't silently fall back to its default.

- **Checkpoint a different folder:** edit `~/.commonplace/config`. The next run
  uses it. Each run checks that the working tree's `.git` still refers to the
  recorded Git directory, so update both together.
- **Change where rules come from:** set `rules-from` to `git-dir-only` or
  `git-dir-and-worktree` in `~/.commonplace/config`. The next run uses it.
- **Use a different Python, or after moving this project:** run
  `commonplace uninstall`, then `commonplace install` again (no options needed,
  since the config is kept).
- **Stop it for a while:** `commonplace pause`, then `commonplace resume` (see
  [Everyday use](#everyday-use)).
- **Stop it:** `commonplace uninstall` stops the job with `launchctl bootout`
  and deletes the plist. It leaves the config, Git history, log and
  notification state in place.

## Where rules come from

By default, checkpoints follow normal Git rules, which include `.gitignore`
and `.gitattributes` files in the working tree. In a synced or shared folder,
anyone who can write there can use those files to change the history: a
`.gitignore` can keep new files out of every checkpoint without any error, and
a `.gitattributes` can make Git store converted content (different line
endings or text encoding, or the output of a configured filter) instead of
the files' actual bytes.

With `--no-rules-from-worktree` (`rules-from = git-dir-only` in the config),
only rules kept in the Git directory apply:

- Untracked files are chosen by `info/exclude` alone and staged with
  `git update-index`, which applies no ignore rules. `.gitignore` files in the
  folder are checkpointed like any other file, but have no effect.
- Attributes come only from `info/attributes`; Git is run with
  `--attr-source` pointing at an empty tree, so `.gitattributes` files in the
  folder have no effect.

Git never reads those files from the working tree, so there is no check that
could be raced: adding one just before a checkpoint and removing it just after
changes nothing. A global ignore file (`core.excludesFile`) is not used either,
so put every exclusion in `info/exclude`. Other global Git configuration, such
as `core.attributesFile` or `core.autocrlf`, still applies.

`install` saves the setting in the config, and a manual checkpoint of that
working tree takes rules from the Git directory only even without the option,
so it records the same files the scheduled job does.

Taking rules from the Git directory only needs a Git directory outside the
working tree (otherwise its rules would be in the folder too) and Git 2.41 or
later. It doesn't make the folder trustworthy: anyone who can write there can
still change or delete files, and checkpoints faithfully record that. What it
removes is their ability to change *what is recorded*.

## Where things live

| Path | What |
| --- | --- |
| `~/.commonplace/config` | Working tree, Git directory and rules setting, written by `install`; safe to edit |
| `~/.commonplace/checkpoint.log` | Output of scheduled runs (append-only, not rotated) |
| `~/.commonplace/checkpoint-state.json` | Failure-notification state |
| `~/.commonplace/paused.json` | A pause from `commonplace pause`; deleting it resumes |
| `~/.commonplace/last-check.json` | When the last checkpoint ran and how it went, for `status` |
| `~/.commonplace/checkpoint.lock` | Prevents overlapping checkpoints |
| `~/.commonplace/repo.git` | The Git directory, if you create it there as above |
| `~/Library/LaunchAgents/net.jeremydolan.commonplace.checkpoint.plist` | The hourly job, written by `install` |

`--work-tree` and `--git-dir` override the config for a single `checkpoint` or
`install`. The tool uses the `git` found on `PATH`; under launchd that is
`/usr/bin/git`.

## Failure notifications

The LaunchAgent runs the script with `--notify`, so a failing scheduled
checkpoint doesn't go unnoticed. It shows a macOS notification when checkpoints
start failing, once a day while they keep failing, and once when they recover.
Successful runs stay silent. Manual runs don't notify unless you pass `--notify`
to `checkpoint`, because their errors already appear in the terminal. Dry runs
and checkpoints of folders other than the configured one never notify.

`~/.commonplace/checkpoint-state.json` records whether the last result was a
failure and when you were last notified. Deleting it is safe; the next failure
will notify again. If a notification can't be delivered, the state is left
unchanged so the next run tries again.

While checkpoints are [paused](#everyday-use), scheduled runs show a
notification instead once the pause is a day old, and once a day after that,
until you resume. Failures aren't tracked while paused, since nothing runs.

Notifications come from `osascript`, so macOS lists them under Script Editor
in System Settings → Notifications. Make sure they are allowed there. To check:

```sh
osascript -e 'display notification "test" with title "Commonplace checkpoint"'
```

## Checkpoint behavior

- Uses the existing Git repository; no second working copy.
- Commits added, modified and deleted paths using the local Git identity.
  When three or fewer files changed, the subject lists them with their
  inserted and deleted lines, marking new files `+` and removed ones `-`
  (`+Film Log.md (+120), Kevin MacLeod.md (+2 -4), -Draft.md (-4)`);
  otherwise it counts files added, modified and deleted
  (`12 files (+3 ~8 -1)`). A file moved without edits counts once, as
  moved: listed as `README.md -> _README.md` (full paths if it changed
  folders), or counted as `20 files (+3 ~0 -3, 14 moved)`.
- No commits when there are no changes. No pushes or history pruning.
- Refuses to run against the wrong repository, detached HEAD, interrupted Git
  operations, or an index with pre-existing staged or unmerged changes.
- Refuses an untracked Git repository nested inside the working tree, which
  Git would record as a single commit ID rather than its files. Remove its
  `.git` or exclude the folder in `info/exclude`.
- Uses an advisory lock outside the working tree to prevent overlapping script
  invocations. This lock does not coordinate with manual Git commands.
- Refuses deletion of all tracked paths, or deletion of at least 10 paths and
  at least half the tracked paths. This counts paths, not bytes. A deleted
  path whose exact content reappears at a new path counts as moved, not
  deleted (checked, only when the guard would otherwise refuse or in a dry
  run, by hashing the new files with `git hash-object` and comparing them with
  the deleted files' blobs), so renaming or reorganizing folders is committed normally; a file
  that was renamed *and* edited before the checkpoint still counts as deleted.
  Small intentional deletions are committed normally.
- Does not intentionally modify working-tree files. Uses the normal Git index.
- Stops a Git command that runs too long: 10 minutes for `status`, `add`,
  `commit` and `hash-object`, which may have to read every changed file, and
  45 seconds for the rest. It asks Git (and any helpers it started) to exit cleanly first, so Git
  removes its `index.lock`, and forces it only if that fails.
- Bypasses Git hooks and commit signing for unattended checkpoints. Commit
  authorship is the configured local Git identity, **not** verified attribution
  of changes to people or agents.

If a checkpoint fails after staging, the index may contain staged changes.
Inspect `git status` and `git diff --cached` in the working tree. Commit the
intended snapshot manually or unstage it with `git restore --staged -- :/` on a
branch with an existing commit. The script deliberately does not automatically
reset the index. On an unborn branch, `git rm --cached -r -- .` can unstage the
initial snapshot without deleting working files (review first).

If `~/.commonplace/repo.git/index.lock` is left behind, for example after a
crash or a Git command that had to be forced to stop, checkpoints refuse to run
and say so. If no `git` process is running, the lock is stale: delete it, and
the next checkpoint continues.

If a large deletion is intentional, manually run:

```sh
commonplace checkpoint --allow-large-deletions
```

The override applies only to that invocation. If an earlier failure has left
staged changes, resolve those first. Do not put the override into the
LaunchAgent.

## Limits

Polling records observed snapshots, not every individual edit. A sync service
can still be syncing during a checkpoint, and there is no transactional
guarantee across files. Concurrent manual Git operations are not safe: run
`commonplace pause` before doing manual index, branch or working-tree
operations, and `commonplace resume` afterwards. Git configuration and
attributes can change what is actually stored, such as line endings or the
output of clean filters, and filters you have configured may have external
side effects. Unless [rules come from the Git directory
only](#where-rules-come-from), the working tree's `.gitattributes` can select
them.

The local repository protects against deletion from the synced folder but not
disk failure or laptop loss. Back up `~/.commonplace/repo.git` independently
(e.g. encrypted Time Machine). Deleted personal information remains in Git
history. The log is append-only and not rotated automatically.

To check the repository's integrity, for example before relying on a backup
(no output means no problems):

```sh
git --git-dir ~/.commonplace/repo.git fsck --full --no-dangling
```

(`--no-dangling` hides harmless leftovers, such as content staged but never
committed, which Git's housekeeping eventually removes.)

To copy the whole history into a single file, for an off-machine backup, and
restore it with `git clone`:

```sh
git --git-dir ~/.commonplace/repo.git bundle create ~/commonplace.bundle --all
git clone ~/commonplace.bundle restored
```

A bundle contains every past version, including deleted content, so store it
as carefully as the repository itself.

V2: Drive API / Activity API attribution, content/version validation, and
handling of ambiguous or multi-actor changes. No cloud API is used in V1.

## Tests

```sh
cd ~/code/commonplace
python3 -m unittest discover -s tests -v
```

The tests use temporary repositories and a temporary home folder; they never
touch a real working tree, config or LaunchAgent. Actual launchd execution and
folder syncing must be verified on macOS.
