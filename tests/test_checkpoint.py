import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "commonplace-checkpoint.py"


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
        result = subprocess.run([sys.executable, str(SCRIPT), "--work-tree", str(self.work),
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


if __name__ == "__main__":
    unittest.main()
