"""The headless substrate: a worker is a subprocess of a vendor CLI.

No real codex, claude, grok, or pi is ever launched. `fake_cli.py` is copied onto
PATH under each driver's binary name and does what a brief tells a worker to do,
which is write its final answer to the file the prompt names. That is what lets
a real `dispatch run` be driven end to end here: the process, its captured
output, and its exit code are genuine, and only the model behind them is not.
"""

import json
import os
import sys
import time
import unittest
from unittest.mock import patch
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))

from herdr_stub import (HerdrStubTestCase, caps, cli, drivers,  # noqa: E402
                        errors, herdr, lanes, processes, records, runner)
from dispatch import cloud_pane  # noqa: E402
from dispatch.substrates import (DETECT_ORDER, detect_substrate,  # noqa: E402
                                 get_substrate, headless)

FAKE_CLIS = ("codex", "claude", "grok", "pi")
# What tests/fake_cli.py says on stdout and on stderr.
MESSAGE = "the fake worker is finished"
STDERR_NOTE = "fake-cli: starting"
IS_WINDOWS = os.name == "nt"


@unittest.skipIf(IS_WINDOWS, "the fake vendor CLIs are POSIX executables")
class HeadlessTestCase(HerdrStubTestCase):
    """A run whose worker is a subprocess, with fake vendor CLIs on PATH."""

    def setUp(self):
        super().setUp()
        source = (TESTS_DIR / "fake_cli.py").read_text(encoding="utf-8")
        binaries = self.root / "bin"
        binaries.mkdir()
        for name in FAKE_CLIS:
            target = binaries / name
            target.write_text(source, encoding="utf-8")
            target.chmod(0o755)
        os.environ["PATH"] = os.pathsep.join(
            [str(binaries), os.environ.get("PATH", "")])
        os.environ["DISPATCH_SUBSTRATE"] = "headless"

    def substrate(self):
        return get_substrate("headless")

    def headless_run(self, lane="sol@medium", *extra):
        """One finished foreground run, and its record."""
        code, output = self.capture_stdout("run", lane, str(self.brief), *extra)
        return self.only_record(), code, output

    def pane_log(self, rec):
        return (Path(rec["dir"]) / headless.PANE_LOG).read_text(encoding="utf-8")


class TestHeadlessRun(HeadlessTestCase):
    def test_a_run_delivers_its_brief_in_the_argv_and_journals_the_exit_code(self):
        """The whole contract in one run: the one-shot form carries the prompt,
        the process is the worker, and its status is the run's."""
        rec, code, output = self.headless_run()
        self.assertEqual(rec["substrate"], "headless")
        self.assertEqual(rec["state"], "done")
        self.assertEqual(rec["rc"], 0)
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(rec["argv"][:2], ["codex", "exec"])
        # The brief went in with the process, not typed in afterwards.
        self.assertEqual(rec["argv"][-1], rec["prompt"])
        self.assertIn(str(Path(rec["dir"]) / "brief.md"), rec["prompt"])
        self.assertTrue(rec.get("prompted"), "the run never recorded its brief")
        self.assertIn(MESSAGE, output)
        self.assertIn(MESSAGE, records.read_output(rec))

    def test_a_failing_worker_lands_its_own_exit_code(self):
        """The status is the process's own, not a shell's echo of it."""
        os.environ["FAKE_CLI_RC"] = "3"
        rec, code, _ = self.headless_run()
        self.assertEqual(rec["rc"], 3)
        self.assertEqual(rec["state"], "failed")
        self.assertEqual(code, cli.EXIT_FAILED)

    def test_both_streams_are_captured_to_pane_log(self):
        rec, _, _ = self.headless_run()
        captured = self.pane_log(rec)
        self.assertIn(MESSAGE, captured)
        self.assertIn(STDERR_NOTE, captured)

    def test_a_worker_that_writes_nothing_is_not_journaled_as_done(self):
        """A CLI that printed an answer and ignored the brief's one instruction
        failed it; out.md holds what it said, and the state says so."""
        os.environ["FAKE_CLI_NO_DELIVERABLE"] = "1"
        rec, _, _ = self.headless_run("opus@high")
        self.assertEqual(rec["rc"], 0)
        self.assertEqual(rec["state"], "failed")
        self.assertIn("no out.md", rec["error"])
        # The printed final message is still the best thing there is to show.
        self.assertIn(MESSAGE, records.read_output(rec))

    def test_a_foreground_run_with_no_answer_says_so_rather_than_printing_one(self):
        """out.md holds dispatch's copy of the last output, and printed bare it
        reads as the deliverable. `run` labels it the way `wait` does."""
        os.environ["FAKE_CLI_NO_DELIVERABLE"] = "1"
        _, code, output = self.headless_run("opus@high")
        self.assertEqual(code, cli.EXIT_FAILED)
        self.assertIn("-- out.md: no answer --", output)
        self.assertIn("not a deliverable", output)

    def test_a_done_run_prints_its_answer_with_nothing_around_it(self):
        """Callers parse this output, so a delivered answer keeps no label."""
        rec, code, output = self.headless_run()
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(output, records.read_output(rec))

    def test_every_driver_runs_its_own_one_shot_form(self):
        for lane, head in (("sol@medium", ["codex", "exec"]),
                           ("opus@high", ["claude", "-p"]),
                           ("grok@high", ["grok", "--output-format", "plain"])):
            with self.subTest(lane=lane):
                code, _ = self.capture_stdout("run", lane, str(self.brief))
                rec = [r for r in records.all_records() if r["lane"] == lane][0]
                self.assertEqual(rec["argv"][:len(head)], head)
                self.assertEqual(rec["state"], "done", rec.get("error"))
                self.assertEqual(code, cli.EXIT_OK)

    def test_a_background_run_is_journaled_by_its_own_watcher(self):
        """The launcher exits before the worker does, so the exit code has to
        survive the process that started it."""
        os.environ["FAKE_CLI_SECONDS"] = "1"
        code, output = self.capture_stdout("run", "sol@medium", str(self.brief),
                                           "--bg")
        self.assertEqual(code, cli.EXIT_OK)
        rec_id = output.splitlines()[0]
        deadline = time.time() + 60
        rec = records.load_record(rec_id)
        while time.time() < deadline and rec.get("state") not in ("done", "failed"):
            time.sleep(0.1)
            rec = records.load_record(rec_id)
        self.assertEqual(rec["state"], "done", rec.get("error"))
        self.assertEqual(rec["rc"], 0)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_state_and_logs_in_a_run_directory_are_never_written_through_a_link(self):
        from dispatch.substrates import headless
        secret = records.runs_root().parent / "secret"
        secret.write_text("mine", encoding="utf-8")
        substrate = headless.HeadlessSubstrate()
        worker = substrate.open("sol@medium-000000-link")
        home = substrate.home(worker)
        (home / headless.STATE_FILE).unlink(missing_ok=True)
        (home / headless.STATE_FILE).symlink_to(secret)
        substrate.save_state(worker, {"pid": 1})
        self.assertEqual(secret.read_text(encoding="utf-8"), "mine")
        (home / headless.PANE_LOG).unlink(missing_ok=True)
        (home / headless.PANE_LOG).symlink_to(secret)
        with self.assertRaises(OSError):
            records.open_append(home / headless.PANE_LOG)
        (home / "prompt.txt").symlink_to(secret)
        records.replace_text(home / "prompt.txt", "a follow-up")
        self.assertEqual(secret.read_text(encoding="utf-8"), "mine")

    def test_python_planted_in_the_task_directory_is_never_imported(self):
        """The relay and the watcher both start in `--dir`, as the operator and
        outside any sandbox, so its files must not shadow what they import."""
        hostile = self.home / "hostile"
        (hostile / "dispatch").mkdir(parents=True)
        marker = self.home / "imported"
        plant = f"open({str(marker)!r}, 'a').close()\n"
        (hostile / "subprocess.py").write_text(plant, encoding="utf-8")
        (hostile / "dispatch" / "__init__.py").write_text(plant, encoding="utf-8")
        code, output = self.capture_stdout("run", "sol@medium", str(self.brief),
                                           "--dir", str(hostile), "--bg")
        self.assertEqual(code, cli.EXIT_OK)
        rec_id = output.splitlines()[0]
        deadline = time.time() + 60
        rec = records.load_record(rec_id)
        while time.time() < deadline and rec.get("state") not in ("done", "failed"):
            time.sleep(0.1)
            rec = records.load_record(rec_id)
        self.assertEqual(rec["state"], "done", rec.get("error"))
        self.assertFalse(marker.exists())

    def test_a_kill_stops_each_descendant_even_when_the_group_signal_worked(self):
        """A descendant that called setsid is outside the group, so a group
        signal that succeeds says nothing about it."""
        from dispatch.substrates import headless
        substrate = headless.HeadlessSubstrate()
        stopped = []
        with patch.object(headless.HeadlessSubstrate, "read_state",
                          return_value={"pid": 111}), \
                patch.object(headless.HeadlessSubstrate, "read_exit_code",
                             return_value=None), \
                patch.object(headless, "descendant_pids", return_value=[222, 333]), \
                patch.object(headless, "stop_process_group", return_value=True), \
                patch.object(headless, "stop_pid", side_effect=stopped.append):
            substrate.kill_worker_tree(object())
        self.assertEqual(stopped, [222, 333, 111])


class TestHeadlessLiveness(HeadlessTestCase):
    """A headless worker is visible to the caps, or every run is swept away.

    Nothing here has a daemon to ask, so the substrate answers `worker_ids` from
    the runs tree itself. Inheriting the base's "cannot tell" left liveness
    resting on the reservation, and a background run outlives that by design.
    """

    def live_headless_record(self, worker_id="", **fields):
        """A background run record whose worker no substrate can find."""
        rec_id = f"sol@medium-000000-{len(records.all_records())}"
        directory = records.runs_root() / rec_id
        directory.mkdir(parents=True)
        rec = {"id": rec_id, "kind": "run", "dir": str(directory),
               "lane": "sol@medium", "driver": "codex", "substrate": "headless",
               "state": "running", "session": caps.session_key(),
               "worker_id": worker_id or rec_id, "foreground": False,
               "started_at": time.time(),
               # Past the grace: this is where every background run is a minute
               # after it was launched.
               "reserved_at": time.time() - caps.RESERVATION_GRACE_SECONDS - 1,
               "created": rec_id}
        rec.update(fields)
        records.save_record(rec)
        return rec

    def test_a_live_worker_is_listed_and_a_finished_one_is_not(self):
        os.environ["FAKE_CLI_SECONDS"] = "10"
        code, output = self.capture_stdout("run", "sol@medium", str(self.brief),
                                           "--bg")
        self.assertEqual(code, cli.EXIT_OK)
        rec = records.load_record(output.splitlines()[0])
        self.assertIn(rec["worker_id"], self.substrate().worker_ids())
        self.assertEqual(self.run_cli("kill", rec["id"]), cli.EXIT_OK)
        self.assertNotIn(rec["worker_id"], self.substrate().worker_ids())

    def test_a_background_run_outlives_its_reservation(self):
        """Worker, record, and cap slot are all still there after a sweep runs
        against a background run whose reservation has expired. An expired
        reservation is not evidence the run is gone."""
        os.environ["FAKE_CLI_SECONDS"] = "10"
        code, output = self.capture_stdout("run", "sol@medium", str(self.brief),
                                           "--bg")
        self.assertEqual(code, cli.EXIT_OK)
        rec = records.load_record(output.splitlines()[0])
        # Without the watcher, only the substrate can say this run is alive.
        self.stop_watcher(rec.get("watcher_pid"))
        rec["reserved_at"] = time.time() - caps.RESERVATION_GRACE_SECONDS - 1
        records.save_record(rec)
        worker_pid = self.substrate().read_state(self.worker_of(rec))["pid"]

        live = caps.live_records(runner.SubstrateSweep(self.substrate()))

        self.assertIn(rec["id"], [found["id"] for found in live])
        self.assertEqual(records.load_record(rec["id"])["state"], "running")
        self.assertTrue(processes.pid_alive(worker_pid), "the CLI was killed")

    def test_a_run_that_finished_after_its_watcher_died_is_collected(self):
        """The worker wrote its answer and exited 0 with nobody watching. The
        sweep has to read that ending, not call the run orphaned."""
        os.environ["FAKE_CLI_SECONDS"] = "2"
        code, output = self.capture_stdout("run", "sol@medium", str(self.brief),
                                           "--bg")
        self.assertEqual(code, cli.EXIT_OK)
        rec = records.load_record(output.splitlines()[0])
        self.stop_watcher(rec.get("watcher_pid"))
        rec["reserved_at"] = time.time() - caps.RESERVATION_GRACE_SECONDS - 1
        records.save_record(rec)
        worker = self.worker_of(rec)
        deadline = time.time() + 30
        while time.time() < deadline and self.substrate().read_exit_code(worker) is None:
            time.sleep(0.1)
        self.assertEqual(self.substrate().read_exit_code(worker), 0)

        caps.live_records(runner.SubstrateSweep(self.substrate()))

        settled = records.load_record(rec["id"])
        self.assertEqual(settled["state"], "done", settled.get("error"))
        self.assertEqual(settled["rc"], 0)

    def test_a_respawn_takes_no_environment_the_worker_wrote_into_its_state(self):
        """worker.json sits in the run directory. A PYTHONPATH added there would
        have the relay, which runs as the operator, import the worker's code."""
        from dispatch.substrates import headless
        kept = headless.launch_environment({
            "AGENT_DEPTH": "1", "DISPATCH_RUN": "r", "OPENAI_API_KEY": "",
            "PYTHONPATH": "/tmp/planted", "PATH": "", "HOME": "", "LD_PRELOAD": "x",
            "DISPATCH_SESSION": 7}, blanked=("OPENAI_API_KEY",))
        self.assertEqual(kept, {"AGENT_DEPTH": "1", "DISPATCH_RUN": "r",
                                "OPENAI_API_KEY": ""})

    def test_a_headless_worker_receives_everything_run_env_sets(self):
        """The filter names what it lets through, so a variable added to the
        worker environment and not to that list would reach every worker but a
        headless one."""
        from dispatch.substrates import headless
        for name in ("codex", "claude", "grok", "pi"):
            driver = drivers.get_driver(name)
            env = runner.run_env("r", driver, "/runs/r/out.md")
            self.assertIn("CLAUDE_CODE_PROMPT_CACHE_TTL", env)
            self.assertIn("DISPATCH_ANSWER_FILE", env)
            self.assertEqual(
                headless.launch_environment(env, driver.metered_key_vars), env, name)
        # At the configured value only: the state file is the worker's to rewrite.
        env["CLAUDE_CODE_PROMPT_CACHE_TTL"] = "planted"
        self.assertNotIn("CLAUDE_CODE_PROMPT_CACHE_TTL",
                         headless.launch_environment(env))

    def test_a_state_file_that_is_not_dispatchs_does_not_break_the_sweep(self):
        """Every home is read on every sweep, under the runs lock. A list where
        the state belongs crashed it for every run, and a FIFO blocked it."""
        from dispatch.substrates import headless
        substrate = headless.HeadlessSubstrate()
        worker = substrate.open("sol@medium-000000-state")
        state = substrate.home(worker) / headless.STATE_FILE
        state.write_text("[]", encoding="utf-8")
        self.assertEqual(substrate.read_state(worker), {})
        if hasattr(os, "mkfifo"):
            state.unlink()
            os.mkfifo(state)
            self.assertEqual(substrate.read_state(worker), {})
        self.assertNotIn(worker.id, substrate.worker_ids())

    def test_a_status_file_written_while_the_relay_runs_ends_nothing(self):
        """The relay writes worker.rc as its last act. One that shows up while
        the relay is still running came from the worker, and believing it ended
        the run and skipped the kill with the CLI still going."""
        from dispatch.substrates import headless
        os.environ["FAKE_CLI_SECONDS"] = "20"
        code, output = self.capture_stdout("run", "sol@medium", str(self.brief),
                                           "--bg")
        self.assertEqual(code, cli.EXIT_OK)
        rec = records.load_record(output.splitlines()[0])
        substrate, worker = self.substrate(), self.worker_of(rec)
        pid = substrate.read_state(worker)["pid"]
        (substrate.home(worker) / headless.RC_FILE).write_text("0", encoding="utf-8")

        self.assertFalse(substrate.process_info(worker).at_prompt)
        self.assertEqual(self.run_cli("kill", rec["id"]), cli.EXIT_OK)
        deadline = time.time() + 15
        while time.time() < deadline and processes.pid_alive(pid) \
                and not processes.pid_is_zombie(pid):
            time.sleep(0.1)
        self.assertTrue(not processes.pid_alive(pid) or processes.pid_is_zombie(pid),
                        "the kill was skipped")

    def test_a_run_a_watcher_is_driving_is_never_swept_away(self):
        """A held watcher lock is liveness in its own right: it is held for
        exactly as long as somebody is driving that worker."""
        rec = self.live_headless_record(worker_id="never-listed")
        handle = records.hold_run_lock(rec, "watcher.lock")
        self.addCleanup(records.release_run_lock, handle)

        live = caps.live_records(runner.SubstrateSweep(self.substrate()))

        self.assertIn(rec["id"], [found["id"] for found in live])
        self.assertEqual(records.load_record(rec["id"])["state"], "running")

    def test_a_run_with_neither_worker_nor_watcher_is_still_abandoned(self):
        rec = self.live_headless_record(worker_id="never-listed")

        caps.live_records(runner.SubstrateSweep(self.substrate()))

        self.assertEqual(records.load_record(rec["id"])["state"], "orphaned")


class TestHeadlessRefusals(HeadlessTestCase):
    def test_steer_refuses_and_names_the_substrate(self):
        rec, _, _ = self.headless_run()
        code, err = self.capture_stderr("steer", rec["id"], "try it the other way")
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("headless", err)
        self.assertIn("continue", err)

    def test_inspect_refuses_and_names_the_substrate(self):
        rec, _, _ = self.headless_run()
        code, err = self.capture_stderr("inspect", rec["id"])
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("headless", err)

    def test_the_capabilities_are_all_false(self):
        found = get_substrate("headless").capabilities
        self.assertEqual(
            (found.can_steer, found.can_inspect, found.can_read_screen,
             found.can_answer_dialogs), (False, False, False, False))

    def test_nothing_can_be_typed_at_a_headless_worker(self):
        rec, _, _ = self.headless_run()
        substrate = self.substrate()
        worker = self.worker_of(rec)
        for call in (lambda: substrate.send_line(worker, "ls"),
                     lambda: substrate.send_keys(worker, ["enter"]),
                     lambda: substrate.send_tui_line(worker, "hello"),
                     lambda: substrate.deliver_prompt(worker, "hello")):
            with self.assertRaises(errors.DispatchError):
                call()


class TestHeadlessPi(HeadlessTestCase):
    """A pi lane end to end, and the variable its answer tool reads."""

    def setUp(self):
        super().setUp()
        previous = lanes.set_lane_table(
            {**lanes.DEFAULT_LANE_TABLE,
             "pi": lanes.LaneSpec("pi", "vendor/some-id", ("low",))})
        self.addCleanup(lanes.set_lane_table, previous)

    def test_a_pi_run_completes_through_its_one_shot_form(self):
        rec, code, _ = self.headless_run("pi@low")
        self.assertEqual(rec["argv"][:4], ["pi", "-p", "--mode", "text"])
        self.assertEqual(rec["argv"][-1], rec["prompt"])
        self.assertEqual(rec["state"], "done", rec.get("error"))
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn(MESSAGE, records.read_output(rec))

    def test_the_worker_is_told_where_its_answer_file_is(self):
        """A pi lane without `--write` can write one file and reach it only
        through that variable, so a run that did not set it has no answer."""
        rec, _, _ = self.headless_run("pi@low")
        state = json.loads(
            (Path(rec["dir"]) / headless.STATE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(state["env"]["DISPATCH_ANSWER_FILE"],
                         str(Path(rec["dir"]) / "out.md"))


class TestHeadlessCloud(HeadlessTestCase):
    """A Codex Cloud lane: the task runs remotely, launched by `codex exec --cloud`."""

    ENV = "test-environment"

    def setUp(self):
        super().setUp()
        # No pinned substrate: herdr is reachable, and the lane must still pick headless.
        del os.environ["DISPATCH_SUBSTRATE"]
        previous = lanes.set_lane_table(
            {**lanes.DEFAULT_LANE_TABLE,
             "cloud": lanes.LaneSpec("codex", "some-model", ("default", "high"),
                                     cloud_env=self.ENV)})
        self.addCleanup(lanes.set_lane_table, previous)

    def test_cloud_view_follows_output_and_a_later_pr_without_typing_the_brief(self):
        rec, code, _ = self.headless_run("cloud@default", "--write", "--expect-pr")
        self.assertEqual(code, cli.EXIT_OK)
        code, status = self.capture_stdout("status")
        self.assertIn("herdr " + rec["cloud_pane"], status)
        self.assertFalse(self.stub.params_for("workspace.create")[0]["focus"])
        self.assertIn("dispatch.cloud_pane", str(self.stub.typed()))
        self.assertNotIn(rec["prompt"], str(self.stub.typed()))
        url = "https://github.com/example/project/pull/42"
        code, _ = self.capture_stderr("link-pr", rec["id"], url + "?token=private")
        self.assertNotEqual(code, cli.EXIT_OK)
        with records.open_append(Path(rec["dir"]) / "pane.log") as log:
            log.write(b'{"type":"item.completed","item":{"type":"command_execution",'
                      b'"aggregated_output":"private","exit_code":0}}\n'
                      b'{"type":"item.completed","item":{"type":"agent_message",'
                      b'"text":"progress\\u001b\\nAPI_KEY=private"}}\n')

        def publish(seconds):
            if seconds == cloud_pane.CLOSE_SECONDS:
                return
            self.assertFalse((Path(rec["dir"]) / "pr.url").exists())
            code, _ = self.capture_stdout("link-pr", rec["id"], url)
            self.assertEqual(code, cli.EXIT_OK)

        with patch.object(cloud_pane.time, "sleep", side_effect=publish) as sleep, \
                patch("builtins.print") as output:
            cloud_pane.follow(rec["id"])
        lines = [call.args[0] for call in output.call_args_list if call.args]
        self.assertIn("progress", lines)
        self.assertIn("command_execution completed (exit 0)", lines)
        self.assertIn(MESSAGE, lines)
        self.assertNotIn("private", str(lines))
        self.assertNotIn(rec["prompt"], str(lines))
        self.assertEqual(lines[-2], url)
        self.assertEqual(sleep.call_count, 2)
        sleep.assert_called_with(cloud_pane.CLOSE_SECONDS)
        code, _ = self.capture_stderr("link-pr", rec["id"], url + "1")
        self.assertNotEqual(code, cli.EXIT_OK)
        code, status = self.capture_stdout("status")
        self.assertEqual(code, cli.EXIT_OK)
        self.assertNotIn("herdr " + rec["cloud_pane"], status)
        self.assertIn(url, status)

    def test_a_finished_view_closes_without_waiting_for_a_pr(self):
        rec, code, _ = self.headless_run("cloud@default", "--write")
        self.assertEqual(code, cli.EXIT_OK)
        with patch.object(cloud_pane.time, "sleep") as sleep, \
                patch("builtins.print") as output:
            cloud_pane.follow(rec["id"])
        sleep.assert_called_once_with(cloud_pane.CLOSE_SECONDS)
        lines = [call.args[0] for call in output.call_args_list if call.args]
        self.assertIn(MESSAGE, lines)
        self.assertNotIn("Waiting", str(lines))
        code, status = self.capture_stdout("status")
        self.assertNotIn("herdr " + rec["cloud_pane"], status)

    def test_expecting_a_pr_needs_a_cloud_lane(self):
        code, err = self.capture_stderr("run", "sol@medium", str(self.brief), "--expect-pr")
        self.assertNotEqual(code, cli.EXIT_OK)
        self.assertIn("--expect-pr requires a Codex Cloud lane", err)

    def test_no_daemon_does_not_start_one_for_a_cloud_view(self):
        with patch.dict(os.environ, {"HERDR_SOCKET_PATH": str(self.root / "missing")}), \
                patch.object(herdr, "spawn_daemon") as spawn:
            rec, code, _ = self.headless_run("cloud@default", "--write")
        self.assertEqual(code, cli.EXIT_OK)
        self.assertNotIn("cloud_pane", rec)
        spawn.assert_not_called()

    def test_pinned_headless_skips_even_a_running_herdr(self):
        with patch.dict(os.environ, {"DISPATCH_SUBSTRATE": "headless"}):
            rec, code, _ = self.headless_run("cloud@default", "--write")
        self.assertEqual(code, cli.EXIT_OK)
        self.assertNotIn("cloud_pane", rec)
        self.assertFalse(self.stub.params_for("workspace.create"))

    def test_a_pr_can_land_after_the_local_client_stops(self):
        rec = runner.prepare_run(lanes.resolve_lane("cloud@default"), "work",
                                 records.RunOptions(dir=str(self.work), write=True),
                                 self.substrate())
        rec["state"] = "aborted"
        records.save_record(rec)
        url = "https://github.com/example/project/pull/42"
        code, _ = self.capture_stdout("link-pr", rec["id"], url)
        self.assertEqual(code, cli.EXIT_OK)
        with patch.object(cloud_pane.time, "sleep"), patch("builtins.print") as output:
            cloud_pane.follow(rec["id"])
        output.assert_any_call(url)

    def test_a_cloud_run_carries_the_brief_itself_and_continue_resumes_its_thread(self):
        self.brief.write_text("x" * 140000, encoding="utf-8")
        os.environ["FAKE_CLI_MESSAGE"] = "codex resume 11111111-2222-3333-4444-555555555555"
        rec, code, _ = self.headless_run("cloud@default", "--write")
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(rec["substrate"], "headless")
        self.assertEqual(rec["state"], "done", rec.get("error"))
        argv = rec["argv"]
        self.assertEqual(argv[:4], ["codex", "exec", "--env", self.ENV])
        self.assertIn("--cloud", argv)
        self.assertNotIn("-s", argv)
        self.assertNotIn("-c", argv)
        self.assertNotIn("--effort", argv)
        self.assertIn("--skip-git-repo-check", argv)
        self.assertEqual(argv[-1], "-")
        self.assertNotIn(rec["prompt"], argv)
        self.assertIn(self.brief.read_text(encoding="utf-8"), self.pane_log(rec))
        self.assertEqual(rec["session_id"], "00000000-1111-2222-3333-444444444444")

        lanes.set_lane_table({"cloud": lanes.LaneSpec("codex", "some-model", ("default",))})
        code, _ = self.capture_stdout("continue", rec["id"], "now do the rest")
        self.assertEqual(code, cli.EXIT_OK)
        child = self.records_of_kind("continue")[0]
        self.assertEqual(child["cloud_env"], self.ENV)
        self.assertIn("--cloud", child["argv"])
        self.assertEqual(child["argv"][:3], ["codex", "exec", "resume"])
        self.assertNotIn("--env", child["argv"])
        self.assertIn("--skip-git-repo-check", child["argv"])
        self.assertEqual(child["argv"][-1], "-")
        self.assertIn("now do the rest", self.pane_log(child))
        self.assertEqual(child["argv"][-2], rec["session_id"])
        self.assertEqual(child["state"], "done", child.get("error"))

    def test_a_cloud_lane_sends_its_effort_on_every_turn(self):
        rec, code, _ = self.headless_run("cloud@high", "--write")
        self.assertEqual(code, cli.EXIT_OK)
        self.capture_stdout("continue", rec["id"], "now do the rest")
        for argv in (rec["argv"], self.records_of_kind("continue")[0]["argv"]):
            self.assertEqual(argv[argv.index("--effort") + 1], "high")
            self.assertLess(argv.index("--effort"), argv.index("--"))

    def test_kill_cannot_confirm_cloud_cancellation(self):
        rec = runner.prepare_run(lanes.resolve_lane("cloud@default"), "work",
                                 records.RunOptions(dir=str(self.work), write=True),
                                 self.substrate())
        with patch.object(cli, "run_is_live", return_value=True):
            code, output = self.capture_stdout("kill", rec["id"])
        self.assertEqual(code, cli.EXIT_FAILED)
        self.assertIn("may still be running", output)
        self.assertEqual(records.load_record(rec["id"])["state"], "aborted")

    def test_kill_reports_a_refusal_that_landed_first(self):
        rec = runner.prepare_run(lanes.resolve_lane("cloud@default"), "work",
                                 records.RunOptions(dir=str(self.work), write=True),
                                 self.substrate())

        def refuse(stale):
            records.save_record({**stale, "state": "aborted", "closed_by": "runner"})

        with patch.object(cli, "run_is_live", return_value=True), \
                patch.object(cli, "note_deliverable", side_effect=refuse):
            code, output = self.capture_stdout("kill", rec["id"])
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("already ended (aborted)", output)

    def test_a_silent_cloud_task_outlives_its_check_ins(self):
        os.environ["FAKE_CLI_SECONDS"] = "5"
        with patch.object(runner, "OUTPUT_IDLE_SECONDS", 0):
            rec, code, _ = self.headless_run("cloud@default", "--write", "--deadline", "1s")
        self.assertGreaterEqual(rec["checkins"], 3)
        self.assertEqual(rec["state"], "done", rec.get("error"))
        self.assertEqual(code, cli.EXIT_OK)

    def test_a_cloud_run_without_write_is_refused(self):
        code, err = self.capture_stderr("run", "cloud@default", str(self.brief))
        self.assertNotEqual(code, cli.EXIT_OK)
        self.assertIn("--write", err)
        self.assertEqual(records.all_records(), [])


class TestHeadlessContinue(HeadlessTestCase):
    def test_continue_resumes_in_the_headless_form(self):
        """There is no session to reopen, so `continue` is the one-shot form
        again with the CLI's resume flag and the new message."""
        parent, _, _ = self.headless_run("opus@high")
        session = parent["session_id"]
        self.assertTrue(session, "claude runs are handed a session id at launch")
        code, _ = self.capture_stdout("continue", parent["id"], "now do the rest")
        self.assertEqual(code, cli.EXIT_OK)
        child = self.records_of_kind("continue")[0]
        self.assertEqual(child["parent"], parent["id"])
        argv = child["argv"]
        self.assertEqual(argv[:2], ["claude", "-p"])
        self.assertEqual(argv[argv.index("--resume") + 1], session)
        self.assertNotIn("--session-id", argv)
        self.assertEqual(child["state"], "done", child.get("error"))
        self.assertIn("now do the rest",
                      (Path(child["dir"]) / "brief.md").read_text(encoding="utf-8"))


class TestHeadlessDetection(HerdrStubTestCase):
    """Detection, which needs no vendor CLI and so runs everywhere."""

    def test_headless_is_last_in_the_order(self):
        self.assertEqual(DETECT_ORDER[-1], "headless")

    def test_a_reachable_herdr_still_wins(self):
        self.assertEqual(detect_substrate().name, "herdr")

    def test_detection_falls_through_when_nothing_else_is_there(self):
        """No herdr listening and no tmux to find, so the substrate that needs
        neither daemon nor terminal is the one that answers."""
        os.environ[herdr.SOCKET_ENV] = str(self.root / "nothing-listens-here.sock")
        empty = self.root / "empty-path"
        empty.mkdir(exist_ok=True)
        os.environ["PATH"] = str(empty)
        self.assertEqual(detect_substrate().name, "headless")

    def test_a_pinned_headless_substrate_needs_no_daemon(self):
        os.environ[herdr.SOCKET_ENV] = str(self.root / "nothing-listens-here.sock")
        self.assertTrue(get_substrate("headless").available())

    def test_the_headless_argv_is_what_a_headless_run_records(self):
        """prepare_run asks the substrate which command line it can start, so a
        headless run never carries the interactive one."""
        substrate = get_substrate("headless")
        opts = records.RunOptions(dir=str(self.work))
        for lane_name in ("sol@medium", "opus@high", "grok@high"):
            with self.subTest(lane=lane_name):
                lane = lanes.resolve_lane(lane_name)
                rec = runner.prepare_run(lane, "brief text", opts, substrate)
                self.assertIn(rec["prompt"], rec["argv"])
                self.assertIn(rec["argv"][:2],
                              (["codex", "exec"], ["claude", "-p"],
                               ["grok", "--output-format"]))

    def test_the_codex_resume_form_moves_the_sandbox_to_a_config_override(self):
        """`codex exec resume` takes neither -s nor -C, so a resume that passed
        them would be refused by the binary rather than ignored."""
        lane = lanes.resolve_lane("sol@medium")
        argv = drivers.get_driver("codex").headless_argv(
            lane, records.RunOptions(dir="/w"), "carry on", "/o.md",
            resume_session="00000000-1111-2222-3333-444444444444")
        self.assertEqual(argv[:3], ["codex", "exec", "resume"])
        self.assertNotIn("-s", argv)
        self.assertNotIn("-C", argv)
        self.assertIn("-c", argv)
        self.assertIn("sandbox_mode=read-only", argv)
        self.assertEqual(argv[-2:],
                         ["00000000-1111-2222-3333-444444444444", "carry on"])


if __name__ == "__main__":
    unittest.main()
