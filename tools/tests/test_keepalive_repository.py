"""The keepalive pushes one empty commit only when the branch is stale."""

import datetime
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import keepalive_repository as keepalive

PROJECT = Path(__file__).resolve().parents[2]
WORKSPACE_TMP = PROJECT.parents[1] / "tmp" if os.name == "nt" else Path(tempfile.gettempdir())
DAY = 86400


class KeepaliveDecisionTest(unittest.TestCase):
    def test_stale_tip_is_due_and_fresh_or_future_tip_is_not(self):
        now = 2_000_000_000
        self.assertFalse(keepalive.should_keepalive(now, now, 30))
        self.assertFalse(keepalive.should_keepalive(now - 29 * DAY, now, 30))
        self.assertTrue(keepalive.should_keepalive(now - 30 * DAY, now, 30))
        self.assertTrue(keepalive.should_keepalive(now - 45 * DAY, now, 30))
        self.assertFalse(keepalive.should_keepalive(now + DAY, now, 30))

    def test_authenticated_url_only_changes_http_remotes(self):
        self.assertEqual(
            "https://x-access-token:secret@github.com/owner/repo.git",
            keepalive.authenticated_url("https://github.com/owner/repo.git", "secret"),
        )
        self.assertEqual(
            "https://github.com/owner/repo.git",
            keepalive.authenticated_url("https://github.com/owner/repo.git", None),
        )
        local = "C:/Users/fixture/remote.git"
        self.assertEqual(local, keepalive.authenticated_url(local, "secret"))
        self.assertEqual(
            "git@github.com:owner/repo.git",
            keepalive.authenticated_url("git@github.com:owner/repo.git", "secret"),
        )


class KeepaliveGitTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=WORKSPACE_TMP, prefix="keepalive-test-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.remote = self.root / "remote.git"
        self.work = self.root / "work"
        self.work.mkdir()
        self.git(self.root, "init", "--quiet", "--bare", "--initial-branch=main", str(self.remote))
        self.source = self.root / "source"
        self.source.mkdir()
        self.git(self.source, "init", "--quiet", "--initial-branch=main")
        (self.source / "README.md").write_text("fixture\n", encoding="utf-8")
        self.git(self.source, "add", "README.md")
        now = datetime.datetime.now(datetime.timezone.utc).timestamp()
        self.old_epoch = int(now) - 40 * DAY
        self.git(self.source, "commit", "--quiet", "-m", "Initial commit", epoch=self.old_epoch)
        self.git(self.source, "remote", "add", "origin", self.remote.as_posix())
        self.git(self.source, "push", "--quiet", "origin", "main")
        self.old_sha = self.rev(self.source, "HEAD")
        self.git(self.work, "init", "--quiet", "--initial-branch=main")
        self.git(self.work, "remote", "add", "origin", self.remote.as_posix())

    def git(self, directory, *args, epoch=None):
        env = dict(os.environ)
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
        if epoch is not None:
            stamp = f"{epoch} +0000"
            env["GIT_AUTHOR_DATE"] = stamp
            env["GIT_COMMITTER_DATE"] = stamp
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
             "-C", str(directory), *args],
            check=True, text=True, encoding="utf-8", errors="replace", capture_output=True,
            env=env,
        )

    def rev(self, directory, revision):
        return self.git(directory, "rev-parse", revision).stdout.strip()

    def run_tool(self, *args):
        env = {key: value for key, value in os.environ.items()
               if key not in ("GITHUB_TOKEN", "GITHUB_STEP_SUMMARY")}
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, "-B", str(TOOLS / "keepalive_repository.py"), *args],
            cwd=self.work, env=env, text=True, encoding="utf-8", errors="replace",
            capture_output=True,
        )

    def test_stale_branch_gets_one_empty_commit_and_the_next_run_is_a_no_op(self):
        result = self.run_tool("--max-age-days", "30")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        new_sha = self.rev(self.remote, "refs/heads/main")
        self.assertNotEqual(self.old_sha, new_sha)
        self.assertEqual(self.old_sha, self.rev(self.remote, f"{new_sha}^"))
        self.assertEqual(self.rev(self.remote, f"{self.old_sha}^{{tree}}"),
                         self.rev(self.remote, f"{new_sha}^{{tree}}"))
        subject = self.git(self.remote, "log", "-1", "--format=%s", new_sha).stdout.strip()
        self.assertEqual(keepalive.COMMIT_SUBJECT, subject)
        author = self.git(self.remote, "log", "-1", "--format=%an <%ae>", new_sha).stdout.strip()
        self.assertEqual(f"{keepalive.COMMIT_NAME} <{keepalive.COMMIT_EMAIL}>", author)

        second = self.run_tool("--max-age-days", "30")
        self.assertEqual(0, second.returncode, second.stdout + second.stderr)
        self.assertEqual(new_sha, self.rev(self.remote, "refs/heads/main"))
        self.assertIn("无需保活", second.stdout)

    def test_fresh_branch_is_not_touched(self):
        (self.source / "fresh.txt").write_text("fresh\n", encoding="utf-8")
        self.git(self.source, "add", "fresh.txt")
        self.git(self.source, "commit", "--quiet", "-m", "Fresh commit")
        self.git(self.source, "push", "--quiet", "origin", "main")
        fresh_sha = self.rev(self.remote, "refs/heads/main")
        result = self.run_tool("--max-age-days", "30")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(fresh_sha, self.rev(self.remote, "refs/heads/main"))
        self.assertIn("无需保活", result.stdout)

    def test_dry_run_reports_but_never_commits(self):
        result = self.run_tool("--max-age-days", "30", "--dry-run")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(self.old_sha, self.rev(self.remote, "refs/heads/main"))
        self.assertIn("dry-run", result.stdout)


if __name__ == "__main__":
    unittest.main()
