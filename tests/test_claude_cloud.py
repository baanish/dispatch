import errno
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dispatch import cli


class ClaudeCloudTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.brief = Path(directory.name) / "brief.md"
        self.brief.write_text("--help\nReport the current branch.", encoding="utf-8")
        self.args = ["claude-cloud", str(self.brief), "--write"]
        self.enterContext(patch.dict(os.environ, clear=True, AGENT_DEPTH="0",
                                     ANTHROPIC_API_KEY="unused", ANTHROPIC_AUTH_TOKEN="unused"))
        self.terminal = self.enterContext(patch.object(cli, "stdio_is_tty", return_value=True))
        self.lookup = self.enterContext(
            patch.object(cli, "which_absolute", return_value="/bin/claude"))
        self.launch = self.enterContext(patch("subprocess.run"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))

    def test_launch_leaves_the_session_link_on_the_terminal_and_does_not_claim_an_answer(self):
        self.launch.return_value.returncode = 0
        self.assertEqual(cli.run_verb(self.args), cli.EXIT_OK)
        self.launch.assert_called_once_with(
            ["/bin/claude", "--cloud", "Task brief:\n\n--help\nReport the current branch."],
            env={"AGENT_DEPTH": "0"})
        self.assertIn("Launch only", self.output.getvalue())

    def test_windows_does_not_fall_back_to_a_checkout_executable(self):
        self.lookup.return_value = None
        with patch.object(cli, "IS_WINDOWS", True):
            self.assertEqual(cli.run_verb(self.args), cli.EXIT_USAGE)
        self.lookup.assert_called_once_with("claude.exe")
        self.launch.assert_not_called()

    def test_oversized_brief_reports_how_to_retry(self):
        self.brief.write_text("x" * 150000, encoding="utf-8")
        windows_error = OSError()
        windows_error.winerror = 206
        for error in (OSError(errno.E2BIG, "too long"), windows_error):
            with self.subTest(error=error), redirect_stderr(io.StringIO()) as errors:
                self.launch.side_effect = error
                self.assertEqual(cli.run_verb(self.args), cli.EXIT_USAGE)
                self.assertIn("shorten the brief", errors.getvalue())

    def test_launch_failure_is_not_a_successful_handoff(self):
        self.launch.return_value.returncode = 1
        self.assertEqual(cli.run_verb(self.args), cli.EXIT_FAILED)
        self.assertEqual(self.output.getvalue(), "")

    def test_no_launch_without_write_consent_or_a_terminal_or_from_a_worker(self):
        with self.assertRaises(SystemExit):
            cli.run_verb(self.args[:-1])
        with patch.dict(os.environ, AGENT_DEPTH="1"):
            self.assertEqual(cli.run_verb(self.args), cli.EXIT_USAGE)
        self.terminal.return_value = False
        self.assertEqual(cli.run_verb(self.args), cli.EXIT_USAGE)
        self.launch.assert_not_called()
