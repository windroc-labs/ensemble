"""The session harness, `python3 -P -s -m ensemble.session.harness.process [--caller FD] <dir>`:
owns one worker from start to close. SIGTERM, SIGHUP and EOF on FD (a headless start's caller
pipe, channel.Tie) close. SIGNALS a caller held over its spawn are unblocked once handled.
"""

from __future__ import annotations

import logging
import math
import os
import signal
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

from ensemble.session.engine.hosted_session import HostedSession
from ensemble.session.engine.types import (
    ClientBound,
    ConfigError,
    Exited,
    KeyPress,
    SessionBusy,
    SessionError,
    SessionEvent,
    Stderr,
    TurnEnd,
    TurnFailed,
    TurnStarted,
    Unanswered,
)
from ensemble.session.harness.channel import (
    DRAIN,
    SLICE,
    Channel,
    encode,
    hung_up,
    request_wait,
)
from ensemble.session.harness.channel import (
    close_wait as close_wait_default,
)
from ensemble.session.harness.dispatch import Dispatch, load_handlers
from ensemble.session.harness.types import SERVED, Logged, Op
from ensemble.session.harness.view import dialog
from ensemble.session.hosts.base import SIGNALS, phase_reporter

POLL = 0.5
STATUS_EVERY = 1.0
SEND_MAX = 1 << 20
KEYS_MAX = 64
LINES_MAX = 10000
LOG = logging.getLogger("session")

Event = SessionEvent | Stderr | ClientBound


class Worker(Protocol):
    """hosted_session.Owned."""

    @property
    def name(self) -> str | None: ...
    @property
    def sid(self) -> str: ...
    @property
    def generation(self) -> str: ...
    @property
    def opening_pending(self) -> str | None: ...
    @property
    def remote(self) -> bool: ...
    @property
    def up(self) -> bool: ...

    def pump(self, wait: float) -> tuple[list[Event], bool]: ...
    def record(self, event: Event) -> None: ...
    def stop(self) -> list[Event]: ...
    def close(self) -> list[Event]: ...
    def returncode(self) -> int | None: ...
    def confirm_end(self, timeout: float) -> int | None: ...
    def view(self, channel: Channel, idle_timeout: float | None = None) -> Any: ...
    def try_send(self, text: str, pending: Callable[[], bool]) -> bool | str: ...
    def press(self, keys: Sequence[KeyPress], pending: Callable[[], bool]) -> None: ...
    def screen(self, lines: int | None = None) -> str: ...


Begin = Callable[[dict], tuple[Worker, Sequence[Any], Sequence[Mapping[str, object]]]]


class Turns:
    """Turn ids <generation>:t<n>; a TurnStarted fails an open one as superseded."""

    def __init__(self, generation: str) -> None:
        self._generation, self._n = generation, 0
        self._open: str | None = None

    def _next(self) -> str:
        self._n += 1
        return f"{self._generation}:t{self._n}"

    def assign(self, event: Event) -> list[tuple[str | None, Event]]:
        if isinstance(event, TurnStarted):
            found = self._fail("superseded", "")
            self._open = self._next()
            return [*found, (self._open, event)]
        if isinstance(event, TurnEnd | TurnFailed):
            turn = self._open or self._next()
            self._open = None
            return [(turn, event)]
        return [(self._open, event)]

    def exited(self, code: int) -> list[tuple[str | None, Event]]:
        return self._fail("exited", f"worker exited {code} mid-turn")

    def _fail(self, error: str, detail: str) -> list[tuple[str | None, Event]]:
        if self._open is None:
            return []
        turn, self._open = self._open, None
        return [(turn, TurnFailed(error, detail))]


class Harness:
    """The owner loop; its channel already held."""

    def __init__(
        self,
        channel: Channel,
        *,
        poll: float = POLL,
        close_wait: float | None = None,
        drain: float = DRAIN,
        caller: int | None = None,
    ) -> None:
        self._channel, self._poll, self._drain = channel, poll, drain
        self._close_wait = close_wait_default() if close_wait is None else close_wait
        self._caller = caller
        if caller is not None:
            os.set_blocking(caller, False)
        self._status: dict[str, Any] = {"state": "starting", "pid": os.getpid(), "pending": 0}
        self._seq, self._written = 0, 0.0
        self._signal: int | None = None
        self._worker: Worker | None = None
        self._dispatch: Dispatch | None = None
        self._turns = Turns("")
        self._leftover: list[tuple[str, Op, dict]] = []
        self._sends: dict[str, tuple[float, str]] = {}
        self._code: int | None = None
        self._ending: list[tuple[str, bool, str | None]] = []

    def signalled(self, number: int, _frame: object) -> None:
        self._signal = number

    def run(self, begin: Begin) -> int:
        """0 once the worker ended and handlers drained; 1 for a failed start or loop."""
        self._write()
        try:
            request = self._channel.take_request()
            with phase_reporter(self._phase):
                worker, handlers, states = begin(request)
        except (ConfigError, SessionError) as error:
            self._channel.discard_request()
            return self._failed(error)
        self._worker, self._turns = worker, Turns(worker.generation)
        self._dispatch = Dispatch(
            handlers,
            states,
            worker.view(self._channel),
            self._channel,
            sid=worker.sid,
            generation=worker.generation,
        )
        self._status.update(
            state="running",
            sid=worker.sid,
            name=worker.name,
            generation=worker.generation,
            remote=worker.remote,
            opening=worker.opening_pending,
        )
        self._write()
        try:
            code = self._supervise(worker)
        except Exception:  # end the worker, then fail
            LOG.exception("session harness %s: failed", self._channel.directory)
            return self._abandon(worker)
        self._exited(code)
        self._drain_handlers(worker)
        return 0

    def _phase(self, phase: str | None, wait: float) -> None:
        if phase is None:
            self._status.pop("phase", None)
            self._status.pop("phase_wait", None)
        else:
            self._status.update(phase=phase, phase_wait=wait)
        self._write()

    def _supervise(self, worker: Worker) -> int:
        while True:
            inputs = (Op.SEND, Op.PRESS)
            batch = self._channel.pending(keep=inputs)
            present = {ident for ident, _, _ in batch}
            self._sends = {ident: state for ident, state in self._sends.items() if ident in present}
            waiting = False
            for index, (ident, op, data) in enumerate(batch):
                if op in SERVED:
                    if waiting and op == Op.PRESS:
                        continue
                    gate = "earlier input" if waiting and op == Op.SEND else None
                    waiting = not self._serve(worker, op, data, ident, gate=gate) or waiting
                    continue
                code = self._end(worker, op, ident)
                if code is not None:
                    self._leftover = [r for r in batch[index + 1 :] if r[1] not in inputs]
                    return code
            if self._caller is not None and hung_up(self._caller):
                LOG.info("session harness %s: its caller ended", self._channel.directory)
                self._caller, self._signal = None, signal.SIGHUP  # closed once, as for a signal
            if self._signal is not None:
                code = self._end(worker, Op.CLOSE, None)
                if code is not None:
                    return code
                self._signal = None
            found, ended = worker.pump(self._poll)
            self._pumped(worker, found, ended=ended)
            self._log(found)
            self._write_pending()
            if ended:
                code = worker.returncode()
                if code is None:  # a stopped headless run's may land later
                    code = worker.confirm_end(self._close_wait)
                return -signal.SIGHUP if code is None else code

    def _pumped(self, worker: Worker, found: Sequence[Event], *, ended: bool) -> None:
        """Opening, up and dialog written before the events are logged, so a view acting on either
        finds the other; never up once ended, as its Exited is logged only after this.
        """
        status = dict(self._status, opening=worker.opening_pending)
        if worker.up and not ended:
            status["up"] = True
        found_dialog = self._status.get("dialog")
        for event in found:
            found_dialog = dialog(found_dialog, event)
        status["dialog"] = found_dialog
        if status != self._status:
            self._status = status
            self._write()

    def _serve(
        self, worker: Worker, op: Op, data: dict, ident: str, *, gate: str | None = None
    ) -> bool:
        """Any failure is a refusal that leaves the worker up."""
        if op in (Op.SEND, Op.PRESS) and not self._channel.request_pending(ident):
            self._sends.pop(ident, None)
            return True
        deadline, reason = 0.0, "request deadline"
        if op == Op.SEND:
            deadline, reason = self._sends.setdefault(ident, (_send_deadline(data), reason))
            reason = gate or reason

        def pending() -> bool:
            if not self._channel.request_pending(ident):
                return False
            if op == Op.SEND and time.monotonic() >= deadline:
                raise SessionError(f"send to {worker.name or worker.sid}: blocked by {reason}")
            return True

        try:
            if op in (Op.SEND, Op.PRESS) and not pending():
                self._sends.pop(ident, None)
                return True
            found = gate or _served(worker, op, data, pending)
        except (ConfigError, SessionError, ValueError) as error:
            self._answer(
                ident, ok=False, error=str(error), unanswered=isinstance(error, Unanswered)
            )
        else:
            if isinstance(found, str):
                self._sends[ident] = deadline, found
                return False
            if found is None:
                self._sends.pop(ident, None)
                return True
            self._answer(ident, ok=True, data=found)
        return True

    def _end(self, worker: Worker, op: Op, ident: str | None) -> int | None:
        """The exit code once confirmed (Exited logged, then answered); else None, answered."""
        try:
            final = worker.stop() if op == Op.STOP else worker.close()
        except SessionError as error:
            self._refused(op, ident, str(error))
            return None
        self._log(final)
        code = worker.confirm_end(self._close_wait)
        if code is None:
            where = f"session harness {self._channel.directory}"
            error = f"{worker.name or worker.sid}: worker exit not confirmed ({where})"
            self._refused(op, ident, error, unanswered=True)
            return None
        self._exited(code)
        self._answer_end(ident, ok=True)
        return code

    def _answer_end(self, ident: str | None, *, ok: bool, error: str | None = None) -> None:
        """A confirmed end's answer: to its own handlers' request at once (they are what the drain
        waits for), to any other once the harness is done (_drain_handlers).
        """
        if ident is not None and ident not in self._channel.asked:
            self._ending.append((ident, ok, error))
        else:
            self._answer(ident, ok=ok, error=error)

    def _exited(self, code: int) -> None:
        """Exited logged for the handlers; harness.json says draining, exited once they drained."""
        if self._code is not None:
            return
        self._code = code
        self._status.update(state="draining", returncode=code)
        self._write_pending(force=True)
        for turn, event in self._turns.exited(code):
            self._append(turn, event)
        self._append(None, Exited(code))

    def _drain_handlers(self, worker: Worker) -> None:
        assert self._dispatch is not None
        deadline = time.monotonic() + self._drain
        try:
            while self._dispatch.drain(SLICE) and time.monotonic() < deadline:
                self._serve_ended(worker)
            self._serve_ended(worker)
            self._dispatch.stop()  # before exited: its pending is final
            self._status["state"] = "exited"
            self._write_pending(force=True)
        finally:
            for ident, ok, error in self._ending:
                self._answer(ident, ok=ok, error=error)
            self._dispatch.stop()

    def _serve_ended(self, worker: Worker) -> None:
        """After the exit a request ends what is left: terminal, tui dir, viewer."""
        batch, self._leftover = [*self._leftover, *self._channel.pending()], []
        for ident, op, _ in batch:
            if op in SERVED:
                self._answer(ident, ok=False, error=f"session {worker.name}: worker exited")
                continue
            try:
                if op == Op.STOP:
                    worker.stop()
                else:
                    worker.close()
            except SessionError as error:
                self._trace(op, str(error))
                self._answer_end(ident, ok=False, error=str(error))
            else:
                self._answer_end(ident, ok=True)

    def _refused(self, op: Op, ident: str | None, error: str, *, unanswered=False) -> None:
        self._trace(op, error)
        self._answer(ident, ok=False, error=error, unanswered=unanswered)

    def _trace(self, op: Op, error: str) -> None:
        """harness.json's close_failed: the latest refused or unconfirmed stop or close."""
        LOG.warning("session harness %s: %s failed: %s", self._channel.directory, op, error)
        self._status["close_failed"] = {"op": str(op), "error": error, "at": int(time.time())}
        self._write()

    def _abandon(self, worker: Worker) -> int:
        try:
            self._log(worker.close())
            code = worker.confirm_end(self._close_wait)
        except Exception:  # still fail
            LOG.exception("session harness %s: close", self._channel.directory)
            code = None
        if code is not None:
            self._exited(code)
        self._status["state"] = "failed"
        self._write_pending(force=True)
        if self._dispatch is not None:
            self._dispatch.stop()
        return 1

    def _failed(self, error: SessionError | ConfigError) -> int:
        self._status.update(
            state="failed", error={"type": type(error).__name__, "message": str(error)}
        )
        if isinstance(error, SessionBusy):
            self._status["error"].update(lock=error.lock, holder=error.holder)
        self._write()
        return 1

    def _log(self, events: Sequence[Event]) -> None:
        assert self._worker is not None
        for event in events:
            self._worker.record(event)
            for turn, assigned in self._turns.assign(event):
                self._append(turn, assigned)

    def _append(self, turn: str | None, event: Event) -> None:
        assert self._worker is not None and self._dispatch is not None
        self._seq += 1
        logged = Logged(self._seq, f"{self._worker.generation}:{self._seq}", turn, event)
        self._channel.append({"seq": logged.seq, "id": logged.id, "turn": turn, **encode(event)})
        self._dispatch.put(logged)

    def _answer(self, ident: str | None, *, ok: bool, error: str | None = None, **kw) -> None:
        if ident is not None:
            self._sends.pop(ident, None)
            self._channel.reply(ident, ok=ok, error=error, **kw)

    def _write_pending(self, *, force: bool = False) -> None:
        pending = 0 if self._dispatch is None else self._dispatch.pending()
        now = time.monotonic()
        if force or pending != self._status["pending"] and now - self._written >= STATUS_EVERY:
            self._status["pending"] = pending
            self._write()

    def _write(self) -> None:
        self._written = time.monotonic()
        try:
            self._channel.write_status(self._status)
        except OSError as error:
            LOG.warning("session harness %s: harness.json: %s", self._channel.directory, error)


def _send_deadline(data: dict) -> float:
    wait = request_wait()
    fallback = time.monotonic() + wait - min(1.0, wait / 2)
    deadline = data.get("_send_deadline")
    if (
        isinstance(deadline, (int, float))
        and not isinstance(deadline, bool)
        and -math.inf < deadline < math.inf
    ):
        return min(deadline, fallback)
    return fallback


def _served(worker: Worker, op: Op, data: dict, pending: Callable[[], bool]) -> dict | str | None:
    """Its fields checked first (ValueError), then the worker's call."""
    if op == Op.SEND:
        text = data.get("text")
        if not isinstance(text, str) or len(text.encode()) > SEND_MAX:
            raise ValueError(f"{op}: want text, a string of at most {SEND_MAX} bytes")
        result = worker.try_send(text, pending)
        if isinstance(result, str):
            return result
        return {} if result else None
    if op == Op.PRESS:
        keys = data.get("keys")
        if (
            not isinstance(keys, list)
            or not 1 <= len(keys) <= KEYS_MAX
            or not all(isinstance(key, str) for key in keys)
        ):
            raise ValueError(f"{op}: want keys, 1 to {KEYS_MAX} key names")
        worker.press([KeyPress.parse(key) for key in keys], pending)
        return {}
    lines = data.get("lines")
    if (
        "lines" not in data
        or lines is not None
        and (type(lines) is not int or not 1 <= lines <= LINES_MAX)
    ):
        raise ValueError(f"{op}: want lines, null or 1 to {LINES_MAX}")
    return {"text": worker.screen(lines)}


def _begin(directory: str, session: type[HostedSession] = HostedSession) -> Begin:
    def begin(request: dict):
        start = session.from_harness_request(request)
        modules = load_handlers(start.spec.handlers, start.roots, load=True)
        if start.pythonpath is None:  # the worker's, as the caller's; its own imports are done
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = start.pythonpath
        worker = session.own(start.spec, display=start.display, host=start.host, owner=directory)
        return worker, modules, [handler.state for handler in start.spec.handlers]

    return begin


def main(argv: Sequence[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    caller = _caller(argv[1:-1])
    if len(argv) not in (2, 4) or caller == -1:
        print(
            "usage: python3 -m ensemble.session.harness.process [--caller FD] HARNESS_DIR",
            file=sys.stderr,
        )
        return 2
    channel = Channel(argv[-1])
    try:
        channel.hold()
    except (OSError, SessionError) as error:
        print(f"session harness {argv[-1]}: {error}", file=sys.stderr)
        return 1
    try:
        try:
            harness = Harness(channel, caller=caller)
        except OSError as error:  # a closed or bad --caller FD
            print(f"session harness {argv[-1]}: {error}", file=sys.stderr)
            return 1
        for number in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, harness.signalled)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, SIGNALS)
        return harness.run(_begin(channel.directory))
    finally:
        channel.release()


def _caller(option: Sequence[str]) -> int | None:
    """`--caller FD`'s FD, None without it, -1 when bad."""
    if not option:
        return None
    if len(option) != 2 or option[0] != "--caller" or not option[1].isdigit():
        return -1
    return int(option[1])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
