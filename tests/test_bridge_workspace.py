from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_bridge import workspace


class PrepareTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = tmp / "repo 測試\u2028name\u00a0"
        self.root.mkdir()
        self.trees = tmp / "work trees"

    def test_clean_then_dirty_detached_linked_worktree(self):
        git = workspace._git
        git(self.root, "init", "--template=")
        sub = Path("sub dir")
        (self.root / sub).mkdir()
        (self.root / sub / "file.txt").write_text("base\n")
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")
        base = git(self.root, "rev-parse", "HEAD").strip()

        def check_prepare(root, task, dirty):
            with patch.object(workspace, "_git", wraps=git) as calls:
                job = workspace.prepare(root / sub, "workspace_write", "agent", task, self.trees)
            self.assertEqual([c.args[1] for c in calls.call_args_list],
                             ["rev-parse", "config", "status", "worktree"])
            tree = self.trees / ("agent-" + task)
            self.assertEqual(job, {
                "project": str(root), "cwd": str(tree / sub), "worktree": str(tree),
                "base_commit": base, "branch": "ai/agent/" + task,
                "dirty_base": dirty, "mode": "workspace_write",
            })
            self.assertEqual((tree / sub / "file.txt").read_text(), "base\n")
            return tree

        linked = check_prepare(self.root, "clean", False)
        git(linked, "checkout", "--detach")
        (linked / "untracked.txt").write_text("user edit\n")
        tree = check_prepare(linked, "dirty", True)
        self.assertFalse((tree / "untracked.txt").exists())
        self.assertEqual((linked / "untracked.txt").read_text(), "user edit\n")

    def test_unborn_head_even_with_file_named_head(self):
        workspace._git(self.root, "init", "--template=")
        (self.root / "HEAD").touch()
        with patch.object(workspace, "_git", wraps=workspace._git) as calls:
            with self.assertRaisesRegex(RuntimeError, "rev-parse"):
                workspace.prepare(self.root, "workspace_write", "agent", "task", self.trees)
        self.assertEqual(calls.call_count, 1)
        self.assertFalse(self.trees.exists())

    def test_incomplete_or_ambiguous_rev_parse_output(self):
        for info in (f"{self.root}\n", f"{self.root}\nHEAD\n", f"relative\n{'a' * 40}\n"):
            with self.subTest(info=info), patch.object(workspace, "_git", return_value=info) as git:
                with self.assertRaisesRegex(RuntimeError, "Invalid Git"):
                    workspace.prepare(self.root, "workspace_write", "agent", "task", self.trees)
                git.assert_called_once()

    def test_filter_blocks_status_and_checkout(self):
        info = f"{self.root}\n{'a' * 64}\n"
        with patch.object(workspace, "_git", side_effect=[info, "filter.test.clean command\n"]) as calls:
            with self.assertRaisesRegex(RuntimeError, "checkout filters"):
                workspace.prepare(self.root, "workspace_write", "agent", "task", self.trees)
        self.assertEqual(calls.call_args.args, (self.root, "config", "--local", "--includes",
                                               "--get-regexp", r"^filter\..*\.(clean|smudge|process)$"))
        self.assertFalse(self.trees.exists())

    def test_read_only_skips_git(self):
        with patch.object(workspace, "_git") as git:
            job = workspace.prepare(self.root, "read_only", "agent", "task", self.trees)
        git.assert_not_called()
        self.assertEqual(job, {"project": str(self.root), "cwd": str(self.root), "base_commit": None,
                               "branch": None, "dirty_base": False, "mode": "read_only"})
