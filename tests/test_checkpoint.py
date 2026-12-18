import contextlib
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime
from unittest import mock

# "Last check" for a run moments ago; a slow machine can take a few seconds.
RECENT = r"Last check: +(just now|[0-9]+ seconds? ago), "
SCRIPT = Path(__file__).resolve().parents[1] / "commonplace.py"
_spec = importlib.util.spec_from_file_location("commonplace", SCRIPT)
commonplace = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(commonplace)

# Runs the script as the CLI does, but launchd is the real one for the whole
# login session, whatever HOME is: report the job as not loaded, and fail any
# other launchctl call rather than touch the user's real LaunchAgent.
CLI_WITHOUT_LAUNCHD = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("commonplace", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
def launchctl(*command):
    raise RuntimeError(f"tests must not run launchctl {command}")
module.launchctl = launchctl
module.job_info = lambda: None  # not loaded
sys.argv = sys.argv[1:]
sys.exit(module.main())
"""


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.work = root / "work tree"
        self.work.mkdir()
        self.repo = root / "local" / "repo.git"
        self.repo.parent.mkdir()
        self.git("init", "-b", "main", f"--separate-git-dir={self.repo}")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgSign", "false")
        self.write("README.md", "initial")
        self.write("keep.md", "keep")
        self.git("add", "-A")
        self.git("commit", "-m", "initial")
        # Every run of the script gets a temporary HOME, so ~/.commonplace (config,
        # lock, log, state) and ~/Library/LaunchAgents are never the real ones.
        self.home = root / "home"
        self.home.mkdir()
        self.tool_dir = self.home / ".commonplace"

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.work), *args], stderr=subprocess.STDOUT).decode().strip()

    def write(self, path, content):
        (self.work / path).write_text(content)

    def cli(self, *args, env=None):
        return subprocess.run([sys.executable, "-c", CLI_WITHOUT_LAUNCHD, str(SCRIPT), *args],
                              capture_output=True, text=True,
                              env={**os.environ, "HOME": str(self.home), **(env or {})})

    def objects(self):
        return {path.relative_to(self.repo) for path in (self.repo / "objects").rglob("*") if path.is_file()}

    def run_checkpoint(self, *args, ok=True):
        result = self.cli("checkpoint", "--work-tree", str(self.work), "--git-dir", str(self.repo), *args)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def write_config(self, git_dir=None, rules_from_worktree=True):
        self.tool_dir.mkdir(exist_ok=True)
        (self.tool_dir / "config").write_text(
            commonplace.config_text(self.work, git_dir or self.repo, rules_from_worktree))

    def test_clean_no_commit(self):
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.run_checkpoint(), "")
        self.assertEqual(head, self.git("rev-parse", "HEAD"))

    def test_add_modify_delete_and_ignored(self):
        with (self.repo / "info/exclude").open("a") as f:
            f.write("\n*.pdf\n")
        self.write("README.md", "changed")
        self.write("new file.md", "new")
        self.write("line\nbreak.md", "new")
        self.write("manual.pdf", "ignore")
        (self.work / "keep.md").unlink()
        self.assertIn("4 files (+2 ~1 -1)", self.run_checkpoint())
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertNotIn("manual.pdf", self.git("ls-files"))
        self.assertEqual((self.work / "README.md").read_text(), "changed")

    def test_dry_run_preserves_index_and_head(self):
        self.write("new.md", "new")
        head = self.git("rev-parse", "HEAD")
        index = (self.repo / "index").read_bytes()
        dry_run = self.run_checkpoint("--dry-run")
        self.assertIn("new.md", dry_run)
        self.assertNotIn("(R marks", dry_run)  # no moves, no note
        self.assertEqual(head, self.git("rev-parse", "HEAD"))
        self.assertEqual(index, (self.repo / "index").read_bytes())

    def test_short_dry_run_flag(self):
        self.write("new.md", "new")
        head = self.git("rev-parse", "HEAD")
        self.assertIn("Would checkpoint", self.run_checkpoint("-n"))
        self.assertEqual(head, self.git("rev-parse", "HEAD"))

    def test_manual_stage_refused(self):
        self.write("README.md", "manual")
        self.git("add", "README.md")
        self.assertIn("already has staged", self.run_checkpoint(ok=False))
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "README.md")

    def test_nested_repository_refused_before_staging(self):
        nested = self.work / "notes"
        nested.mkdir()
        subprocess.check_call(["git", "init", "-q", str(nested)])
        (nested / "a.md").write_text("a")
        self.write("new.md", "new")
        index = (self.repo / "index").read_bytes()
        for args in (["--dry-run"], ["--no-rules-from-worktree"], []):
            output = self.run_checkpoint(*args, ok=False)
            self.assertIn("Git repository inside the working tree ('notes/')", output)
        self.assertEqual(index, (self.repo / "index").read_bytes())
        # Once excluded, the rest is checkpointed.
        with (self.repo / "info/exclude").open("a") as f:
            f.write("\n/notes/\n")
        self.assertIn("+new.md (+1)", self.run_checkpoint())

    def test_missing_identity_refused_before_staging(self):
        self.git("config", "--unset", "user.email")
        self.git("config", "user.useConfigOnly", "true")
        self.write("new.md", "new")
        index = (self.repo / "index").read_bytes()
        output = self.run_checkpoint(ok=False)
        self.assertIn("no usable Git identity (fatal: no email was given", output)
        self.assertNotIn("staging may have occurred", output)
        self.assertEqual(index, (self.repo / "index").read_bytes())
        self.git("config", "user.email", "test@example.invalid")
        self.assertIn("+new.md (+1)", self.run_checkpoint())

    def test_all_deletions_refused_and_override(self):
        for p in self.work.glob("*.md"):
            p.unlink()
        self.assertIn("large deletion", self.run_checkpoint(ok=False))
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertIn("-README.md (-1), -keep.md (-1)", self.run_checkpoint("--allow-large-deletions"))
        self.assertEqual(self.git("ls-files"), "")

    def test_mass_rename_is_not_a_large_deletion(self):
        # Odd names too: quotes, backslashes, newlines and non-ASCII.
        names = [f"note {i}.md" for i in range(12)] + ['"quoted".md', "back\\slash.md", "new\nline.md", "café.md"]
        for name in names:
            self.write(name, f"content of {name}")
        self.run_checkpoint()
        for args in ([], ["--no-rules-from-worktree"]):
            with self.subTest(args=args):
                (self.work / "1 Areas").mkdir()
                for name in names + ["README.md", "keep.md"]:
                    (self.work / name).rename(self.work / "1 Areas" / name)
                dry_run = self.run_checkpoint("--dry-run", *args)
                for name in names + ["README.md", "keep.md"]:
                    self.assertIn(f"  R  {name!r} -> {'1 Areas/' + name!r}\n", dry_run)
                self.assertNotIn(" D ", dry_run)
                self.assertNotIn("??", dry_run)
                self.assertIn("(R marks renames without edits; ", dry_run)
                self.assertIn("18 files (+0 ~0 -0, 18 moved)", self.run_checkpoint(*args))
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.git("reset", "-q", "--hard", "HEAD~")

    def test_moves_are_matched_by_exact_content_once_each(self):
        for i in range(10):
            self.write(f"note {i}.md", "dup" if i < 2 else f"note {i}")
        self.run_checkpoint()
        for p in self.work.glob("*.md"):
            p.unlink()
        self.write("a.md", "initial")  # README.md, moved
        self.write("b.md", "dup")  # one of the two "dup" notes, moved
        self.write("c.md", "note 2, edited")  # not the same content: deleted
        index = (self.repo / "index").read_bytes()
        dry_run = self.run_checkpoint("--dry-run", "--allow-large-deletions")
        self.assertIn("  R  'README.md' -> 'a.md'\n", dry_run)
        self.assertIn("  R  'note 0.md' -> 'b.md'\n", dry_run)
        self.assertIn("   D 'note 1.md'\n", dry_run)
        self.assertIn("  ?? 'c.md'\n", dry_run)
        output = self.run_checkpoint(ok=False)
        self.assertIn("large deletion detected: 10 of 12 tracked paths removed (2 more moved or renamed)", output)
        self.assertEqual(index, (self.repo / "index").read_bytes())
        self.assertIn("13 files (+1 ~0 -10, 2 moved)", self.run_checkpoint("--allow-large-deletions"))

    def test_move_prefers_a_new_file_with_the_same_name(self):
        (self.work / "notes").mkdir()
        self.write("notes/_README.md", "")
        self.write("_README.md", "")
        self.run_checkpoint()
        (self.work / "notes/_README.md").unlink()
        (self.work / "_README.md").unlink()
        (self.work / "docs").mkdir()
        self.write("docs/empty.md", "")
        self.write("docs/_README.md", "")
        dry_run = self.run_checkpoint("--dry-run")
        self.assertIn("  R  '_README.md' -> 'docs/_README.md'\n", dry_run)
        self.assertIn("  R  'notes/_README.md' -> 'docs/empty.md'\n", dry_run)

    def test_wrong_repo_refused(self):
        other = self.repo.parent / "other.git"
        other.mkdir()
        self.assertIn("does not match", self.run_checkpoint("--git-dir", str(other), ok=False))

    def test_git_dir_found_from_work_tree(self):
        self.write("new.md", "new")
        result = self.cli("checkpoint", "--work-tree", str(self.work))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("+new.md (+1)", result.stdout)

    def checkpoint_args(self, **overrides):
        return types.SimpleNamespace(**{
            "git": "git", "work_tree": self.work.resolve(), "git_dir": self.repo.resolve(), "dry_run": False,
            "allow_large_deletions": False, "rules_from_worktree": True, **overrides})

    def committed(self, path):
        return subprocess.check_output(["git", "--git-dir", str(self.repo), "show", f"HEAD:{path}"])

    def test_no_rules_from_worktree_skips_gitignore(self):
        self.write(".gitignore", "*.md\n")
        with (self.repo / "info/exclude").open("a") as f:
            f.write("\n*.pdf\n")
        for name in ("new.md", "star*[x].md", "line\nbreak.md", "-dash.md", "skip.pdf"):
            self.write(name, "new")
        self.assertNotIn("new.md", self.run_checkpoint("--dry-run"))  # standard rules hide it
        self.assertIn("new.md", self.run_checkpoint("--dry-run", "--no-rules-from-worktree"))
        self.run_checkpoint("--no-rules-from-worktree")
        self.assertEqual(self.git("ls-files", "-z").rstrip("\0").split("\0"),
                         ["-dash.md", ".gitignore", "README.md", "keep.md", "line\nbreak.md", "new.md", "star*[x].md"])
        self.assertEqual(self.git("status", "--porcelain", "--ignored"), "!! skip.pdf")

    def test_no_rules_from_worktree_skips_gitattributes(self):
        self.write(".gitattributes", "* text eol=lf\n")
        (self.repo / "info/attributes").write_text("lf.txt text eol=lf\n")
        (self.work / "crlf.txt").write_bytes(b"a\r\nb\r\n")
        (self.work / "lf.txt").write_bytes(b"a\r\nb\r\n")
        self.run_checkpoint("--no-rules-from-worktree")
        self.assertEqual(self.committed("crlf.txt"), b"a\r\nb\r\n")
        self.assertEqual(self.committed("lf.txt"), b"a\nb\n")  # info/attributes still applies

    def test_no_rules_from_worktree_skips_vanished_files(self):
        self.write("new.md", "new")
        args = self.checkpoint_args(rules_from_worktree=False)
        commonplace.verify_repo(args)
        commonplace.stage(args, [("??", "gone.md"), ("??", "new.md")])
        self.assertEqual(self.git("diff", "--cached", "--name-status"), "A\tnew.md")

    def test_no_rules_from_worktree_needs_external_git_dir(self):
        plain = self.make_ordinary_repo("plain")
        result = self.cli("checkpoint", "--work-tree", str(plain), "--no-rules-from-worktree")
        self.assertEqual(result.returncode, 1)
        self.assertIn("needs a Git directory outside the working tree", result.stderr)

    def test_no_rules_from_worktree_on_unborn_branch(self):
        self.git("update-ref", "-d", "refs/heads/main")
        self.git("read-tree", "--empty")
        self.assertIn("+README.md (+1), +keep.md (+1)", self.run_checkpoint("--no-rules-from-worktree"))

    def test_configured_git_dir_only_applies_to_every_run(self):
        self.write_config(rules_from_worktree=False)
        self.write(".gitignore", "*.md\n")
        self.write("a.md", "a")
        self.assertIn("\nPending changes: 2 added\n", self.cli("status").stdout)
        self.assertEqual(self.cli("checkpoint").returncode, 0)
        self.assertIn("a.md", self.git("ls-files"))
        # Named explicitly, the configured working tree still uses its rules.
        self.write("b.md", "b")
        self.run_checkpoint()
        self.assertIn("b.md", self.git("ls-files"))
        status = self.cli("status").stdout
        self.assertIn("Rules allowed in: Git repo only (info/exclude and info/attributes)\n"
                      "                  .gitignore and .gitattributes are untrusted and have no effect\n", status)

    def test_config_rules_setting(self):
        self.write_config()
        self.assertIn("Rules allowed in: Git repo (info/exclude and info/attributes)\n"
                      "                  working tree (.gitignore and .gitattributes files)\n",
                      self.cli("status").stdout)
        config = self.tool_dir / "config"
        config.write_text(config.read_text().replace("rules-from = git-dir-and-worktree", "rules-from = maybe"))
        result = self.cli("checkpoint")
        self.assertEqual(result.returncode, 1)
        self.assertIn("rules-from must be git-dir-only or git-dir-and-worktree", result.stderr)

    def test_unknown_config_settings_refused(self):
        # A renamed or misspelled setting must not silently fall back to the default.
        self.write_config(rules_from_worktree=False)
        config = self.tool_dir / "config"
        text = config.read_text()
        for broken, named in [
            (text.replace("rules-from = git-dir-only", "worktree-rules = false"), "unknown worktree-rules"),
            (text.replace("rules-from", "rules-form"), "unknown rules-form"),
            (text + "[extra]\nx = 1\n", "unknown [extra]"),
        ]:
            with self.subTest(named=named):
                config.write_text(broken)
                result = self.cli("checkpoint")
                self.assertEqual(result.returncode, 1)
                self.assertIn(named + "; the settings are work-tree, git-dir, rules-from in [commonplace]",
                              result.stderr)
                self.assertIn(named, self.cli("status").stdout)
        config.write_text(text)
        self.assertEqual(self.cli("checkpoint").returncode, 0)

    def test_redirected_git_file_after_verification_is_ignored(self):
        # The synced .git file changes to point at another repository between
        # verification and staging; the checkpoint must still go to the verified one.
        other_tree = Path(self.temp.name) / "other tree"
        other_tree.mkdir()
        other = self.repo.parent / "other.git"
        subprocess.check_call(["git", "init", "-q", "-b", "main", f"--separate-git-dir={other}", str(other_tree)])
        self.write("new.md", "new")
        real_status = commonplace.status

        def status_then_redirect(*args):
            (self.work / ".git").write_text(f"gitdir: {other}\n")
            return real_status(*args)

        with mock.patch.object(commonplace, "status", status_then_redirect), \
                contextlib.redirect_stdout(io.StringIO()):
            commonplace.checkpoint(self.checkpoint_args())
        self.assertEqual(subprocess.check_output(["git", "--git-dir", str(self.repo), "log", "-1", "--format=%s"],
                                                 text=True), "+new.md (+1)\n")
        self.assertNotEqual(subprocess.run(["git", "--git-dir", str(other), "rev-parse", "-q", "--verify", "HEAD"],
                                           capture_output=True).returncode, 0)

    def test_commits_unsigned_even_if_signing_configured(self):
        # A signing program that always fails: any attempt to sign breaks the commit.
        self.git("config", "commit.gpgSign", "true")
        self.git("config", "gpg.program", "false")
        self.write("new.md", "new")
        self.run_checkpoint()
        self.assertEqual(self.git("log", "-1", "--format=%G?"), "N")
        self.assertEqual(self.git("log", "-1", "--format=%s"), "+new.md (+1)")

    def test_subject_has_line_counts(self):
        self.write("README.md", "one\ntwo\nthree\n")
        (self.work / "sub").mkdir()
        self.write("sub/new.md", "new\n")
        (self.work / "keep.md").unlink()
        self.run_checkpoint()
        self.assertEqual(self.git("log", "-1", "--format=%s"), "README.md (+3 -1), -keep.md (-1), +new.md (+1)")

    def test_commit_message(self):
        message = commonplace.commit_message
        staged = [("A ", "Film Log.md"), ("M ", "People/Kevin Macleod.md"), ("D ", "a/Draft.md")]
        lines = {"Film Log.md": (120, 0), "People/Kevin Macleod.md": (2, 4), "a/Draft.md": (0, 4)}
        self.assertEqual(message(staged, lines), "+Film Log.md (+120), Kevin Macleod.md (+2 -4), -Draft.md (-4)")
        self.assertEqual(message([("A ", "empty.md"), ("A ", "pic.png"), ("T ", "line\nbreak.md")],
                                 {"empty.md": (0, 0), "pic.png": None}),
                         "+empty.md, +pic.png (binary), line break.md")
        many = [("A ", "a.md"), ("M ", "b.md"), ("M ", "c.md"), ("D ", "d.md")]
        self.assertEqual(message(many, {}), "4 files (+1 ~2 -1)")

    def test_commit_message_with_moves(self):
        message = commonplace.commit_message
        # In the same folder, names alone; across folders, full paths.
        staged = [("A ", "_README.md"), ("D ", "README.md"), ("A ", "2 Areas/Gaia.md"), ("D ", "3 Areas/Gaia.md"),
                  ("M ", "Log.md")]
        moves = [("README.md", "_README.md"), ("3 Areas/Gaia.md", "2 Areas/Gaia.md")]
        self.assertEqual(message(staged, {"Log.md": (1, 0)}, moves),
                         "README.md -> _README.md, 3 Areas/Gaia.md -> 2 Areas/Gaia.md, Log.md (+1)")
        # A move counts as one file.
        self.assertEqual(message(staged + [("A ", "new.md")], {}, moves), "4 files (+1 ~1 -0, 2 moved)")

    def test_moves_counted_in_subject_and_result(self):
        self.write_config()
        (self.work / "README.md").rename(self.work / "_README.md")
        self.assertEqual(self.cli("checkpoint").returncode, 0)
        self.assertEqual(self.git("log", "-1", "--format=%s"), "README.md -> _README.md")
        self.assertRegex(self.cli("status").stdout, r"committed [0-9a-f]+ \(0 added, 0 modified, 0 deleted, 1 moved\)")

    def test_ordinary_repository(self):
        plain = self.make_ordinary_repo("plain")
        (plain / "note.md").write_text("note")
        result = self.cli("checkpoint", "--work-tree", str(plain))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("+note.md (+1)", result.stdout)
        tracked = subprocess.check_output(["git", "-C", str(plain), "ls-files"], text=True)
        self.assertEqual(tracked, "note.md\n")

    def test_checkpoint_uses_config(self):
        self.write_config()
        self.write("new.md", "new")
        result = self.cli("checkpoint")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("+new.md (+1)", result.stdout)

    def test_no_config_and_no_work_tree_refused(self):
        result = self.cli("checkpoint")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no working tree configured", result.stderr)

    def test_config_with_wrong_git_dir_refused(self):
        other = self.repo.parent / "other.git"
        other.mkdir()
        self.write_config(git_dir=other)
        result = self.cli("checkpoint")
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not match", result.stderr)

    def test_paths_with_percent_and_spaces_round_trip(self):
        # configparser's default interpolation would choke on "%".
        odd = Path(self.temp.name) / "100% notes"
        self.work.rename(odd)
        self.work = odd
        self.git("rev-parse")  # still a working tree after the move
        self.write_config()
        self.write("new.md", "new")
        result = self.cli("checkpoint")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("+new.md (+1)", result.stdout)

    def test_no_command_shows_status(self):
        self.write_config()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"    Working tree: {self.work.resolve()}", result.stdout)
        self.assertIn("--help' for commands", result.stdout)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertNotIn("for commands", self.cli("status").stdout)

    @unittest.skipUnless(sys.platform == "darwin", "LaunchAgents are macOS-only")
    def test_install_show_writes_nothing(self):
        result = self.cli("install", "--show", "--work-tree", str(self.work))
        self.assertEqual(result.returncode, 0, result.stderr)
        config_part, plist_part = result.stdout.split("<?xml", 1)
        self.assertIn(f"work-tree = {self.work.resolve()}", config_part)
        self.assertIn(f"git-dir = {self.repo.resolve()}", config_part)
        self.assertIn("\nrules-from = git-dir-and-worktree\n", config_part)
        result = self.cli("install", "--show", "--work-tree", str(self.work), "--no-rules-from-worktree")
        self.assertIn("\nrules-from = git-dir-only\n", result.stdout)
        plist =plistlib.loads(("<?xml" + plist_part).encode())
        self.assertEqual(plist["ProgramArguments"][2:], ["checkpoint", "--notify"])
        self.assertEqual(plist["StartCalendarInterval"], {"Minute": 0})
        self.assertNotIn("StartInterval", plist)
        self.assertEqual(plist["StandardOutPath"], str(self.tool_dir / "checkpoint.log"))
        self.assertFalse(self.tool_dir.exists())
        # Apple's Python writes a bytecode cache under ~/Library/Caches, so check
        # only that no LaunchAgent was written.
        self.assertFalse((self.home / "Library/LaunchAgents").exists())

    def test_status_reads_config(self):
        self.write_config()
        result = self.cli("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"    Working tree: {self.work.resolve()}", result.stdout)
        self.assertIn(f"        Git repo: {self.repo.resolve()}", result.stdout)
        self.assertIn("      Last check: none recorded yet", result.stdout)
        self.assertIn("     LaunchAgent: not installed", result.stdout)
        self.assertIn(" Repository size: ", result.stdout)
        self.assertIn("\n\nPending changes: none\n\nRecent commits:\n", result.stdout)
        self.assertIn(" Repository size: ", result.stdout)
        self.assertIn("Recent commits:\n  * ", result.stdout)
        self.assertIn(" initial (", result.stdout)
        self.assertNotIn("\x1b[", result.stdout)  # no colour when not a terminal

    def test_show_latest_or_named_commit(self):
        self.write_config()
        self.write("README.md", "changed")
        self.run_checkpoint()
        latest = self.cli("show")
        self.assertEqual(latest.returncode, 0, latest.stderr)
        self.assertIn("    README.md (+1 -1)\n", latest.stdout)  # git show indents the message
        self.assertIn("\n-initial\n", latest.stdout)
        self.assertIn("\n+changed\n", latest.stdout)
        previous = self.cli("show", "HEAD~1")
        self.assertEqual(previous.returncode, 0, previous.stderr)
        self.assertIn("    initial\n", previous.stdout)
        self.assertIn("+keep", previous.stdout)

    def test_show_revision_is_never_an_option(self):
        self.write_config()
        written = Path(self.temp.name) / "written"
        result = self.cli("show", "--", f"--output={written}")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(written.exists())
        self.assertNotEqual(self.cli("show", "no-such-revision").returncode, 0)

    def test_show_with_git_dir_only_rules_ignores_gitattributes(self):
        self.write("README.md", "changed")
        self.run_checkpoint()
        self.write(".gitattributes", "*.md -diff\n")
        self.write_config(rules_from_worktree=False)
        self.assertIn("+changed", self.cli("show").stdout)
        self.write_config(rules_from_worktree=True)
        self.assertIn("Binary files", self.cli("show").stdout)

    def test_diff_shows_next_checkpoint_without_writing(self):
        self.write_config()
        with (self.repo / "info/exclude").open("a") as f:
            f.write("\nsecret.md\n")
        self.write("README.md", "changed")
        self.write("new file.md", "brand new")
        self.write("secret.md", "hidden")
        self.write("s*.md", "starred")  # as a glob it would match secret.md too
        (self.work / "keep.md").unlink()
        pending = self.git("status", "--porcelain")  # may refresh the index, so first
        index = (self.repo / "index").read_bytes()
        objects, refs = self.objects(), self.git("show-ref", "--head")
        temp = Path(self.temp.name) / "tmp"
        temp.mkdir()
        result = self.cli("diff", env={"TMPDIR": str(temp)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("\n-initial\n", result.stdout)
        self.assertIn("\n+changed\n", result.stdout)
        self.assertIn("+++ b/new file.md", result.stdout)
        self.assertIn("\n+brand new\n", result.stdout)
        self.assertIn("+++ b/s*.md\n", result.stdout)
        self.assertIn("deleted file mode", result.stdout)
        self.assertIn("\n-keep\n", result.stdout)
        self.assertNotIn("hidden", result.stdout)
        # Nothing changed or left behind but, at most, the empty file's object.
        self.assertEqual(index, (self.repo / "index").read_bytes())
        empty = self.git("hash-object", "-t", "blob", "/dev/null")
        self.assertLessEqual(self.objects() - objects, {Path("objects", empty[:2], empty[2:])})
        self.assertEqual(refs, self.git("show-ref", "--head"))
        self.assertEqual(pending, self.git("status", "--porcelain"))
        self.assertEqual(list(temp.iterdir()), [])
        # And the next checkpoint commits just what the diff showed.
        self.assertIn("4 files (+2 ~1 -1)", self.run_checkpoint())
        self.assertEqual(self.cli("diff").stdout, "")

    def test_diff_with_git_dir_only_rules_ignores_worktree_rules(self):
        self.write(".gitignore", "notes.md\n")
        self.write(".gitattributes", "*.md -diff\n")
        self.write("notes.md", "noted")
        self.write("README.md", "changed")
        self.write_config(rules_from_worktree=False)
        result = self.cli("diff")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("+noted", result.stdout)
        self.assertIn("+changed", result.stdout)
        self.write_config(rules_from_worktree=True)
        result = self.cli("diff")
        self.assertNotIn("noted", result.stdout)
        self.assertIn("Binary files", result.stdout)

    def test_diff_sees_same_size_edit_made_as_index_was_written(self):
        # Git catches this edit only by seeing that the file's time is no older
        # than the index's, so diff's copy of the index must keep that time.
        self.write_config()
        self.git("config", "core.trustctime", "false")  # else ctime gives the edit away
        readme, index = self.work / "README.md", self.repo / "index"
        # A minute back, so a copy of the index made now would look newer even
        # to a Git that compares times in whole seconds.
        then = time.time_ns() - 60 * 10**9
        os.utime(readme, ns=(then, then))
        self.git("update-index", "--refresh")  # the index records that time
        self.write("README.md", "changed")  # the same size as "initial"
        os.utime(readme, ns=(then, then))
        os.utime(index, ns=(then, then))
        self.assertIn("+changed", self.cli("diff").stdout)

    def test_diff_skips_nested_repository(self):
        self.write_config()
        nested = self.work / "nested"
        nested.mkdir()
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
        self.write("new.md", "new")
        result = self.cli("diff")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("+new", result.stdout)
        self.assertIn("Not shown: Git repository inside the working tree ('nested/')", result.stderr)

    def test_status_shows_last_check_and_pending_changes(self):
        self.write_config()
        self.write("new.md", "new")
        self.assertEqual(self.cli("checkpoint").returncode, 0)
        result = self.cli("status")
        self.assertRegex(result.stdout, RECENT + r"committed [0-9a-f]+ \(1 added, 0 modified, 0 deleted\)")
        self.write("README.md", "changed")
        self.write("other.md", "new")
        (self.work / "keep.md").unlink()
        self.assertIn("\nPending changes: 1 added, 1 modified, 1 deleted\n"
                      "  ~ README.md\n"
                      "  - keep.md\n"
                      "  + other.md\n\n", self.cli("status").stdout)

    def test_status_lists_the_first_pending_changes_then_counts_the_rest(self):
        self.write_config()
        for n in range(commonplace.STATUS_MAX_FILES + 2):
            self.write(f"new{n:02}.md", "new")
        self.write("line\nbreak.md", "new")
        stdout = self.cli("status").stdout
        self.assertIn("+ line\\nbreak.md\n", stdout)
        self.assertIn("+ new08.md\n", stdout)
        self.assertNotIn("+ new09.md", stdout)
        self.assertIn("\n    ...and 3 more\n", stdout)

    def test_status_counts_a_move_once_unless_edited(self):
        self.write_config()
        (self.work / "notes").mkdir()
        (self.work / "keep.md").rename(self.work / "notes/keep.md")
        (self.work / "README.md").rename(self.work / "README.txt")
        self.write("README.txt", "edited")
        self.write("notes/a.md", "a")
        self.git("add", "notes/a.md")
        self.git("commit", "-m", "add a")
        (self.work / "notes/a.md").rename(self.work / "notes/b.md")
        self.assertIn("\nPending changes: 1 added, 1 deleted, 2 moved\n"
                      "  - README.md\n"
                      "  + README.txt\n"
                      "  > keep.md -> notes/keep.md\n"
                      "  > notes/a.md -> b.md\n", self.cli("status").stdout)

    def test_pending_changes_colours_each_kind(self):
        self.write("README.md", "changed")
        self.write("other.md", "new")
        (self.work / "keep.md").unlink()
        summary, lines = commonplace.pending_changes(self.checkpoint_args(), color=True)
        self.assertEqual(summary, "\x1b[32m1 added\x1b[0m, \x1b[33m1 modified\x1b[0m, \x1b[31m1 deleted\x1b[0m")
        self.assertEqual(lines, ["\x1b[33m~ README.md\x1b[0m", "\x1b[31m- keep.md\x1b[0m",
                                 "\x1b[32m+ other.md\x1b[0m"])

    def test_status_counts_each_change_once_and_flags_staged(self):
        self.write_config()
        self.write("new.md", "new")
        self.git("add", "new.md")
        (self.work / "new.md").unlink()  # "AD": staged as new, then deleted
        self.write("README.md", "changed")
        self.assertIn("\nPending changes: 1 modified\n"
                      "  WARNING: the index has staged changes, so checkpoints will refuse until they are resolved\n"
                      "  ~ README.md\n", self.cli("status").stdout)

    def test_status_shows_why_pending_changes_are_unknown(self):
        self.write_config()
        (self.repo / "HEAD").unlink()  # no longer a Git repository
        stdout = self.cli("status").stdout
        self.assertIn("\nPending changes: unknown\n  ", stdout)
        self.assertNotIn("Recent commits:", stdout)

    def status_with_last_check(self, age, job=None):
        """Status output with a last check age seconds ago, and the job loaded
        with launchd fields job (an hourly job by default), or not loaded if False."""
        if job is None:
            job = {"state": "not running", "calendar": [{"Minute": 0}], "properties": "runatload"}
        self.write_config()
        self.tool_dir.mkdir(exist_ok=True)
        last_check = self.tool_dir / "last-check.json"
        commonplace.record_check(last_check, None, "no changes", now=time.time() - age)
        plist = self.home / "agent.plist"
        plist.touch()
        out = io.StringIO()
        with mock.patch.multiple(commonplace, CONFIG=self.tool_dir / "config", LAST_CHECK=last_check,
                                 PAUSE=self.tool_dir / "paused.json", PLIST=plist, job_info=lambda: job or None), contextlib.redirect_stdout(out):
            commonplace.show_status(None)
        return out.getvalue()

    def test_status_warns_when_checks_stop(self):
        self.assertNotIn("WARNING", self.status_with_last_check(2 * 3600))
        self.assertIn("WARNING: no check in over 3 hours", self.status_with_last_check(4 * 3600))
        # Not loaded: the LaunchAgent line already says why nothing runs.
        self.assertNotIn("WARNING", self.status_with_last_check(4 * 3600, job=False))
        # The warning follows the interval launchd actually has.
        every_10_minutes = {"run interval": "600 seconds"}
        self.assertIn("WARNING: no check in over 30 minutes", self.status_with_last_check(40 * 60, every_10_minutes))
        self.assertNotIn("WARNING", self.status_with_last_check(20 * 60, every_10_minutes))

    def test_status_shows_launchd_schedule_and_runs(self):
        sample = ("gui/501/net.example = {\n\tstate = not running\n\targuments = {\n\t\tpython3\n\t}\n"
                  "\truns = 50\n\tlast exit code = 0\n\tresource coalition = {\n\t\tstate = active\n\t}\n"
                  "\trun interval = 3600 seconds\n\tproperties = runatload | inferred program\n}\n")
        job = commonplace.parse_job(sample)
        self.assertEqual(job, {"state": "not running", "runs": "50", "last exit code": "0",
                               "run interval": "3600 seconds", "properties": "runatload | inferred program"})
        self.assertIn("     LaunchAgent: loaded; runs every hour and at login\n"
                      "                  ran 50 times since it was loaded; last exit code 0\n",
                      self.status_with_last_check(60, job))
        lines = commonplace.job_lines
        self.assertEqual(lines({"run interval": "5400 seconds", "state": "running", "runs": "1"}, True),
                         ["loaded; runs every 90 minutes (running now)", "ran once since it was loaded"])
        self.assertEqual(lines({}, False), ["loaded but its plist is missing; it will not come back after logout",
                                            "no schedule found"])

    def test_status_reads_a_calendar_schedule_from_launchd(self):
        # As launchctl print shows StartCalendarInterval: nested under event triggers.
        sample = ("gui/501/net.example = {\n\tstate = not running\n\truns = 3\n"
                  "\tevent triggers = {\n\t\tnet.example.268435465 => {\n\t\t\tkeepalive = 0\n"
                  "\t\t\tstream = com.apple.launchd.calendarinterval\n\t\t\tdescriptor = {\n"
                  '\t\t\t\t"Minute" => 0\n\t\t\t}\n\t\t}\n\t}\n'
                  "\tevent channels = {\n\t\t\"com.apple.launchd.calendarinterval\" = {\n\t\t\tport = 0x0\n"
                  "\t\t}\n\t}\n\tproperties = runatload | inferred program\n}\n")
        job = commonplace.parse_job(sample)
        self.assertEqual(job["calendar"], [{"Minute": 0}])
        self.assertEqual(job["properties"], "runatload | inferred program")
        self.assertEqual(commonplace.job_lines(job, True)[0], "loaded; runs every hour on the hour and at login")
        self.assertEqual(commonplace.job_period(job), 3600)
        self.assertEqual(commonplace.job_minute({"calendar": [{"Minute": 15}]}), 15)
        self.assertEqual(commonplace.job_lines({"calendar": [{"Minute": 15}]}, True)[0],
                         "loaded; runs every hour at :15")
        # Any other calendar is reported, but has no hourly minute to predict.
        weekly = {"calendar": [{"Minute": 0, "Weekday": 1}]}
        self.assertIsNone(commonplace.job_minute(weekly))
        self.assertEqual(commonplace.job_lines(weekly, True)[0], "loaded; runs on a calendar schedule")

    def test_next_run(self):
        at = lambda h, m, s=0: datetime(2026, 12, 18, h, m, s).timestamp()
        self.assertEqual(commonplace.next_run(0, at(12, 38)), at(13, 0))
        self.assertEqual(commonplace.next_run(0, at(13, 0)), at(14, 0))
        self.assertEqual(commonplace.next_run(15, at(12, 10)), at(12, 15))
        self.assertEqual(commonplace.next_run(0, at(23, 59, 59)), datetime(2026, 12, 19, 0, 0).timestamp())

    def test_until_rounds_up_to_the_minute(self):
        self.assertEqual(commonplace.until(3600), "in 1 hour")
        self.assertEqual(commonplace.until(3586), "in 1 hour")  # at 14:00:14, for 15:00
        self.assertEqual(commonplace.until(3540), "in 59 minutes")  # at 14:01:00
        self.assertEqual(commonplace.until(3539), "in 59 minutes")
        self.assertEqual(commonplace.until(30), "in 1 minute")  # at 14:59:30

    def test_status_shows_next_checkpoint(self):
        self.assertRegex(self.status_with_last_check(60), r"Next checkpoint: [0-9]{2}:00 \(in (1 hour|[0-9]+ minutes?)\)\n")
        self.assertNotIn("Next checkpoint", self.status_with_last_check(60, {"run interval": "3600 seconds"}))
        self.assertNotIn("Next checkpoint", self.status_with_last_check(60, job=False))
        pause = self.tool_dir / "paused.json"
        pause.write_text(json.dumps({"since": time.time(), "until": None}))
        self.assertIn("Next checkpoint: the first hour after you resume\n", self.status_with_last_check(60))
        pause.write_text(json.dumps({"since": time.time(), "until": time.time() + 3 * 3600}))
        self.assertRegex(self.status_with_last_check(60),
                         r"Next checkpoint: [0-9]{2}:00 \(in 3 hours\), after the pause ends\n")

    def test_status_shows_failure(self):
        self.write_config()
        self.git("checkout", "-q", "--detach")
        self.assertEqual(self.cli("checkpoint").returncode, 1)
        result = self.cli("status")
        self.assertRegex(result.stdout, RECENT + "failed:\n {22}ERROR: HEAD is detached\n {24}refusing to checkpoint\n {13}Log: ")
        self.assertIn("Log:", result.stdout)

    def test_status_puts_each_part_of_a_failure_on_its_own_line(self):
        self.write_config()
        for p in self.work.glob("*.md"):
            p.unlink()
        self.assertEqual(self.cli("checkpoint").returncode, 1)
        lines = self.cli("status").stdout.splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith("      Last check: "))
        indent = " " * (18 + 4)
        self.assertEqual(lines[start + 1:start + 4], [
            indent + "ERROR: large deletion detected: 2 of 2 tracked paths removed",
            indent + "  inspect the working tree",
            indent + "  if it is intentional, run commonplace checkpoint --allow-large-deletions",
        ])
        self.assertTrue(lines[start + 4].startswith("             Log: "))
        self.assertFalse(any(line.startswith(":") for line in lines))

    def test_tool_dir_created_private(self):
        self.write("new.md", "new")
        self.run_checkpoint()
        self.assertEqual(self.tool_dir.stat().st_mode & 0o777, 0o700)

    def test_status_survives_malformed_last_check(self):
        self.write_config()
        last_check = self.tool_dir / "last-check.json"
        last_check.write_text(json.dumps({"time": "soon", "ok": True}))
        result = self.cli("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("      Last check: none recorded yet", result.stdout)
        last_check.write_text(json.dumps({"time": time.time(), "ok": False, "result": "boom",
                                          "failing_since": [1]}))
        result = self.cli("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, RECENT + "failed:\n")
        # A failure after the malformed record starts counting afresh.
        commonplace.record_check(last_check, RuntimeError("again"), None, now=500)
        self.assertEqual(json.loads(last_check.read_text())["failing_since"], 500)

    def test_dry_run_not_recorded(self):
        self.run_checkpoint("--dry-run")
        self.assertFalse((self.tool_dir / "last-check.json").exists())

    def test_dry_run_leaves_notification_state(self):
        # A successful dry run must not announce that failing checkpoints recovered.
        self.tool_dir.mkdir()
        state = self.tool_dir / "checkpoint-state.json"
        state.write_text(json.dumps({"failing": True, "since": 0, "notified": time.time()}))
        before = state.read_text()
        self.run_checkpoint("--dry-run", "--notify")
        self.assertEqual(state.read_text(), before)

    def make_ordinary_repo(self, name):
        path = Path(self.temp.name) / name
        path.mkdir()
        for command in (["init", "-q", "-b", "main"], ["config", "user.name", "Test User"],
                        ["config", "user.email", "test@example.invalid"]):
            subprocess.check_call(["git", "-C", str(path), *command])
        return path

    def test_only_configured_repo_is_recorded(self):
        self.write_config()
        self.git("checkout", "-q", "--detach")
        self.assertEqual(self.cli("checkpoint").returncode, 1)
        other = self.make_ordinary_repo("other")
        (other / "note.md").write_text("note")
        result = self.cli("checkpoint", "--work-tree", str(other))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(self.cli("status").stdout, RECENT + "failed:\n")
        # Naming the configured repository explicitly still records it.
        self.git("checkout", "-q", "main")
        self.run_checkpoint()
        self.assertRegex(self.cli("status").stdout, RECENT + "no changes")

    def test_record_check_tracks_failing_since(self):
        path = Path(self.temp.name) / "last-check.json"
        commonplace.record_check(path, RuntimeError("boom"), None, now=100)
        commonplace.record_check(path, RuntimeError("again"), None, now=200)
        record = json.loads(path.read_text())
        self.assertEqual((record["ok"], record["result"], record["failing_since"]), (False, "again", 100))
        commonplace.record_check(path, None, "no changes", now=300)
        self.assertEqual(json.loads(path.read_text()), {"time": 300, "ok": True, "result": "no changes"})

    def test_ago_and_sizes(self):
        self.assertEqual(commonplace.ago(0), "just now")
        self.assertEqual(commonplace.ago(1), "1 second ago")
        self.assertEqual(commonplace.ago(14 * 60 + 5), "14 minutes ago")
        self.assertEqual(commonplace.ago(2 * 86400), "2 days ago")
        self.assertEqual(commonplace.duration(3600), "1 hour")
        self.assertEqual(commonplace.duration(3 * 3600), "3 hours")
        self.assertEqual(commonplace.duration(5400), "90 minutes")
        self.assertEqual(commonplace.duration(61), "61 seconds")
        self.assertEqual(commonplace.human_size(208), "208 KiB")
        self.assertEqual(commonplace.human_size(2458), "2.4 MiB")

    def test_worktree_prints_configured_path(self):
        self.write_config()
        result = self.cli("worktree")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"{self.work.resolve()}\n")

    def test_worktree_without_config_fails(self):
        result = self.cli("worktree")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("no working tree configured", result.stderr)

    def test_stale_index_lock_explained(self):
        (self.repo / "index.lock").touch()
        output = self.run_checkpoint(ok=False)
        self.assertIn("stale", output)
        self.assertIn("delete it", output)

    def test_lock(self):
        self.write("new.md", "new")
        self.tool_dir.mkdir()
        with (self.tool_dir / "checkpoint.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("skipped", self.run_checkpoint("--dry-run"))
        self.assertIn("+new.md (+1)", self.run_checkpoint())

    def test_pause_skips_scheduled_runs_until_resumed(self):
        self.write_config()
        self.write("new.md", "new")
        head = self.git("rev-parse", "HEAD")
        result = self.cli("pause")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("until resumed", result.stdout)
        self.assertEqual(self.cli("checkpoint", "--notify").returncode, 0)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        status = self.cli("status").stdout
        self.assertRegex(status, r"Paused: since .*, until resumed with commonplace resume\n")
        self.assertRegex(status, RECENT + "skipped: auto-commits are paused")
        # A dry run still previews, and a manual checkpoint still commits.
        self.assertIn("Would checkpoint", self.cli("checkpoint", "--notify", "-n").stdout)
        self.write("manual.md", "manual")
        self.assertEqual(self.cli("checkpoint").returncode, 0)
        self.assertNotEqual(self.git("rev-parse", "HEAD"), head)
        self.write("later.md", "later")
        self.assertEqual(self.cli("resume").stdout, "Auto-commits resumed\n")
        self.assertNotIn("Paused:", self.cli("status").stdout)
        self.assertEqual(self.cli("checkpoint", "--notify").returncode, 0)
        self.assertIn("+later.md", self.git("log", "-1", "--format=%s"))
        self.assertEqual(self.cli("resume").stdout, "Auto-commits were not paused\n")

    def test_pause_only_affects_the_configured_repo(self):
        self.write_config()
        self.cli("pause")
        other = self.make_ordinary_repo("other")
        (other / "note.md").write_text("note")
        self.assertEqual(self.cli("checkpoint", "--notify", "--work-tree", str(other)).returncode, 0)
        self.assertEqual(subprocess.check_output(["git", "-C", str(other), "rev-list", "--count", "HEAD"]),
                         b"1\n")

    def test_pause_for_a_time_expires(self):
        self.tool_dir.mkdir()
        pause = self.tool_dir / "paused.json"
        result = self.cli("pause", "2h")
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(pause.read_text())
        self.assertAlmostEqual(record["until"] - record["since"], 7200, delta=5)
        self.assertIsNotNone(commonplace.read_pause(pause))
        self.assertIsNone(commonplace.read_pause(pause, now=record["since"] + 7200))
        self.assertEqual(self.cli("pause", "2x").returncode, 2)
        self.assertEqual(self.cli("pause", "0h").returncode, 2)

    def test_pausing_again_keeps_when_it_started(self):
        self.tool_dir.mkdir()
        pause = self.tool_dir / "paused.json"
        pause.write_text(json.dumps({"since": 1000, "until": None}))
        self.cli("pause", "30m")
        record = json.loads(pause.read_text())
        self.assertEqual(record["since"], 1000)
        self.assertAlmostEqual(record["until"], time.time() + 1800, delta=5)
        self.assertAlmostEqual(record["reminded"], time.time(), delta=5)

    def test_unreadable_pause_still_pauses(self):
        self.tool_dir.mkdir()
        pause = self.tool_dir / "paused.json"
        pause.write_text("not json")
        self.assertEqual(commonplace.read_pause(pause),
                         commonplace.Pause(pause.stat().st_mtime, None, None))

    def test_pause_waits_for_a_running_checkpoint(self):
        self.tool_dir.mkdir()
        with (self.tool_dir / "checkpoint.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            process = subprocess.Popen([sys.executable, "-c", CLI_WITHOUT_LAUNCHD, str(SCRIPT), "pause"],
                                       stdout=subprocess.PIPE, text=True, env={**os.environ, "HOME": str(self.home)})
            self.addCleanup(process.stdout.close)
            self.addCleanup(process.kill)
            self.assertEqual(process.stdout.readline(), "Waiting for the running checkpoint to finish...\n")
            self.assertFalse((self.tool_dir / "paused.json").exists())
        self.assertEqual(process.wait(timeout=30), 0)
        self.assertTrue((self.tool_dir / "paused.json").exists())

    def test_detached_head(self):
        self.git("checkout", "--detach")
        self.assertIn("detached", self.run_checkpoint(ok=False))

    def test_unborn_branch(self):
        # Remove the current branch ref, then empty the index: simulate fresh init.
        self.git("update-ref", "-d", "refs/heads/main")
        self.git("read-tree", "--empty")
        self.assertIn("+README.md (+1), +keep.md (+1)", self.run_checkpoint())
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")


class FailureNotificationTests(unittest.TestCase):
    """Exercise the notification state machine with a stub instead of osascript."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "checkpoint-state.json"
        self.sent = []
        self.deliver = True

    def run_at(self, hours, error=None):
        def send(message):
            self.sent.append(message)
            return self.deliver
        commonplace.track_failures(self.state, error, send=send, now=hours * 3600)

    def test_success_while_working_is_silent(self):
        self.run_at(0)
        self.run_at(1)
        self.assertEqual(self.sent, [])
        self.assertFalse(self.state.exists())

    def test_failure_then_daily_reminder_then_recovery(self):
        self.run_at(0, "boom")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Checkpoint failed: boom", self.sent[0])
        for hour in range(1, 24):
            self.run_at(hour, "boom")
        self.assertEqual(len(self.sent), 1)
        self.run_at(24, "boom")
        self.assertEqual(len(self.sent), 2)
        self.assertIn("Still failing", self.sent[1])
        self.assertEqual(json.loads(self.state.read_text())["since"], 0)
        self.run_at(25)
        self.assertEqual(self.sent[2], "Checkpoints are working again.")
        self.run_at(26)
        self.assertEqual(len(self.sent), 3)

    def test_undelivered_notification_is_retried(self):
        self.deliver = False
        self.run_at(0, "boom")
        self.run_at(1, "boom")
        self.assertEqual(len(self.sent), 2)
        self.assertFalse(self.state.exists())

    def test_malformed_state_fields_ignored(self):
        self.state.write_text(json.dumps({"failing": True, "since": "x", "notified": True}))
        self.run_at(30, "boom")
        self.assertIn("Still failing", self.sent[0])
        self.assertEqual(json.loads(self.state.read_text())["since"], 30 * 3600)

    def test_corrupt_state_treated_as_working(self):
        self.state.write_text("not json")
        self.run_at(0, "boom")
        self.assertIn("Checkpoint failed", self.sent[0])


if __name__ == "__main__":
    unittest.main()


class PauseReminderTests(unittest.TestCase):
    """Exercise the daily "still paused" reminder with a stub instead of osascript."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "paused.json"
        self.path.write_text(json.dumps({"since": 0, "until": None}))
        self.sent = []
        self.deliver = True

    def run_at(self, hours):
        def send(message):
            self.sent.append(message)
            return self.deliver
        pause = commonplace.read_pause(self.path, now=hours * 3600)
        commonplace.remind_paused(self.path, pause, send=send, now=hours * 3600)

    def test_daily_reminder(self):
        for hour in range(24):
            self.run_at(hour)
        self.assertEqual(self.sent, [])
        self.run_at(24)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Auto-commits paused since", self.sent[0])
        self.assertIn("commonplace resume", self.sent[0])
        for hour in range(25, 48):
            self.run_at(hour)
        self.assertEqual(len(self.sent), 1)
        self.run_at(48)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(json.loads(self.path.read_text()),
                         {"since": 0, "until": None, "reminded": 48 * 3600})

    def test_undelivered_reminder_is_retried(self):
        self.deliver = False
        self.run_at(24)
        self.run_at(25)
        self.assertEqual(len(self.sent), 2)
        self.assertNotIn("reminded", json.loads(self.path.read_text()))


class GitTimeoutTests(unittest.TestCase):
    """A Git command that runs too long must be stopped without leaving index.lock."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.lock = root / "index.lock"
        self.args = types.SimpleNamespace(work_tree=root)
        for name, value in (("SLOW_GIT_TIMEOUT", 1), ("GIT_TIMEOUT", 1), ("GIT_STOP_GRACE", 1)):
            patcher = mock.patch.object(commonplace, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(os.environ, {"FAKE_LOCK": str(self.lock)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_git(self, ignore_sigterm=False):
        # Like Git: take the lock, start a helper, work for a long time, and remove
        # the lock on SIGTERM (or, if ignoring SIGTERM, never exit until killed).
        if ignore_sigterm:
            setup, handler = "trap '' TERM", ""  # ignored, and the helper inherits that
        else:
            setup, handler = "", """trap 'kill $child; rm -f "$FAKE_LOCK"; exit 143' TERM"""
        script = Path(self.temp.name) / "git"
        script.write_text(f"""#!/bin/sh
{setup}
touch "$FAKE_LOCK"
sleep 30 &
child=$!
{handler}
while :; do wait $child; done
""")
        script.chmod(0o755)
        self.args.git = str(script)

    def test_timeout_stops_git_gently_and_lock_is_removed(self):
        self.fake_git()
        start = time.monotonic()
        with self.assertRaisesRegex(commonplace.CheckpointError, "took longer than 1s"):
            commonplace.git(self.args, "add", "-A")
        self.assertLess(time.monotonic() - start, 10)
        self.assertFalse(self.lock.exists())

    def test_git_ignoring_sigterm_is_killed(self):
        self.fake_git(ignore_sigterm=True)
        start = time.monotonic()
        with self.assertRaises(commonplace.CheckpointError):
            commonplace.git(self.args, "commit", "-m", "x")
        self.assertLess(time.monotonic() - start, 10)
        self.assertTrue(self.lock.exists())  # SIGKILL leaves it, hence the clear error above
