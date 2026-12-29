"""Crew.run: the starter command's final Record becomes the live entry; a failed start is lost.
Crew.attach shows each live entry but a hidden one, whose view column says so.
"""

import contextlib
import io
import os
import uuid
from dataclasses import replace
from pathlib import Path
from unittest import mock

from ensemble.manager.engine.crew import (
    BROKER_START,
    GRACE,
    HEADER,
    RECOVERY_MARGIN,
    SEND_WAIT,
    START_MARGIN,
    TIMEOUT,
    Crew,
    _run_start,
    hand_off,
    recovery_age,
)
from ensemble.manager.engine.roster import LOCK_TIMEOUT
from ensemble.manager.engine.types import RosterError, Spec, State
from ensemble.utils import EVENTS_ENV, Record, save_reply
from tests.manager.case import status
from tests.manager.roster_case import RosterCase, mark, new_events
from tests.manager.starters import answered, finished
from tests.utils.jsonl import read_jsonl
from tests.utils.process_fixtures import DEVNULL, PIPE, CompletedProcess, TimeoutExpired

ARGV = ("fake-ctl", "start", "x")


class EventReading(RosterCase):
    def test_malformed_complete_line_fails_without_consuming_the_following_event(self):
        path = Path(new_events(self.roster))
        for invalid in ("", "diagnostic", "12:00 worker done", "not an event\r"):
            with self.subTest(invalid=invalid):
                path.write_text(f"12:00:00 worker done\n{invalid}\n12:00:01 worker blocked\n")
                with self.assertRaisesRegex(RosterError, f"{path}: invalid event at line 2"):
                    Crew(self.roster).next_event(after=1, gen=0)
                self.assertEqual(
                    self.roster.backlog(),
                    (0, 0, ["12:00:00 worker done", invalid, "12:00:01 worker blocked"]),
                )

    def test_malformed_line_at_eof_fails_instead_of_waiting_for_another_event(self):
        Path(new_events(self.roster)).write_text("diagnostic\n")
        with (
            mock.patch("time.sleep", side_effect=TimeoutError("polled past malformed line")),
            self.assertRaisesRegex(RosterError, "invalid event at line 1"),
        ):
            Crew(self.roster).next_event(after=0, gen=0)

    def test_partial_tail_is_not_consumed_and_completion_is_returned(self):
        path = Path(new_events(self.roster))
        path.write_text("12:00:00 worker do")

        def complete(_delay):
            self.assertEqual(self.roster.backlog(), (0, 0, []))
            with path.open("a") as stream:
                stream.write("ne\n")

        with mock.patch("time.sleep", side_effect=complete) as waiting:
            self.assertEqual(
                Crew(self.roster).next_event(after=0, gen=0), (1, "12:00:00 worker done")
            )
        waiting.assert_called_once_with(0.5)
        self.assertEqual(self.roster.backlog()[0], 0)


class Run(RosterCase):
    def start(self, run, name="x"):
        stderr = io.StringIO()
        with (
            mock.patch("subprocess.Popen", side_effect=answered(run)) as called,
            contextlib.redirect_stderr(stderr),
        ):
            try:
                return Crew(self.roster).run(Spec(name, ARGV)), called, stderr.getvalue()
            except RuntimeError as error:
                return error, called, stderr.getvalue()

    def test_the_final_record_on_stdout_becomes_the_live_entry(self):
        def run(_argv, **options):
            self.assertEqual(options["timeout"], BROKER_START + START_MARGIN)
            record = replace(self.record, sid=options["env"]["ENSEMBLE_SID"])
            os.write(options["stdout"].fileno(), f"progress\n{record.to_line()}\n".encode())
            return mock.Mock(returncode=0, stderr="warning\n")

        record, called, stderr = self.start(run)
        entry = self.roster.entries()["x"]
        self.assertEqual((entry.state, entry.record), (State.LIVE, record))
        self.assertEqual(record, replace(self.record, sid=entry.sid))
        self.assertEqual(called.call_args.args, (ARGV,))
        env = called.call_args.kwargs["env"]
        self.assertEqual(env["ENSEMBLE_EVENTS"], self.roster.events)
        self.assertEqual(env["ENSEMBLE_SID"], entry.sid)
        self.assertIs(called.call_args.kwargs["stdin"], DEVNULL)
        self.assertEqual(stderr, "warning\n")

    def test_a_failed_start_raises_and_marks_the_entry_lost(self):
        for name, effect, message in (
            ("stderr", mock.Mock(returncode=2, stderr=" boom \n"), "boom"),
            ("exit", mock.Mock(returncode=2, stderr=""), "exit 2"),
            ("missing", FileNotFoundError(2, "No such file"), "[Errno 2] No such file"),
            ("timeout", TimeoutExpired(ARGV, 30), "no response within 1920 seconds"),
        ):
            with self.subTest(name=name):
                error, _, _ = self.start(mock.Mock(side_effect=[effect]), name)
                self.assertEqual(str(error), f"fake-ctl start x: {message}")
                self.assertIs(self.roster.entries()[name].state, State.LOST)


class NetworkWaits(RosterCase):
    def test_a_session_command_waits_by_the_network_slow_factor(self):
        self.network_slow_factor(3)
        with (
            mock.patch("subprocess.run", side_effect=TimeoutExpired(ARGV, 3 * TIMEOUT)) as run,
            self.assertRaisesRegex(RuntimeError, f"no response within {3 * TIMEOUT} seconds"),
        ):
            Crew(self.roster)._call(ARGV, "")
        self.assertEqual(run.call_args.kwargs["timeout"], 3 * TIMEOUT)

    def test_a_start_outwaits_the_session_start_waits_by_the_network_slow_factor(self):
        self.network_slow_factor(3)

        def run(_argv, **options):
            self.assertEqual(options["timeout"], BROKER_START + 3 * START_MARGIN)
            raise TimeoutExpired(ARGV, options["timeout"])

        with (
            mock.patch("subprocess.Popen", side_effect=answered(run)),
            self.assertRaisesRegex(RuntimeError, f"within {BROKER_START + 3 * START_MARGIN} sec"),
        ):
            Crew(self.roster).run(Spec("w1", ARGV))

    def test_the_recovery_age_outlasts_scaled_start_and_grace(self):
        fixed = 4 * LOCK_TIMEOUT + RECOVERY_MARGIN + BROKER_START
        self.assertEqual(recovery_age(), fixed + START_MARGIN + GRACE)
        self.network_slow_factor(3)
        self.assertEqual(recovery_age(), fixed + 3 * (START_MARGIN + GRACE))


class RunStart(RosterCase):
    """_run_start: subprocess.run whose deadline sends SIGTERM, then SIGKILL GRACE s later."""

    def run_start(self, *answers):
        proc = finished(3)
        proc.communicate.side_effect = answers
        with mock.patch("subprocess.Popen", return_value=proc) as popen:
            try:
                return _run_start(ARGV, timeout=7, stderr=-1), proc, popen
            except TimeoutExpired as error:
                return error, proc, popen

    def test_its_result_is_the_exit_code_and_stderr(self):
        result, proc, popen = self.run_start((None, "warn\n"))
        self.assertEqual((result.returncode, result.stderr), (3, "warn\n"))
        self.assertEqual(popen.call_args, mock.call(ARGV, stderr=-1))
        proc.communicate.assert_called_once_with(timeout=7)
        proc.terminate.assert_not_called()

    def test_the_grace_takes_the_network_slow_factor(self):
        self.network_slow_factor(3)
        _, proc, _ = self.run_start(TimeoutExpired(ARGV, 7), (None, ""))
        self.assertEqual(
            proc.communicate.call_args_list, [mock.call(timeout=7), mock.call(timeout=3 * GRACE)]
        )

    def test_past_the_deadline_it_terminates_and_kills_only_after_the_grace(self):
        for answers, killed in (
            ((TimeoutExpired(ARGV, 7), (None, "")), False),
            ((TimeoutExpired(ARGV, 7), TimeoutExpired(ARGV, GRACE)), True),
        ):
            with self.subTest(killed=killed):
                error, proc, _ = self.run_start(*answers)
                self.assertIsInstance(error, TimeoutExpired)
                proc.terminate.assert_called_once_with()
                self.assertEqual(
                    proc.communicate.call_args_list,
                    [mock.call(timeout=7), mock.call(timeout=GRACE)],
                )
                self.assertEqual(proc.kill.called, killed)


class ResumeInput(RosterCase):
    def setUp(self):
        super().setUp()
        self.live()
        mark(self.roster, "x", State.WAITING)

    def resume(self, *, code=0, output=None, input="answer", during=None):
        def run(argv, **options):
            self.assertEqual(argv, (*self.record.resume, "--input", input))
            self.assertEqual(options["env"]["ENSEMBLE_SID"], self.record.sid)
            self.assertEqual(options["env"]["ENSEMBLE_EVENTS"], self.roster.events)
            self.assertIs(self.roster.entries()["x"].state, State.RESUMING)
            if during is not None:
                during()
            text = self.record.to_line() + "\n" if output is None else output
            os.write(options["stdout"].fileno(), text.encode())
            return mock.Mock(returncode=code, stderr="refused" if code else "")

        with mock.patch("subprocess.Popen", side_effect=answered(run)):
            return Crew(self.roster).resume("x", input=input)

    def test_input_and_empty_input_resume_the_same_identity(self):
        for text in ("answer", ""):
            with self.subTest(text=text):
                self.assertEqual(self.resume(input=text), self.record)
                self.assertIs(self.roster.entries()["x"].state, State.LIVE)
                mark(self.roster, "x", State.WAITING)

    def test_only_an_empty_exit_two_restores_waiting(self):
        with self.assertRaisesRegex(ValueError, "refused"):
            self.resume(code=2, output="")
        self.assertIs(self.roster.entries()["x"].state, State.WAITING)
        for code, output in ((1, ""), (2, "nonempty"), (0, "not a Record")):
            with self.subTest(code=code, output=output):
                with self.assertRaises((RosterError, RuntimeError)):
                    self.resume(code=code, output=output)
                self.assertIs(self.roster.entries()["x"].state, State.GONE)
                mark(self.roster, "x", State.WAITING)

    def test_cached_adoption_cannot_promote_the_current_input_attempt(self):
        def adopt():
            def query(argv, **options):
                if tuple(argv) == ("ensemble-session", "ls", "--here", "--records"):
                    stdout = self.record.to_line() + "\n"
                else:
                    self.assertEqual(tuple(argv), (*self.record.ctl, "status"))
                    self.assertEqual(options["input"], self.record.to_line() + "\n")
                    gone = status(
                        self.record.name, alive=False, state="gone", outcome="needs_input"
                    )
                    stdout = gone.to_line() + "\n"
                return mock.Mock(returncode=0, stdout=stdout, stderr="")

            with mock.patch("subprocess.run", side_effect=query):
                Crew(self.roster).attach()
            self.assertIs(self.roster.entries()["x"].state, State.RESUMING)

        with self.assertRaises(ValueError):
            self.resume(code=2, output="", during=adopt)
        self.assertIs(self.roster.entries()["x"].state, State.WAITING)

    def test_stale_claims_can_still_be_adopted(self):
        self.roster.claim_resume("x", state=State.WAITING)
        self.roster.adopt(self.record, resuming_before="9999-01-01T00:00:00+00:00")
        self.assertIs(self.roster.entries()["x"].state, State.LIVE)

    def test_waiting_without_input_is_rejected_without_a_controller_call(self):
        with mock.patch("subprocess.run") as run, self.assertRaisesRegex(RuntimeError, "waiting"):
            Crew(self.roster).resume("x")
        run.assert_not_called()

    def test_input_rejects_other_states_without_queries_or_changes(self):
        for state in (State.GONE, State.DONE, State.RESUMING):
            with self.subTest(state=state):
                self.roster.remove("x")
                self.live()
                mark(self.roster, "x", State.GONE if state == State.RESUMING else state)
                if state == State.RESUMING:
                    self.roster.claim_resume("x")
                before = self.roster.entries()
                with mock.patch("subprocess.run") as run, self.assertRaises(ValueError):
                    Crew(self.roster).resume("x", input="answer")
                run.assert_not_called()
                self.assertEqual(self.roster.entries(), before)


class Restart(RosterCase):
    def setUp(self):
        super().setUp()
        self.worker = replace(
            self.record,
            kind="worker",
            name="w1",
            sessions=("w1",),
            resume=("ensemble-session", "resume", "w1"),
        )
        self.restarted = replace(self.worker, display="restarted")
        self.live("w1", record=self.worker)

    def restart(self, *, code=0, output=None):
        started = []

        def run(argv, **options):
            started.append(tuple(argv))
            self.assertEqual(options["env"]["ENSEMBLE_SID"], self.worker.sid)
            self.assertIs(self.roster.entries()["w1"].state, State.RESUMING)
            text = self.restarted.to_line() + "\n" if output is None else output
            os.write(options["stdout"].fileno(), text.encode())
            return mock.Mock(returncode=code, stderr="no session to restart" if code else "")

        with (
            mock.patch("subprocess.Popen", side_effect=answered(run)),
            mock.patch("subprocess.run") as query,
        ):
            try:
                return Crew(self.roster).restart("w1"), started
            finally:
                query.assert_not_called()

    def test_a_live_or_gone_worker_restarts_in_place_and_records_its_new_record(self):
        for state in (State.LIVE, State.GONE):
            with self.subTest(state=state):
                mark(self.roster, "w1", state)
                record, started = self.restart()
                self.assertEqual(record, self.restarted)
                self.assertEqual(started, [("ensemble-session", "restart", "w1")])
                entry = self.roster.entries()["w1"]
                self.assertEqual((entry.state, entry.record), (State.LIVE, self.restarted))
                self.roster.remove("w1")
                self.live("w1", record=self.worker)

    def test_a_failed_restart_leaves_the_entry_gone_with_its_old_record(self):
        for code, output in ((1, ""), (0, "not a Record\n")):
            with self.subTest(code=code, output=output):
                with self.assertRaises((RosterError, RuntimeError)):
                    self.restart(code=code, output=output)
                entry = self.roster.entries()["w1"]
                self.assertEqual((entry.state, entry.record), (State.GONE, self.worker))

    def refused(self, name, error, message):
        before = Path(self.roster.path).read_bytes()
        with (
            mock.patch("subprocess.Popen") as popen,
            mock.patch("subprocess.run") as query,
            self.assertRaisesRegex(error, message),
        ):
            Crew(self.roster).restart(name)
        popen.assert_not_called()
        query.assert_not_called()
        self.assertEqual(Path(self.roster.path).read_bytes(), before)

    def test_other_kinds_are_refused_and_left_unchanged(self):
        role = replace(
            self.record,
            sid=str(uuid.uuid4()),
            kind="role",
            name="planner",
            sessions=("planner",),
            ctl=("ensemble-delegate",),
            resume=("ensemble-delegate", "resume", "/work"),
        )
        self.live("planner", record=role)
        self.refused(
            "planner",
            ValueError,
            r"^planner: restart restarts session workers only \(kind role, ctl ensemble-delegate\)$",
        )
        issue = replace(
            self.worker,
            sid=str(uuid.uuid4()),
            name="TASK-1",
            ctl=("ensemble-orchestrator",),
            resume=("ensemble-orchestrator", "resume", "TASK-1"),
        )
        self.live("TASK-1", record=issue)
        self.refused(
            "TASK-1",
            ValueError,
            r"^TASK-1: restart restarts session workers only \(kind worker, ctl ensemble-orchestrator\)$",
        )
        self.roster.begin(Spec("pending", ("start",), None), sid=str(uuid.uuid4()))
        self.refused("pending", RuntimeError, "^pending: starting: no Record$")
        self.refused("nobody", ValueError, "^nobody: not in roster$")

    def test_a_worker_record_without_one_session_and_sid_is_refused(self):
        for name, record in (
            ("two", replace(self.worker, sid=str(uuid.uuid4()), name="two", sessions=("a", "b"))),
            ("nosid", replace(self.worker, name="nosid", sessions=("nosid",), sid=None)),
        ):
            with self.subTest(name=name):
                entries = {
                    **self.roster.entries(),
                    name: replace(self.roster.entries()["w1"], record=record),
                }
                with (
                    mock.patch.object(self.roster, "entries", return_value=entries),
                    self.assertRaisesRegex(ValueError, f"^{name}: no "),
                ):
                    Crew(self.roster).restart(name)
        self.assertIs(self.roster.entries()["w1"].state, State.LIVE)

    def test_other_states_are_refused_and_left_unchanged(self):
        for state in (State.WAITING, State.DONE, State.RESUMING):
            with self.subTest(state=state):
                self.roster.remove("w1")
                self.live("w1", record=self.worker)
                mark(self.roster, "w1", State.GONE if state == State.RESUMING else state)
                if state == State.RESUMING:
                    self.roster.claim_resume("w1")
                self.refused("w1", RosterError, f"^w1: cannot restart {state}$")

    def test_a_non_holder_changes_nothing(self):
        with self.roster.hold("another manager"):
            self.refused("w1", RosterError, "")


class ResumeLive(RosterCase):
    """A live entry no attach has reconciled since its attempt ended: resume reads its Status
    first (alive=false, outcome needs_input while its harness and tui live).
    """

    def setUp(self):
        super().setUp()
        self.live()

    def resume(self, *, alive: bool, outcome: str | None, input: str | None = "answer"):
        started = []

        def query(argv, **_options):
            self.assertEqual(tuple(argv), (*self.record.ctl, "status"))
            answer = status(
                self.record.name, alive=alive, state="working" if alive else "done", outcome=outcome
            )
            return mock.Mock(returncode=0, stdout=answer.to_line() + "\n", stderr="")

        def run(argv, **options):
            started.append(tuple(argv))
            os.write(options["stdout"].fileno(), (self.record.to_line() + "\n").encode())
            return mock.Mock(returncode=0, stderr="")

        with (
            mock.patch("subprocess.run", side_effect=query),
            mock.patch("subprocess.Popen", side_effect=answered(run)),
        ):
            return Crew(self.roster).resume("x", input=input), started

    def test_input_answers_a_live_entry_whose_attempt_ended_needs_input(self):
        record, started = self.resume(alive=False, outcome="needs_input")
        self.assertEqual(record, self.record)
        self.assertEqual(started, [(*self.record.resume, "--input", "answer")])
        self.assertIs(self.roster.entries()["x"].state, State.LIVE)

    def test_input_still_refuses_a_live_entry_mid_attempt(self):
        before = self.roster.entries()
        with self.assertRaisesRegex(ValueError, r"--input requires waiting \(state live\)"):
            self.resume(alive=True, outcome=None)
        self.assertEqual(self.roster.entries(), before)

    def test_without_input_a_live_entry_whose_attempt_ended_needs_input_is_waiting(self):
        with self.assertRaisesRegex(RuntimeError, "waiting: give --input to answer"):
            self.resume(alive=False, outcome="needs_input", input=None)
        self.assertIs(self.roster.entries()["x"].state, State.WAITING)


class ReplyContent(RosterCase):
    ID = "0123456789abcdef0123456789abcdef"

    def content(self, event):
        with (
            mock.patch("subprocess.run", side_effect=AssertionError("no ctl call")),
            mock.patch("subprocess.Popen", side_effect=AssertionError("no ctl call")),
        ):
            return Crew(self.roster).event_content(event)

    def test_reply_content_is_stored_answer_even_after_done(self):
        self.live()
        save_reply(self.roster.events_path, self.ID, "the answer\nin full")
        self.assertEqual(self.content(f"10:00:00 s1 reply {self.ID}"), "the answer\nin full\n")

    def test_reply_content_unavailable_missing_and_bad_id(self):
        self.live()
        self.assertEqual(
            self.content(f"10:00:00 s1 reply {self.ID}"),
            f"content unavailable: reply {self.ID}: missing\n",
        )
        for bad in ("x", self.ID + "/../x", "../" + self.ID, self.ID.upper()):
            with self.subTest(bad=bad):
                self.assertEqual(
                    self.content(f"10:00:00 s1 reply {bad}"),
                    f"content unavailable: reply {bad}: bad id\n",
                )
        self.assertEqual(self.content("10:00:00 s1 reply"), "content unavailable: reply : bad id\n")
        self.assertFalse(os.path.lexists(self.roster.events_path + ".replies"))

    def test_other_words_keep_ctl_content(self):
        self.live()
        with mock.patch(
            "subprocess.run", return_value=mock.Mock(returncode=0, stdout="screen", stderr="")
        ) as called:
            self.assertEqual(Crew(self.roster).event_content("10:00:00 s1 done"), "screen\n")
        self.assertEqual(called.call_args.args[0], ("ensemble-session", "content"))


class RecordlessStatus(RosterCase):
    def test_a_launch_without_a_record_is_starting_then_gone_once_lost(self):
        starting = self.roster.begin(Spec("s", ARGV), sid=str(uuid.uuid4()))
        lost = self.roster.begin(Spec("l", ARGV), sid=str(uuid.uuid4()))
        self.assertTrue(self.roster.mark_if("l", lost, State.LOST))
        self.assertIsNone(starting.record)
        self.assertEqual(
            Crew(self.roster).status(),
            [status("l", alive=False, state="gone"), status("s", alive=False, state="starting")],
        )


class Attach(RosterCase):
    def test_a_hidden_live_entry_stays_closed_and_its_view_says_hidden(self):
        shown, hidden = (
            replace(self.record, name=name, sessions=(name,), sid=str(uuid.uuid4()))
            for name in ("v", "h")
        )
        self.live("v", record=shown)
        self.live("h", record=hidden)
        shows = []

        def run(argv, **options):
            records = [Record.parse(line) for line in options["input"].splitlines()]
            if argv[1:] == ("show",):
                shows.append(records)
            statuses = (
                status(record.name, attach=f"attach {record.name}", hidden=record.name == "h")
                for record in records
            )
            stdout = "".join(s.to_line() + "\n" for s in statuses) if argv[1] == "status" else ""
            return mock.Mock(returncode=0, stdout=stdout, stderr="")

        with mock.patch("subprocess.run", side_effect=run):
            table = Crew(self.roster).attach().splitlines()
        self.assertEqual(shows, [[shown]])
        self.assertEqual(table[0], HEADER)
        self.assertIn(f"h\tcustom\t{hidden.sid}\tworking\thidden\t-\t", table[1])
        self.assertIn(f"v\tcustom\t{shown.sid}\tworking\t-\t-\t", table[2])


class Entries(RosterCase):
    """Live entries a, b and c; `answer` stands in for their ctl."""

    def setUp(self):
        super().setUp()
        self.records = {}
        for name in ("a", "b", "c"):
            self.records[name] = replace(
                self.record, name=name, sessions=(name,), sid=str(uuid.uuid4())
            )
            self.live(name, record=self.records[name])
        self.calls = []
        self.alive = {"a": True, "b": True, "c": False}
        self.attach = {"a": "attach a", "b": None, "c": "attach c"}
        self.answers = {}
        self.listed = []

    def answer(self, argv, **options):
        if argv[1] == "ls":
            listed = "".join(record.to_line() + "\n" for record in self.listed)
            return mock.Mock(returncode=0, stdout=listed, stderr="")
        records = [Record.parse(line) for line in options["input"].splitlines()]
        if argv[-1] == "status":
            stdout = "".join(
                status(r.name, alive=self.alive[r.name], attach=self.attach[r.name]).to_line()
                + "\n"
                for r in records
            )
            return mock.Mock(returncode=0, stdout=stdout, stderr="")
        self.calls.append((argv, records))
        return self.answers.get(records[0].name, mock.Mock(returncode=0, stdout="", stderr=""))


class View(Entries):
    def view(self, verb, names=()):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=self.answer),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            failures = Crew(self.roster).view(verb, names)
        return failures, stdout.getvalue(), stderr.getvalue()

    def test_each_named_entry_goes_once_to_its_ctl_in_the_given_order(self):
        failures, _, _ = self.view("hide", ("c", "a", "c"))
        self.assertEqual(failures, {})
        self.assertEqual(
            self.calls,
            [
                (("ensemble-session", "hide"), [self.records["c"]]),
                (("ensemble-session", "hide"), [self.records["a"]]),
            ],
        )

    def test_all_takes_the_alive_showable_entries(self):
        self.view("show")
        self.assertEqual(self.calls, [(("ensemble-session", "show"), [self.records["a"]])])

    def test_the_layers_output_is_relayed(self):
        self.answers["a"] = mock.Mock(returncode=0, stdout="tmux attach -t a\n", stderr="note\n")
        _, stdout, stderr = self.view("show", ("a",))
        self.assertEqual((stdout, stderr), ("tmux attach -t a\n", "note\n"))

    def test_a_failure_leaves_the_rest_and_names_its_reason(self):
        self.answers["a"] = mock.Mock(returncode=1, stdout="", stderr=" boom \n")
        self.answers["b"] = mock.Mock(returncode=1, stdout="", stderr="")
        failures, _, _ = self.view("hide", ("a", "b", "c"))
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(
            failures,
            {"a": "ensemble-session hide: boom", "b": "ensemble-session hide: exit 1"},
        )

    def test_all_reports_an_entry_whose_status_failed(self):
        def run(argv, **options):
            if argv[-1] == "status":
                return mock.Mock(returncode=2, stdout="", stderr="down")
            return self.answer(argv, **options)

        stdout = io.StringIO()
        with mock.patch("subprocess.run", side_effect=run), contextlib.redirect_stdout(stdout):
            failures = Crew(self.roster).view("hide")
        self.assertEqual(failures, dict.fromkeys(("a", "b", "c"), "ensemble-session status: down"))
        self.assertEqual(self.calls, [])

    def test_a_named_entry_without_a_record_fails(self):
        self.roster.begin(Spec("s", ARGV), sid=str(uuid.uuid4()))
        failures, _, _ = self.view("show", ("s",))
        self.assertEqual(failures, {"s": "starting: no Record"})
        self.assertEqual(self.calls, [])

    def test_an_unknown_name_raises_before_any_call(self):
        with self.assertRaisesRegex(ValueError, "not in roster: x, y"):
            self.view("hide", ("a", "y", "x"))
        self.assertEqual(self.calls, [])


class Close(Entries):
    def failures(self) -> list[dict]:
        return read_jsonl(Path(self.directory, "close-failures.jsonl"), missing_ok=True)

    def close(self, name):
        with mock.patch("subprocess.run", side_effect=self.answer):
            Crew(self.roster).close(name)

    def close_all(self, *, dry_run=False):
        with mock.patch("subprocess.run", side_effect=self.answer):
            return Crew(self.roster).close_all(dry_run=dry_run)

    def test_a_confirmed_close_removes_the_entry_and_logs_nothing(self):
        self.close("a")
        self.assertNotIn("a", self.roster.entries())
        self.assertEqual(self.failures(), [])

    def test_a_failed_close_keeps_the_entry_and_logs_one_line(self):
        entry = self.roster.entries()["a"]
        self.answers["a"] = mock.Mock(
            returncode=1, stdout="", stderr="w1: worker exit not confirmed\n"
        )
        with self.assertRaises(RuntimeError) as caught:
            self.close("a")
        path = os.path.join(self.directory, "close-failures.jsonl")
        self.assertEqual(
            str(caught.exception),
            f"ensemble-session close: w1: worker exit not confirmed; logged to {path}",
        )
        self.assertEqual(self.roster.entries()["a"], entry)
        (line,) = self.failures()
        self.assertEqual(
            {k: v for k, v in line.items() if k != "at"},
            {
                "name": "a",
                "sid": entry.sid,
                "ctl": ["ensemble-session"],
                "reason": "ensemble-session close: w1: worker exit not confirmed",
            },
        )

    def test_a_long_ctl_stderr_is_whole_in_the_error_and_cut_in_its_line(self):
        self.answers["a"] = mock.Mock(returncode=1, stdout="", stderr="x" * 600 + "\n")
        with self.assertRaises(RuntimeError) as caught:
            self.close("a")
        reason = "ensemble-session close: " + "x" * 600
        path = os.path.join(self.directory, "close-failures.jsonl")
        self.assertEqual(str(caught.exception), f"{reason}; logged to {path}")
        self.assertIn("a", self.roster.entries())
        (line,) = self.failures()
        self.assertEqual(line["reason"], reason[:500])

    def test_a_trace_that_cannot_be_written_never_hides_the_close_failure(self):
        self.answers["a"] = mock.Mock(returncode=1, stdout="", stderr="boom\n")
        os.mkfifo(os.path.join(self.directory, "close-failures.jsonl"))
        with self.assertRaisesRegex(RuntimeError, "ensemble-session close: boom") as caught:
            self.close("a")
        self.assertTrue(any("close-failures" in note for note in caught.exception.__notes__))
        self.assertIn("a", self.roster.entries())

    def delegated(self, name):
        return replace(
            self.records["a"],
            name=name,
            sessions=(name,),
            sid=str(uuid.uuid4()),
            ctl=("ensemble-delegate",),
            resume=("ensemble-delegate", "resume", name),
        )

    def test_close_all_logs_each_failed_entry_once_and_removes_the_rest(self):
        for name in ("d", "e"):
            self.records[name] = self.delegated(name)
            self.live(name, record=self.records[name])
        orphan = self.delegated("orphan")
        self.listed = [orphan]
        self.answers["d"] = mock.Mock(returncode=1, stdout="", stderr="down\n")
        with self.assertRaisesRegex(RuntimeError, "ensemble-delegate close: down"):
            self.close_all()
        delegated = [records for argv, records in self.calls if argv[0] == "ensemble-delegate"]
        self.assertEqual(delegated, [[self.records["d"], self.records["e"], orphan]])
        self.assertEqual(list(self.roster.entries()), ["d", "e"])
        self.assertEqual(
            [(line["name"], line["reason"]) for line in self.failures()],
            [("d", "ensemble-delegate close: down"), ("e", "ensemble-delegate close: down")],
        )

    def test_close_all_names_a_listed_orphan_and_logs_no_line_for_it(self):
        orphan = self.delegated("orphan")
        self.listed = [orphan]
        self.answers["orphan"] = mock.Mock(returncode=1, stdout="", stderr="down\n")
        self.roster.remove("b")
        self.roster.remove("c")
        self.roster.remove("a")
        with self.assertRaisesRegex(RuntimeError, "ensemble-delegate close: down"):
            self.close_all()
        self.assertEqual((self.roster.entries(), self.failures()), ({}, []))
        self.assertIn(([orphan]), [records for _, records in self.calls])

    def test_close_all_keeps_the_failure_when_its_trace_cannot_be_written(self):
        self.records["d"] = self.delegated("d")
        self.live("d", record=self.records["d"])
        self.answers["d"] = mock.Mock(returncode=1, stdout="", stderr="down\n")
        os.mkfifo(os.path.join(self.directory, "close-failures.jsonl"))
        with self.assertRaisesRegex(RuntimeError, "ensemble-delegate close: down") as caught:
            self.close_all()
        self.assertTrue(any("d: close-failures" in note for note in caught.exception.__notes__))
        self.assertEqual(list(self.roster.entries()), ["d"])

    def test_a_dry_run_logs_nothing(self):
        self.answers["a"] = mock.Mock(returncode=1, stdout="", stderr="boom\n")
        self.close_all(dry_run=True)
        self.assertEqual(self.failures(), [])


class ReadSend(RosterCase):
    """read_argv and send_argv: an entry's session is the one its Record names, guarded by its sid.
    outcome: a role or issue run's recorded outcome, or after a recorded needs_input a different
    outcome block in its tui's latest reply; a worker's is the block in its latest reply.
    """

    NEEDS = (
        '{"status":"needs_input","title":"t","summary":"s","questions":["Which?"],'
        '"url":"","files":[],"deliverable":""}'
    )

    def setUp(self):
        super().setUp()
        self.worker = replace(self.record, kind="worker", name="w1", sessions=("w1",), sid=None)
        self.issue = replace(
            self.record,
            kind="pipeline",
            name="TASK-1",
            sessions=("pm-TASK-1-abcdef12",),
            workdir=os.path.join(self.home, "work", "TASK-1"),
            ctl=("ensemble-orchestrator",),
            resume=("ensemble-orchestrator", "resume", "TASK-1"),
        )
        self.role = replace(
            self.issue,
            kind="role",
            name="planner",
            sessions=("planner",),
            workdir=os.path.join(self.home, "adhoc", "planner"),
            ctl=("ensemble-delegate",),
            resume=("ensemble-delegate", "resume", "planner"),
        )
        self.worker, self.issue, self.role = map(self.own, (self.worker, self.issue, self.role))
        self.crew = Crew(self.roster)

    def own(self, record, **changes):
        """record, with changes and a fresh sid, committed as a live entry."""
        record = replace(record, **{"sid": str(uuid.uuid4()), **changes})
        self.live(record.name, record=record)
        return record

    def test_read_hands_off_to_the_sessions_screen(self):
        self.assertEqual(
            self.crew.read_argv("w1"),
            ("ensemble-session", "read", "w1", "--sid", self.worker.sid),
        )

    def test_read_with_lines_adds_them(self):
        self.assertEqual(
            self.crew.read_argv("w1", lines=5),
            ("ensemble-session", "read", "w1", "--sid", self.worker.sid, "--lines", "5"),
        )

    def test_reply_hands_off_to_the_sessions_reply(self):
        self.assertEqual(
            self.crew.read_argv("w1", reply=True),
            ("ensemble-session", "reply", "w1", "--sid", self.worker.sid),
        )

    @staticmethod
    def block(body):
        return f"All set.\n```ensemble-outcome\n{body}\n```\n"

    def outcome(self, name, *, recorded=(0, "null\n", ""), reply=(0, "", "")):
        """crew.outcome(name) with the delegate's outcome and the session's reply faked; the
        result and the commands run.
        """
        calls = []

        def run(argv, **_options):
            calls.append(tuple(argv))
            answer = recorded if argv[0] == "ensemble-delegate" else reply
            if isinstance(answer, BaseException):
                raise answer
            code, out, err = answer
            return mock.Mock(returncode=code, stdout=out, stderr=err)

        with mock.patch("subprocess.run", side_effect=run):
            return self.crew.outcome(name), calls

    def reply_argv(self, record):
        return ("ensemble-session", "reply", record.sessions[0], "--sid", record.sid)

    def test_outcome_after_an_answered_needs_input_is_the_tuis_newer_block(self):
        newer = (
            (
                '{"status": "done", "title": "x", "summary": "y", "deliverable": "d"}',
                '{"status":"done","title":"x","summary":"y","deliverable":"d"}',
            ),
            (
                '{"status": "needs_input", "title": "t", "summary": "s", "questions": ["Other?"]}',
                '{"status":"needs_input","title":"t","summary":"s","questions":["Other?"]}',
            ),
        )
        for record in (self.issue, self.role):
            for body, printed in newer:
                with self.subTest(kind=record.kind, body=body):
                    result, calls = self.outcome(
                        record.name,
                        recorded=(0, self.NEEDS + "\n", ""),
                        reply=(0, self.block(body), ""),
                    )
                    self.assertEqual(result, printed)
                    self.assertEqual(
                        calls,
                        [("ensemble-delegate", "outcome", record.workdir), self.reply_argv(record)],
                    )

    def test_outcome_other_than_needs_input_is_the_recorded_one_and_reads_no_reply(self):
        for recorded in (
            "null",
            '{"status":"done","title":"t","summary":"s","questions":[],"url":"","files":[],'
            '"deliverable":"d"}',
            '{"status":"failed","title":"t","summary":"s"}',
        ):
            with self.subTest(recorded=recorded):
                result, calls = self.outcome(
                    "TASK-1",
                    recorded=(0, recorded + "\n", ""),
                    reply=(0, self.block('{"status": "done"}'), ""),
                )
                self.assertEqual(result, recorded)
                self.assertEqual(calls, [("ensemble-delegate", "outcome", self.issue.workdir)])

    def test_needs_input_stays_when_the_tui_has_no_newer_outcome(self):
        same = (
            '{"status": "needs_input", "title": " t ", "summary": "other", "questions": ["Which?"]}'
        )
        for reply in (
            (0, "", ""),
            (0, "Still thinking.\n", ""),
            (0, self.block(same), ""),
            (0, self.block("[1]"), ""),
            (0, self.block("not json"), ""),
            (1, "", "no such session"),
            TimeoutExpired(("ensemble-session",), 30),
            OSError("not found"),
        ):
            with self.subTest(reply=reply):
                result, _ = self.outcome("TASK-1", recorded=(0, self.NEEDS + "\n", ""), reply=reply)
                self.assertEqual(result, self.NEEDS)

    def test_needs_input_stays_for_a_run_naming_no_single_session_or_sid(self):
        self.own(self.issue, name="headless", sessions=())
        entries = self.roster.entries()
        entries["TASK-1"] = replace(entries["TASK-1"], record=replace(self.issue, sid=None))
        for name in ("headless", "TASK-1"):
            with (
                self.subTest(name=name),
                mock.patch.object(self.roster, "entries", return_value=entries),
            ):
                result, calls = self.outcome(
                    name,
                    recorded=(0, self.NEEDS + "\n", ""),
                    reply=(0, self.block('{"status": "done"}'), ""),
                )
                self.assertEqual(result, self.NEEDS)
                self.assertEqual(len(calls), 1)

    def test_a_workers_outcome_is_the_last_block_of_its_latest_reply_else_null(self):
        two = self.block('{"status": "needs_input"}') + self.block('{"status": "done"}')
        for reply, printed in (
            (self.block('{"status": "done", "url": "u"}'), '{"status":"done","url":"u"}'),
            (two, '{"status":"done"}'),
            (self.block("not json"), "null"),
            ("Just prose.\n", "null"),
            ("", "null"),
        ):
            with self.subTest(reply=reply):
                result, calls = self.outcome("w1", reply=(0, reply, ""))
                self.assertEqual(result, printed)
                self.assertEqual(calls, [self.reply_argv(self.worker)])

    def test_a_workers_unreadable_reply_is_an_error(self):
        argv = " ".join(self.reply_argv(self.worker))
        for reply, reason in (((1, "", "gone\n"), "gone"), ((3, "", ""), "exit 3")):
            with (
                self.subTest(reply=reply),
                self.assertRaisesRegex(RuntimeError, f"^{argv}: {reason}$"),
            ):
                self.outcome("w1", reply=reply)

    def test_a_workers_outcome_needs_its_single_session_and_sid(self):
        self.own(self.worker, name="pair", sessions=("s1", "s2"))
        with self.assertRaisesRegex(
            ValueError, r"^pair: no single session to read or send to \(sessions: 2\)$"
        ):
            self.outcome("pair")
        entries = self.roster.entries()
        entries["w1"] = replace(entries["w1"], record=replace(self.worker, sid=None))
        with (
            mock.patch.object(self.roster, "entries", return_value=entries),
            self.assertRaisesRegex(ValueError, "^w1: no sid to guard its session$"),
        ):
            self.outcome("w1")

    def test_an_unreadable_recorded_outcome_is_an_error(self):
        argv = f"ensemble-delegate outcome {self.issue.workdir}"
        for recorded, reason in (
            ((1, "", "no run\n"), "no run"),
            ((0, "[]\n", ""), "not an outcome: '\\[\\]'"),
            ((0, "nope\n", ""), "not an outcome: 'nope'"),
        ):
            with (
                self.subTest(recorded=recorded),
                self.assertRaisesRegex(RuntimeError, f"^{argv}: {reason}$"),
            ):
                self.outcome("TASK-1", recorded=recorded)

    def test_an_issue_runs_session_is_its_tui_not_its_id(self):
        self.assertEqual(self.crew.read_argv("TASK-1")[2], "pm-TASK-1-abcdef12")

    def test_unknown_entry_is_refused(self):
        for read in (self.crew.read_argv, self.crew.outcome):
            with self.assertRaisesRegex(ValueError, "^not in roster: nobody$"):
                read("nobody")

    def test_an_entry_without_record_is_refused(self):
        self.begin("pending")
        for read in (self.crew.read_argv, self.crew.outcome):
            with self.assertRaisesRegex(RuntimeError, "^pending: starting: no Record$"):
                read("pending")

    def test_a_record_naming_no_single_session_is_refused(self):
        for name, sessions in (("headless", ()), ("pair", ("s1", "s2"))):
            self.own(self.role, name=name, sessions=sessions)
            with self.subTest(sessions=sessions):
                for options in ({}, {"reply": True}):
                    with self.assertRaisesRegex(
                        ValueError,
                        f"^{name}: no single session to read or send to "
                        rf"\(sessions: {len(sessions)}\)$",
                    ):
                        self.crew.read_argv(name, **options)

    def test_a_record_without_sid_is_refused(self):
        # The roster commits only Records carrying their launch sid; a damaged one may not.
        entries = self.roster.entries()
        entries["w1"] = replace(entries["w1"], record=replace(self.worker, sid=None))
        for options in ({}, {"reply": True}):
            with (
                self.subTest(options=options),
                mock.patch.object(self.roster, "entries", return_value=entries),
                self.assertRaisesRegex(ValueError, "^w1: no sid to guard its session$"),
            ):
                self.crew.read_argv("w1", **options)

    def test_a_run_without_workdir_has_no_run_outcome(self):
        self.own(self.role, name="bare", workdir=None)
        with self.assertRaisesRegex(ValueError, "^bare: no workdir to read its run outcome$"):
            self.outcome("bare")

    def test_send_pastes_text_after_a_separator_and_waits_for_its_delivery(self):
        for text in ("answer", "-x"):
            with self.subTest(text=text):
                self.assertEqual(
                    self.crew.send_argv("w1", text=text),
                    (
                        "ensemble-session",
                        "send",
                        "--sid",
                        self.worker.sid,
                        "--wait",
                        str(SEND_WAIT),
                        "w1",
                        "--",
                        text,
                    ),
                )

    def test_send_text_returns_the_sessions_word_and_exit(self):
        for stdout, code, found in (
            ("delivered\n", 0, ("delivered", 0)),
            ("undelivered\n", 1, ("undelivered", 1)),
            ("", 2, (None, 2)),
        ):
            with (
                self.subTest(stdout=stdout),
                mock.patch(
                    "subprocess.run",
                    return_value=CompletedProcess((), code, stdout=stdout),
                ) as run,
            ):
                self.assertEqual(self.crew.send_text("w1", "answer"), found)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], self.crew.send_argv("w1", text="answer"))
            options = run.call_args.kwargs
            self.assertEqual(options["stdout"], PIPE)
            self.assertNotIn("stderr", options)
            self.assertNotIn("timeout", options)
            self.assertNotIn(EVENTS_ENV, options["env"])

    def test_send_text_reports_a_missing_session_command(self):
        with (
            mock.patch("subprocess.run", side_effect=FileNotFoundError("ensemble-session")),
            self.assertRaisesRegex(RuntimeError, "ensemble-session"),
        ):
            self.crew.send_text("w1", "answer")

    def test_send_keys(self):
        for keys in (("Escape",), ("Down", "Enter")):
            with self.subTest(keys=keys):
                self.assertEqual(
                    self.crew.send_argv("w1", keys=keys),
                    ("ensemble-session", "send", "w1", "--sid", self.worker.sid, "--key", *keys),
                )

    def test_send_to_an_issue_run_reaches_its_tui(self):
        self.assertEqual(
            self.crew.send_argv("TASK-1", text="answer")[2:7],
            ("--sid", self.issue.sid, "--wait", str(SEND_WAIT), "pm-TASK-1-abcdef12"),
        )

    def test_send_needs_one_session_and_its_sid(self):
        self.own(self.role, name="headless", sessions=())
        with self.assertRaisesRegex(ValueError, r"^headless: no single session .*\(sessions: 0\)$"):
            self.crew.send_argv("headless", text="answer")
        entries = self.roster.entries()
        entries["w1"] = replace(entries["w1"], record=replace(self.worker, sid=None))
        with (
            mock.patch.object(self.roster, "entries", return_value=entries),
            self.assertRaisesRegex(ValueError, "^w1: no sid to guard its session$"),
        ):
            self.crew.send_argv("w1", keys=("Enter",))

    def test_reading_writes_no_roster_file(self):
        before = Path(self.roster.path).read_bytes()
        self.crew.read_argv("w1")
        self.outcome("planner", reply=(0, self.block('{"status": "done"}'), ""))
        self.outcome("w1", reply=(0, self.block('{"status": "done"}'), ""))
        self.assertEqual(Path(self.roster.path).read_bytes(), before)

    def test_hand_off_execs_with_crews_child_environment(self):
        argv = ("ensemble-session", "read", "w1", "--sid", self.worker.sid)
        polluted = {"ENSEMBLE_SID": "other", "ENSEMBLE_EVENTS": "/events", "KEEP": "1"}
        with (
            mock.patch.dict(os.environ, polluted),
            mock.patch("os.execvpe") as execvpe,
        ):
            hand_off(argv)
        execvpe.assert_called_once()
        file, called, env = execvpe.call_args.args
        self.assertEqual((file, called), ("ensemble-session", argv))
        self.assertEqual(env["KEEP"], "1")
        self.assertFalse({"ENSEMBLE_SID", "ENSEMBLE_EVENTS"} & env.keys())
