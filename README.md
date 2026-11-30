# commonplace-checkpoint

Periodically checkpoint a working tree, such as a folder synced by Google Drive,
Dropbox or iCloud, into its separate local Git repository. Nothing depends on a
particular sync service. Python 3.9+ and Git; no third-party dependencies. The
scheduler is macOS launchd.

## Setup

Place this project's files in `~/code/commonplace/` and link the script onto
your `PATH` (here `~/.local/bin`) as `commonplace-checkpoint`:

```sh
ln -s ~/code/commonplace/commonplace-checkpoint.py ~/.local/bin/commonplace-checkpoint
```

The link runs the script with the first `python3` on your `PATH`. Every
command takes `--work-tree`, the folder to checkpoint. The examples below assume
you have set a shell variable to it, e.g.:

```sh
wt=~/Cloud/'Google Drive'/Commonplace
```

The working tree must already be initialized with `git init --separate-git-dir`,
and the Git identity must be configured. The script does not initialize a
repository. It finds the Git directory from the `.git` file that command leaves
in the working tree, and refuses an ordinary repository whose `.git` folder is
inside the working tree. Pass `--git-dir` to name the Git directory explicitly;
the script then refuses to run if the `.git` file points anywhere else.

The lock, log and notification state live next to the Git directory. For a Git
directory at `~/.commonplace/repo.git`, they are
`~/.commonplace/checkpoint.lock`, `checkpoint.log` and `checkpoint-state.json`.
The script uses the `git` found on `PATH`; under launchd that is `/usr/bin/git`.

Before enabling automation, edit `~/.commonplace/repo.git/info/exclude` to add
local-only ignore patterns. Suggested starting point (adjust to your needs):

```gitignore
.DS_Store
*.pdf
*.zip
*.tmp
```

These patterns only exclude untracked files. If a PDF is already tracked, it
will still be checkpointed; removing it from the index does not erase its past
versions. Other binary types are not automatically excluded. Review the initial
snapshot before enabling unattended operation.

```sh
commonplace-checkpoint run --work-tree "$wt" --dry-run
commonplace-checkpoint run --work-tree "$wt"
```

A dry run lists changes but does not stage or commit them. It still checks
repository identity, the lock, and deletion safeguards. Clean scheduled runs
produce no log output. Running the script with no command only shows help.

## Install the LaunchAgent

Preview the plist first if you like; `--show` changes nothing:

```sh
commonplace-checkpoint install --work-tree "$wt" --show
commonplace-checkpoint install --work-tree "$wt"
```

`install` writes
`~/Library/LaunchAgents/net.jeremydolan.commonplace.checkpoint.plist` and starts
it with `launchctl bootstrap`, so the first checkpoint runs immediately. After
that it runs hourly and at each login. It prints what it installed, refuses if
the job is already installed, and removes the plist again if launchd won't start
it.

The plist contains absolute paths to Python, this script, the working tree, and
the Git directory found at install time. The script path is the real file, not
the link. The Python is the one that ran `install`, which through the link is
the first `python3` on your `PATH` (e.g. Homebrew's). For the job to use a
different Python, such as Apple's, which Homebrew upgrades don't affect, run
`install` with it directly:

```sh
/usr/bin/python3 ~/code/commonplace/commonplace-checkpoint.py install --work-tree "$wt"
```

Do not move the script or remove that Python installation while the job is
installed.

Check on it:

```sh
commonplace-checkpoint status
```

`status` shows whether the job is installed and loaded, its last exit code, the
working tree and Git directory it uses, the last checkpoint commit, whether
scheduled runs are currently failing, and the last line of the log.

For more detail, or to trigger a run now:

```sh
launchctl print "gui/$(id -u)/net.jeremydolan.commonplace.checkpoint"
launchctl kickstart "gui/$(id -u)/net.jeremydolan.commonplace.checkpoint"
tail -f ~/.commonplace/checkpoint.log
```

To remove it:

```sh
commonplace-checkpoint uninstall
```

`uninstall` stops the job with `launchctl bootout` and deletes the plist. It
leaves the Git history, the log and the notification state in place. To change
the job's configuration, run `uninstall`, then `install` with the new options.
If macOS denies the job access to the synced folder, inspect the log and resolve
the relevant filesystem permission; no blanket permissions are automatically
granted.

## Failure notifications

The LaunchAgent runs the script with `--notify`, so a failing scheduled
checkpoint doesn't go unnoticed. It shows a macOS notification when checkpoints
start failing, once a day while they keep failing, and once when they recover.
Successful runs stay silent. Manual runs don't notify unless you pass `--notify`
to `run`, because their errors already appear in the terminal.

`~/.commonplace/checkpoint-state.json` records whether the last result was a
failure and when you were last notified. Deleting it is safe; the next failure
will notify again. If a notification can't be delivered, the state is left
unchanged so the next run tries again.

Notifications come from `osascript`, so macOS lists them under Script Editor
in System Settings → Notifications. Make sure they are allowed there. To check:

```sh
osascript -e 'display notification "test" with title "Commonplace checkpoint"'
```

## Checkpoint behavior

- Uses the existing separate Git directory; no second working copy.
- Commits added, modified and deleted paths using the local Git identity.
- No commits when there are no changes. No pushes or history pruning.
- Refuses to run against the wrong repository, detached HEAD, interrupted Git
  operations, or an index with pre-existing staged or unmerged changes.
- Uses an advisory lock outside the working tree to prevent overlapping script
  invocations. This lock does not coordinate with manual Git commands.
- Refuses deletion of all tracked paths, or deletion of at least 10 paths and
  at least half the tracked paths. This counts paths, not bytes; bulk renames
  can trigger the guard. Small intentional deletions are committed normally.
- Does not intentionally modify working-tree files. Uses the normal Git index.
- Bypasses Git hooks and commit signing for unattended checkpoints. Commit
  authorship is the configured local Git identity, **not** verified attribution
  of changes to people or agents.

If a checkpoint fails after staging, the index may contain staged changes.
Inspect `git status` and `git diff --cached` in the working tree. Commit the
intended snapshot manually or unstage it with `git restore --staged -- :/` on a
branch with an existing commit. The script deliberately does not automatically
reset the index. On an unborn branch, `git rm --cached -r -- .` can unstage the
initial snapshot without deleting working files (review first).

If a large deletion is intentional, manually run:

```sh
commonplace-checkpoint run --work-tree "$wt" --allow-large-deletions
```

The override applies only to that invocation. If an earlier failure has left
staged changes, resolve those first. Do not put the override into the
LaunchAgent.

## Limits

Polling records observed snapshots, not every individual edit. A sync service
can still be syncing during a checkpoint, and there is no transactional
guarantee across files. Concurrent manual Git operations are not safe: unload
the job before doing manual index, branch or working-tree operations. Git
operations may have external side effects if user-configured filters are
present.

The local repository protects against deletion from the synced folder but not
disk failure or laptop loss. Back up `~/.commonplace/repo.git` independently
(e.g. encrypted Time Machine). Deleted personal information remains in Git
history. The log is append-only and not rotated automatically.

V2: Drive API / Activity API attribution, content/version validation, and
handling of ambiguous or multi-actor changes. No cloud API is used in V1.

## Tests

```sh
cd ~/code/commonplace
python3 -m unittest discover -s tests -v
```

The tests use temporary repositories with separate Git directories; they never
access a real working tree. Actual launchd execution and folder syncing must be
verified on macOS.
