import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("update_boards", ROOT / "scripts/update_boards.py")
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


class UpdateBoardsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_loads_unique_addresses_including_disabled_drones(self):
        path = self.root / "drones.yaml"
        path.write_text("'1.1': {ip: 192.0.2.1, to_run: true}\n"
                        "'1.2': {ip: 192.0.2.1, to_run: false}\n"
                        "'2.1': {ip: 192.0.2.2, to_run: false}\n")
        self.assertEqual(updater.load_boards(path), {
            "192.0.2.1": ["1.1", "1.2"], "192.0.2.2": ["2.1"]})
        path.write_text("'1.1': {ip: 192.0.2.1}\n'1.2': {ip: 192.0.2.2}\n")
        with self.assertRaisesRegex(ValueError, "conflicting"):
            updater.load_boards(path)
        path.write_text("'1.1': {ip: invalid}\n")
        with self.assertRaisesRegex(ValueError, "invalid IP"):
            updater.load_boards(path)

    def test_git_updates_default_and_override_and_refuses_divergence(self):
        source = self.root / "source repo"
        board = self.root / "board repo"
        git("init", "-b", "test-branch", str(source), cwd=self.root)
        git("config", "user.email", "test@example.com", cwd=source)
        git("config", "user.name", "Test", cwd=source)
        (source / "file").write_text("one")
        git("add", "file", cwd=source)
        git("commit", "-m", "initial", cwd=source)
        git("clone", str(source), str(board), cwd=self.root)
        git("config", "user.email", "test@example.com", cwd=board)
        git("config", "user.name", "Test", cwd=board)
        (source / "file").write_text("two")
        git("commit", "-am", "second", cwd=source)

        def run(source_override):
            return subprocess.run(updater.update_command(str(board), source_override),
                                  shell=True, capture_output=True, text=True)

        result = run(None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((board / "file").read_text(), "two")
        (source / "file").write_text("three")
        git("commit", "-am", "third", cwd=source)
        result = run(str(source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((board / "file").read_text(), "three")
        (source / "file").write_text("source commit")
        git("commit", "-am", "source", cwd=source)
        (board / "file").write_text("uncommitted")
        result = run(str(source))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((board / "file").read_text(), "uncommitted")
        (board / "file").write_text("board commit")
        git("commit", "-am", "board", cwd=board)
        result = run(str(source))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((board / "file").read_text(), "board commit")

    def test_ssh_output_is_drained_and_client_is_closed(self):
        class Channel:
            def __init__(self):
                self.output = [b"one", b"two"]
                self.errors = [b"warning"]

            def recv_ready(self):
                return bool(self.output)

            def recv_stderr_ready(self):
                return bool(self.errors)

            def recv(self, size):
                return self.output.pop(0)

            def recv_stderr(self, size):
                return self.errors.pop(0)

            def exit_status_ready(self):
                return True

            def recv_exit_status(self):
                return 0

        client = mock.Mock()
        client.exec_command.return_value = (mock.Mock(), types.SimpleNamespace(channel=Channel()), mock.Mock())
        with mock.patch.object(updater.paramiko, "SSHClient", return_value=client), \
             mock.patch.object(updater.time, "sleep"):
            result = updater.update_board("192.0.2.1", "xilinx", None, "command", 10)
        self.assertEqual(result, (0, "onetwo", "warning"))
        client.load_system_host_keys.assert_called_once()
        client.close.assert_called_once()

    def test_ssh_timeout_closes_client(self):
        client = mock.Mock()
        channel = mock.Mock()
        channel.recv_ready.return_value = False
        channel.recv_stderr_ready.return_value = False
        channel.exit_status_ready.return_value = False
        client.exec_command.return_value = (mock.Mock(), types.SimpleNamespace(channel=channel), mock.Mock())
        with mock.patch.object(updater.paramiko, "SSHClient", return_value=client), \
             mock.patch.object(updater.time, "monotonic", side_effect=[0, 11]):
            with self.assertRaises(TimeoutError):
                updater.update_board("192.0.2.1", "xilinx", None, "command", 10)
        client.close.assert_called_once()

    def test_reports_each_board_and_continues_after_failure(self):
        (self.root / "list.yaml").write_text(
            "'1.1': {ip: 192.0.2.1}\n'1.2': {ip: 192.0.2.1}\n"
            "'2.1': {ip: 192.0.2.2}\n")
        cfg = types.SimpleNamespace(master_drone_list_file="list.yaml",
                                    ssh_user="xilinx", ssh_pass="password")
        output = io.StringIO()
        with mock.patch.object(updater, "ROOT", self.root), \
             mock.patch.dict(sys.modules, {"cfg": types.SimpleNamespace(_cfg_queen=cfg)}), \
             mock.patch.object(updater, "update_board",
                               side_effect=[OSError("unreachable"), (0, "updated\n", "")]) as update, \
             contextlib.redirect_stdout(output):
            result = updater.main([])
        self.assertEqual(result, 1)
        self.assertEqual(update.call_count, 2)
        self.assertIn("192.0.2.1 (drones 1.1, 1.2): FAILED: unreachable", output.getvalue())
        self.assertIn("192.0.2.2 (drones 2.1): OK", output.getvalue())
        self.assertIn("1 succeeded, 1 failed", output.getvalue())

    def test_nonzero_git_status_is_failure(self):
        (self.root / "list.yaml").write_text("'1.1': {ip: 192.0.2.1}\n")
        cfg = types.SimpleNamespace(master_drone_list_file="list.yaml",
                                    ssh_user="xilinx", ssh_pass=None)
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(updater, "ROOT", self.root), \
             mock.patch.dict(sys.modules, {"cfg": types.SimpleNamespace(_cfg_queen=cfg)}), \
             mock.patch.object(updater, "update_board", return_value=(1, "", "git error")), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = updater.main([])
        self.assertEqual(result, 1)
        self.assertIn("FAILED (exit 1)", output.getvalue())
        self.assertIn("git error", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
