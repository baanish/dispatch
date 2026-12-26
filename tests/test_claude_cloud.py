import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dispatch import cli, processes

SESSION = "session_01AbCdEfGh"
LINK = f"https://claude.ai/code/{SESSION}"
WAIT_ARGV = ["/bin/claude", "--cloud", cli.CLOUD_WAIT_MESSAGE]
SEND_ARGV = ["/bin/claude", "-p", "--cloud", SESSION, "--output-format", "json"]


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
            patch.object(cli, "which_outside_cwd", return_value="/bin/claude"))
        self.prompt = self.enterContext(patch("builtins.input", return_value=LINK))
        self.run_process = subprocess.run
        self.launch = self.enterContext(patch("subprocess.run"))
        self.sent = subprocess.CompletedProcess([], 0, b'{"ok": true}', b"")
        self.launch.side_effect = lambda argv, **kwargs: (
            self.sent if "-p" in argv else subprocess.CompletedProcess(argv, 0))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))

    def argvs(self):
        return [call.args[0] for call in self.launch.call_args_list]

    def test_the_brief_goes_over_stdin_and_never_on_a_command_line(self):
        self.assertEqual(cli.run_verb(self.args), cli.EXIT_OK)
        self.assertEqual(self.argvs(), [WAIT_ARGV, SEND_ARGV])
        started, sent = self.launch.call_args_list
        self.assertEqual(started.kwargs, {"env": {"AGENT_DEPTH": "0"}})
        self.assertEqual(sent.kwargs["env"], {"AGENT_DEPTH": "0"})
        self.assertEqual(sent.kwargs["input"],
                         b"Task brief:\n\n--help\nReport the current branch.")
        self.prompt.assert_called_once()
        self.assertIn("Check the session", self.output.getvalue())
        self.assertIn(LINK, self.output.getvalue())

    def test_a_brief_past_the_windows_command_line_limit_arrives_whole(self):
        brief = "".join(f"line {n}: caf\u00e9 \u6f22 \U0001f680\n" for n in range(6000))
        self.assertGreater(len(brief), 100_000)
        self.brief.write_text(brief, encoding="utf-8")
        received = self.brief.parent / "received"
        child = ("import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes("
                 "sys.stdin.buffer.read()); print('{\"ok\": true}')")

        def launch(argv, **kwargs):
            if "-p" not in argv:
                return subprocess.CompletedProcess(argv, 0)
            return self.run_process([sys.executable, "-c", child, str(received)],
                                    **{**kwargs, "env": None})

        self.launch.side_effect = launch
        self.assertEqual(cli.run_verb(self.args), cli.EXIT_OK)
        self.assertEqual(received.read_bytes(), f"Task brief:\n\n{brief}".encode())

    def test_the_link_forms_claude_accepts_name_the_same_session(self):
        for pasted in (f" {LINK}\n", f"claude.ai/code/{SESSION}", SESSION, f"{LINK}?from=cli&m=0"):
            with self.subTest(pasted=pasted):
                self.launch.reset_mock()
                self.prompt.return_value = pasted
                self.assertEqual(cli.run_verb(self.args), cli.EXIT_OK)
                self.assertEqual(self.argvs(), [WAIT_ARGV, SEND_ARGV])

    def test_no_brief_is_sent_without_a_valid_session_link(self):
        for pasted in ("", "--help", "https://claude.ai/code", f"{LINK} --help", f"{LINK}/x",
                       f"https://claude.ai.example.com/code/{SESSION}", EOFError, KeyboardInterrupt):
            with self.subTest(pasted=repr(pasted)), redirect_stderr(io.StringIO()) as errors:
                self.launch.reset_mock()
                self.prompt.side_effect = [pasted]
                self.assertEqual(cli.run_verb(self.args), cli.EXIT_FAILED)
                self.assertEqual(self.argvs(), [WAIT_ARGV])
                self.assertIn("started but has no brief", errors.getvalue())
                self.assertIn("link Claude printed above", errors.getvalue())
        self.assertEqual(self.output.getvalue(), "")

    def test_a_failed_send_names_the_session_left_without_a_brief(self):
        reply = json.dumps({"ok": False, "error": "Session not found"}).encode()
        self.sent = subprocess.CompletedProcess([], 1, reply, b"")
        self.assertEqual(cli.run_verb(self.args), cli.EXIT_FAILED)
        self.assertIn("started but has no brief: Session not found", self.errors.getvalue())
        self.assertIn(LINK, self.errors.getvalue())
        self.assertEqual(self.output.getvalue(), "")

    def test_an_unconfirmed_send_is_not_reported_as_sent_or_as_failed(self):
        for reply in (b"", b"[]", b'{"ok": true}'):
            with self.subTest(reply=reply), redirect_stderr(io.StringIO()) as errors:
                self.sent = subprocess.CompletedProcess([], 1, reply, b"policy off")
                self.assertEqual(cli.run_verb(self.args), cli.EXIT_FAILED)
                self.assertIn("did not confirm the send", errors.getvalue())
                self.assertIn("policy off", errors.getvalue())
                self.assertIn(LINK, errors.getvalue())
        self.assertEqual(self.output.getvalue(), "")

    def test_windows_does_not_fall_back_to_a_checkout_executable(self):
        self.lookup.return_value = None
        with patch.object(cli, "IS_WINDOWS", True):
            self.assertEqual(cli.run_verb(self.args), cli.EXIT_USAGE)
        self.lookup.assert_called_once_with("claude.exe")
        self.launch.assert_not_called()

    def test_a_checkout_copy_of_claude_neither_runs_nor_hides_the_installed_one(self):
        self.lookup.side_effect = processes.which_outside_cwd
        name = "claude.exe" if cli.IS_WINDOWS else "claude"
        root = self.brief.parent
        checkout, installed = root / "checkout", root / "installed"
        for directory in (checkout, checkout / "bin", installed):
            directory.mkdir()
            (directory / name).touch(mode=0o755)
        planted = ["", os.curdir, "bin", str(checkout)]
        with chdir(checkout):
            with patch.dict(os.environ, PATH=os.pathsep.join(planted)):
                self.assertEqual(cli.run_verb(self.args), cli.EXIT_USAGE)
            self.launch.assert_not_called()
            with patch.dict(os.environ, PATH=os.pathsep.join([*planted, str(installed)])):
                self.assertEqual(cli.run_verb(self.args), cli.EXIT_OK)
        self.assertEqual({argv[0] for argv in self.argvs()}, {str(installed / name)})

    def test_launch_failure_is_not_a_successful_handoff(self):
        self.launch.side_effect = [subprocess.CompletedProcess([], 1)]
        self.assertEqual(cli.run_verb(self.args), cli.EXIT_FAILED)
        self.prompt.assert_not_called()
        self.assertEqual(self.output.getvalue(), "")

    def test_no_launch_without_write_consent_or_a_terminal_or_from_a_worker(self):
        with self.assertRaises(SystemExit):
            cli.run_verb(self.args[:-1])
        with patch.dict(os.environ, AGENT_DEPTH="1"):
            self.assertEqual(cli.run_verb(self.args), cli.EXIT_USAGE)
        self.terminal.return_value = False
        self.assertEqual(cli.run_verb(self.args), cli.EXIT_USAGE)
        self.launch.assert_not_called()
