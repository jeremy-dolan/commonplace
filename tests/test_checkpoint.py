import fcntl
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "commonplace.py"
_spec = importlib.util.spec_from_file_location("commonplace", SCRIPT)
commonplace = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(commonplace)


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

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.work), *args], stderr=subprocess.STDOUT).decode().strip()

    def write(self, path, content):
        (self.work / path).write_text(content)

    def run_checkpoint(self, *args, ok=True):
        result = subprocess.run([sys.executable, str(SCRIPT), "checkpoint", "--work-tree", str(self.work),
                                 "--git-dir", str(self.repo), *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return result.stdout + result.stderr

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
        self.assertIn("2 added, 1 modified, 1 deleted", self.run_checkpoint())
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertNotIn("manual.pdf", self.git("ls-files"))
        self.assertEqual((self.work / "README.md").read_text(), "changed")

    def test_dry_run_preserves_index_and_head(self):
        self.write("new.md", "new")
        head = self.git("rev-parse", "HEAD")
        index = (self.repo / "index").read_bytes()
        self.assertIn("new.md", self.run_checkpoint("--dry-run"))
        self.assertEqual(head, self.git("rev-parse", "HEAD"))
        self.assertEqual(index, (self.repo / "index").read_bytes())

    def test_manual_stage_refused(self):
        self.write("README.md", "manual")
        self.git("add", "README.md")
        self.assertIn("already has staged", self.run_checkpoint(ok=False))
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "README.md")

    def test_all_deletions_refused_and_override(self):
        for p in self.work.glob("*.md"):
            p.unlink()
        self.assertIn("large deletion", self.run_checkpoint(ok=False))
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertIn("2 deleted", self.run_checkpoint("--allow-large-deletions"))
        self.assertEqual(self.git("ls-files"), "")

    def test_wrong_repo_refused(self):
        other = self.repo.parent / "other.git"
        other.mkdir()
        self.assertIn("does not match", self.run_checkpoint("--git-dir", str(other), ok=False))

    def test_git_dir_found_from_work_tree(self):
        self.write("new.md", "new")
        result = subprocess.run([sys.executable, str(SCRIPT), "checkpoint", "--work-tree", str(self.work)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1 added", result.stdout)

    def test_git_dir_inside_work_tree_refused(self):
        plain = Path(self.temp.name) / "plain"
        plain.mkdir()
        subprocess.check_call(["git", "init", "-q", str(plain)])
        result = subprocess.run([sys.executable, str(SCRIPT), "checkpoint", "--work-tree", str(plain)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("inside the working tree", result.stderr)
        self.assertFalse((plain / "checkpoint.lock").exists())

    def test_no_command_shows_help(self):
        result = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("install", result.stdout)
        self.assertEqual(self.git("status", "--porcelain"), "")

    @unittest.skipUnless(sys.platform == "darwin", "LaunchAgents are macOS-only")
    def test_install_show_prints_plist_without_installing(self):
        home = Path(self.temp.name) / "home"
        home.mkdir()
        result = subprocess.run([sys.executable, str(SCRIPT), "install", "--show", "--work-tree", str(self.work)],
                                capture_output=True, env={**os.environ, "HOME": str(home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        config = plistlib.loads(result.stdout)
        arguments = config["ProgramArguments"]
        self.assertEqual(arguments[2], "checkpoint")
        self.assertIn("--notify", arguments)
        self.assertEqual(arguments[arguments.index("--git-dir") + 1], str(self.repo.resolve()))
        self.assertEqual(config["StartInterval"], 3600)
        # Apple's Python writes a bytecode cache under ~/Library/Caches, so check
        # only that no LaunchAgent was written.
        self.assertFalse((home / "Library/LaunchAgents").exists())

    @unittest.skipUnless(sys.platform == "darwin", "LaunchAgents are macOS-only")
    def test_status_reads_installed_plist(self):
        home = Path(self.temp.name) / "home"
        agents = home / "Library/LaunchAgents"
        agents.mkdir(parents=True)
        env = {**os.environ, "HOME": str(home)}
        plist = subprocess.run([sys.executable, str(SCRIPT), "install", "--show", "--work-tree", str(self.work)],
                               capture_output=True, env=env, check=True).stdout
        (agents / f"{commonplace.LABEL}.plist").write_bytes(plist)
        (self.repo.parent / "checkpoint-state.json").write_text('{"failing": true, "since": 0}')
        result = subprocess.run([sys.executable, str(SCRIPT), "status"], capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Git dir:      {self.repo.resolve()}", result.stdout)
        self.assertIn(": initial", result.stdout)
        self.assertIn("failing since", result.stdout)
        self.assertIn("(no log yet)", result.stdout)

    def test_lock(self):
        self.write("new.md", "new")
        with (self.repo.parent / "checkpoint.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("skipped", self.run_checkpoint("--dry-run"))
        self.assertIn("1 added", self.run_checkpoint())

    def test_detached_head(self):
        self.git("checkout", "--detach")
        self.assertIn("detached", self.run_checkpoint(ok=False))

    def test_unborn_branch(self):
        # Remove the current branch ref, then empty the index: simulate fresh init.
        self.git("update-ref", "-d", "refs/heads/main")
        self.git("read-tree", "--empty")
        self.assertIn("2 added", self.run_checkpoint())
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

    def test_corrupt_state_treated_as_working(self):
        self.state.write_text("not json")
        self.run_at(0, "boom")
        self.assertIn("Checkpoint failed", self.sent[0])


if __name__ == "__main__":
    unittest.main()
