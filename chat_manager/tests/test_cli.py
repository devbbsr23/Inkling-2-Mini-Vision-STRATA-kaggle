import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
APP_PY = PROJECT_DIR / "app.py"

sys.path.insert(0, str(PROJECT_DIR))
from db import ChatDB  # noqa: E402


def run_cli(args, data_dir=None):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [sys.executable, "-I", "-B", str(APP_PY)]
    if data_dir is not None:
        cmd += ["--data-dir", str(data_dir)]
    cmd += args
    return subprocess.run(
        cmd,
        cwd=str(PROJECT_DIR),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class TestCli(unittest.TestCase):
    def test_init_creates_chat_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            result = run_cli(["init"], data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((data_dir / "chat.db").exists())

    def test_status_prints_schema_version_and_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            run_cli(["init"], data_dir)
            result = run_cli(["status"], data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("schema_version:", result.stdout)
            self.assertIn("wal", result.stdout.lower())

    def test_backup_creates_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            run_cli(["init"], data_dir)
            result = run_cli(["backup"], data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            backups = list((data_dir / "backups").glob("chat_*.db"))
            self.assertTrue(backups)
            jsons = list((data_dir / "backups").glob("*.json"))
            self.assertTrue(jsons)

    def test_verify_backup_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            run_cli(["init"], data_dir)
            run_cli(["backup"], data_dir)
            backup_file = sorted((data_dir / "backups").glob("chat_*.db"))[0]
            result = run_cli(["verify", str(backup_file)], data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_verify_nonexistent_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            run_cli(["init"], data_dir)
            result = run_cli(["verify", str(data_dir / "backups" / "nope.db")], data_dir)
            self.assertNotEqual(result.returncode, 0)

    def test_backups_lists_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            run_cli(["init"], data_dir)
            run_cli(["backup"], data_dir)
            result = run_cli(["backups"], data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("chat_", result.stdout)

    def test_list_exit_0(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            run_cli(["init"], data_dir)
            result = run_cli(["list"], data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_search_returns_exit_0(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            run_cli(["init"], data_dir)
            db_path = data_dir / "chat.db"
            with ChatDB(db_path) as db:
                conv_id = db.create_conversation(title="Test Conv")["conversation_id"]
                db.append_message(conv_id, "user", "hello world uniqueword")
            result = run_cli(["search", "uniqueword"], data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_search_snippet_not_full_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            run_cli(["init"], data_dir)
            db_path = data_dir / "chat.db"
            long_body = ("lorem ipsum " * 450) + "needleword"   # ~5000 chars
            with ChatDB(db_path) as db:
                conv_id = db.create_conversation(title="Long Conv")["conversation_id"]
                db.append_message(conv_id, "user", long_body)
            result = run_cli(["search", "needleword"], data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("needleword", result.stdout)          # the hit is really reported (not a vacuous pass)
            self.assertLess(len(result.stdout), 1000)           # ... as a short snippet, not the 5000-char body

    def test_restore_into_new_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_dir = Path(tmp) / "src"
            dst_dir = Path(tmp) / "dst"
            run_cli(["init"], src_dir)
            run_cli(["backup"], src_dir)
            backup_file = sorted((src_dir / "backups").glob("chat_*.db"))[0]
            result = run_cli(["restore", str(backup_file)], dst_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((dst_dir / "chat.db").exists())

    def test_restore_without_replace_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            run_cli(["init"], data_dir)
            run_cli(["backup"], data_dir)
            backup_file = sorted((data_dir / "backups").glob("chat_*.db"))[0]
            result = run_cli(["restore", str(backup_file)], data_dir)
            self.assertNotEqual(result.returncode, 0)

    def test_unknown_subcommand_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            result = run_cli(["bogus"], data_dir)
            self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
