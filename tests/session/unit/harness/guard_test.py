"""Pure guard protocol and process-tree checks; no processes or credentials."""

import argparse
import contextlib
import errno
import io
import json
import os
import re
import signal
import struct
import sys
import termios
import tty
from collections import Counter, deque
from pathlib import Path
from unittest import mock

from ensemble.session.harness import guard
from ensemble.session.hosts.base import GUARD_HOOK_SOCKET
from tests.session.case import Case


@contextlib.contextmanager
def spawned(*, terminal=True, sockets=None, proc=None):
    """A guard's start with no real spawn, socket or (terminal) pty; yields (ioctl, Popen, socket)."""
    with contextlib.ExitStack() as stack:

        def patch(target, name, **options):
            return stack.enter_context(mock.patch.object(target, name, **options))

        patch(guard.ctypes, "CDLL").return_value.prctl.return_value = 0
        socket = patch(guard.socket, "socket", side_effect=sockets)
        ioctl = patch(guard.fcntl, "ioctl") if terminal else None
        if terminal:
            patch(os, "openpty", return_value=(20, 21))
            patch(os, "close")
        patch(os, "chmod")
        patch(os, "set_blocking")
        patch(os, "listdir", return_value=[])
        yield (
            ioctl,
            patch(guard.subprocess, "Popen", return_value=proc or mock.Mock(pid=100)),
            socket,
        )


def replayed(screen) -> bytes:
    return "".join(screen.replay()).encode("utf-8", "surrogateescape")


def shown(screen, rows=None, columns=None):
    """A reference terminal of the display's size that got screen's replay."""
    terminal = guard.Screen(1 << 30, rows=rows or screen.rows, columns=columns or screen.columns)
    terminal.append(replayed(screen))
    return terminal


def repainted(rows, lines) -> bytes:
    """Claude Code 2.1.314's resize redraw as recorded: home, each row erased, lines from home."""
    return b"\x1b[H" + b"\x1b[2K\x1b[1B" * rows + b"\x1b[H" + b"\r\r\n".join(lines)


def effective(modes) -> dict[str, str]:
    """modes over the defaults RESET sets, as a display holds them."""
    defaults = guard.Screen(rows=1, columns=1)
    defaults.append(guard.RESET.encode())
    return {**defaults.modes, **modes}


def history(screen) -> list[str]:
    """screen's display history as rendered, oldest first."""
    return [text for _, text in screen.lines]


def text_rows(terminal) -> list[str]:
    """terminal's history and visible rows as text, without colors or trailing blank rows."""
    found = [re.sub(r"\x1b\[[0-9;:]*m", "", line).rstrip() for line in history(terminal)]
    found += [guard.line_text(row) for row in terminal.cells]
    while found and not found[-1]:
        found.pop()
    return found


def logical(terminal) -> list[str]:
    """terminal's history and visible rows as logical lines, without colors."""
    found, current = [], ""
    rows = [
        (re.sub(r"\x1b\[[0-9;:]*m", "", line), line.endswith("\r\n")) for line in history(terminal)
    ]
    rows += [("".join(text for text, _ in row), not row.wrapped) for row in terminal.cells]
    for text, ended in rows:
        current += text.removesuffix("\r\n") if ended else text
        if ended:
            found.append(current.rstrip())
            current = ""
    return [*found, current.rstrip()] if current else found


class Base(Case):
    def runtime(self, *, terminal=False, display_grace=False, size=guard.SIZE, **options):
        args = argparse.Namespace(
            hook_socket=self.home + "/hook",
            display_socket=None,
            display_grace=display_grace,
            terminal=terminal,
            size=size,
            command=["fake"],
        )
        return guard.Guard(args, **options)


SIZED = guard.json_frame(b"w", {"rows": 24, "columns": 80})


class DisplayTest(Base):
    def output(self, runtime, data):
        for start in range(0, len(data), guard.READ_SIZE):
            with mock.patch.object(os, "read", return_value=data[start : start + guard.READ_SIZE]):
                runtime.read_stream(8)

    def terminal(self, *parts):
        runtime = self.runtime(terminal=True)
        runtime.screen = mock.Mock()
        runtime.screen.replay.side_effect = lambda: deque(parts or ["current screen"])
        runtime.streams[8] = b"t"
        return runtime

    @staticmethod
    def connect(runtime, send, *, sized=True):
        server, peer = mock.Mock(), mock.Mock()
        server.accept.return_value = (peer, "")
        peer.send.side_effect = send
        runtime.take_display(server)
        if sized:
            runtime.display_frame(peer, b"w", SIZED[5:])
        return peer

    @staticmethod
    def drain(runtime, peer, limit=100000):
        for _ in range(limit):
            if peer not in runtime.display_writers():
                return
            runtime.write_display(peer)

    def test_nothing_before_w_then_replay_before_live(self):
        runtime, sent = self.terminal("history", "screen"), []
        peer = self.connect(
            runtime, lambda chunk: sent.append(bytes(chunk)) or len(chunk), sized=False
        )
        self.output(runtime, b"before")
        self.assertEqual((runtime.display_writers(), runtime.owed()), ([], [peer]))
        runtime.display_frame(peer, b"w", SIZED[5:])
        self.output(runtime, b"after")
        self.drain(runtime, peer)
        self.assertEqual(b"".join(sent), b"historyscreenafter")

    def test_a_later_w_only_resizes(self):
        runtime = self.terminal()
        peer = self.connect(runtime, len)
        runtime.display_frame(peer, b"w", guard.json_frame(b"w", {"rows": 5, "columns": 9})[5:])
        self.assertEqual(runtime.screen.replay.call_count, 1)
        self.assertEqual(runtime.sizes[peer], (5, 9))

    def test_a_display_without_w_gets_nothing_but_types(self):
        runtime = self.terminal()
        peer = self.connect(runtime, len, sized=False)
        peer.recv.return_value = guard.frame(b"i", b"typed")
        runtime.peer_read(peer)
        self.output(runtime, b"live")
        self.assertEqual((runtime.input, peer.send.call_count), (b"typed", 0))

    def test_short_writes_and_eagain_keep_replay_before_live(self):
        screen = "\x1b[31m早\x1b[0m\r\n"
        live = b"\x1b[32mlive\x1b[0m\r\n"
        runtime = self.terminal("history\r\n", screen)
        sent, attempts = [], []

        def send(chunk):
            attempts.append(None)
            if len(attempts) == 1:
                raise BlockingIOError
            sent.append(bytes(chunk[:2]))
            return min(2, len(chunk))

        peer = self.connect(runtime, send)
        self.output(runtime, live)
        self.drain(runtime, peer)
        self.assertEqual(b"".join(sent), b"history\r\n" + screen.encode() + live)

    def test_replay_larger_than_the_buffer_limit_is_sent_in_batches(self):
        parts = ["x" * (3 << 20), "中" * (1 << 20), "y" * 10]
        runtime, sent = self.terminal(*parts), []
        peer = self.connect(runtime, lambda chunk: sent.append(len(chunk)) or len(chunk))
        self.output(runtime, b"z" * 100)
        self.assertIn(peer, runtime.peers)
        self.drain(runtime, peer)
        self.assertEqual(sum(sent), len("".join(parts).encode()) + 100)
        self.assertLessEqual(max(sent), guard.READ_SIZE)

    def test_live_backlog_over_the_limit_drops_only_that_display(self):
        runtime = self.terminal("x" * (guard.BUFFER_MAX + 1))
        peer = self.connect(runtime, mock.Mock(side_effect=BlockingIOError))
        other = self.connect(runtime, mock.Mock(side_effect=BlockingIOError))
        self.output(runtime, b"x" * guard.BUFFER_MAX)
        self.assertEqual((peer in runtime.peers, other in runtime.peers), (True, True))
        self.output(runtime, b"x")
        self.assertNotIn(peer, runtime.peers)
        self.assertIsNone(runtime.closing)
        self.assertFalse(runtime.output)

    def test_send_failure_drops_only_that_display(self):
        for result in (BrokenPipeError(), 0):
            with self.subTest(result=result):
                runtime = self.terminal()
                send = mock.Mock()
                if isinstance(result, BaseException):
                    send.side_effect = result
                else:
                    send.return_value = result
                peer = self.connect(runtime, send)
                runtime.write_display(peer)
                self.assertNotIn(peer, runtime.peers)
                self.assertNotIn(peer, runtime.displays)
                self.assertIsNone(runtime.closing)

    def test_a_second_display_gets_its_own_replay_at_its_size(self):
        runtime = self.runtime(terminal=True, size=(10, 60))
        runtime.master = 20
        runtime.streams[8] = b"t"
        self.output(
            runtime, b"".join(b"\x1b[3%dmline-%d\x1b[0m\r\n" % (i % 7, i) for i in range(40))
        )
        sent = {}
        with mock.patch.object(guard.fcntl, "ioctl"):
            first = self.connect(
                runtime,
                lambda chunk: sent.setdefault("first", []).append(bytes(chunk)) or len(chunk),
            )
            server, second = mock.Mock(), mock.Mock()
            server.accept.return_value = (second, "")
            second.send.side_effect = lambda chunk: (
                sent.setdefault("second", []).append(bytes(chunk)) or len(chunk)
            )
            runtime.take_display(server)
            runtime.display_frame(
                second, b"w", guard.json_frame(b"w", {"rows": 6, "columns": 30})[5:]
            )
        self.assertEqual(runtime.size, (6, 30))
        for peer in (first, second):
            self.drain(runtime, peer)
        terminal = guard.Screen(1 << 30, rows=6, columns=30)
        terminal.append(b"".join(sent["second"]))
        self.assertEqual(terminal.text(None), runtime.screen.text(None))
        self.assertIn("\x1b[0;31mline-1\x1b[0m\r\n", history(terminal))

    def test_a_display_sized_inside_a_split_character_shows_it_whole(self):
        runtime, sent = self.runtime(terminal=True), []
        runtime.streams[8] = b"t"
        self.output(runtime, b"ab\xe4")
        with mock.patch.object(guard.fcntl, "ioctl"):
            peer = self.connect(runtime, lambda chunk: sent.append(bytes(chunk)) or len(chunk))
        self.output(runtime, b"\xb8\xadc\r\nnext")
        self.drain(runtime, peer)
        terminal = guard.Screen(1 << 30, rows=24, columns=80)
        terminal.append(b"".join(sent))
        self.assertEqual(runtime.screen.text(None), "ab中c\nnext")
        self.assertEqual(terminal.text(None), runtime.screen.text(None))

    def test_displays_share_history_strings_and_pin_at_most_their_bound(self):
        runtime = self.runtime(terminal=True)
        runtime.streams[8] = b"t"
        self.output(runtime, b"".join(b"row-%d\r\n" % i for i in range(100)))
        peer = self.connect(runtime, mock.Mock(side_effect=BlockingIOError))
        replay = runtime.displays[peer].replay
        self.assertTrue(any(part is history(runtime.screen)[0] for part in replay))
        self.output(runtime, b"".join(b"new-%d\r\n" % i for i in range(3000)))
        pinned = sum(len(part.encode()) for part in replay)
        self.assertLessEqual(
            pinned, guard.LINES_SIZE + len(replay[-1].encode()) + len(replay[-2].encode())
        )

    def test_exit_grace_drains_the_replay_before_returning(self):
        self.drain_exit("\x1b[31m" + "x" * (guard.READ_SIZE + 17))

    def test_large_exit_replay_keeps_draining_while_the_display_progresses(self):
        self.drain_exit("x" * (16 << 20), progressing=True)

    def test_stalled_exit_display_is_released_after_inactivity(self):
        self.drain_exit("screen", stalled=True)

    def test_a_sizeless_exit_display_is_released_after_the_wait(self):
        self.drain_exit("screen", sizeless=True)

    def test_explicit_close_reclaims_a_guard_during_a_large_progressing_replay(self):
        for close in ("command", "eof"):
            with self.subTest(close=close):
                self.drain_exit("x" * (16 << 20), progressing=True, close=close)

    def test_screen_query_during_exit_grace_keeps_exit_the_last_frame(self):
        self.drain_exit("x" * (16 << 20), progressing=True, close="query")

    def drain_exit(self, data, *, progressing=False, stalled=False, sizeless=False, close=None):
        runtime = self.runtime(terminal=True, display_grace=True)
        runtime.screen = mock.Mock()
        runtime.screen.replay.return_value = deque([data])
        runtime.screen.text.return_value = "current screen"
        runtime.args.display_socket = self.home + "/display"
        hook_server, display_server, peer = mock.Mock(), mock.Mock(), mock.Mock()
        hook_server.accept.side_effect = BlockingIOError
        display_server.accept.side_effect = [(peer, ""), *([BlockingIOError] * 5000)]
        peer.recv.return_value = SIZED
        proc = mock.Mock(pid=100, returncode=None)
        chunks = iter([b"output", b""])
        now, sent, requested, captured = [100.0], [], [], []

        def read(_fd, _size):
            if _fd == 0:
                if close == "query":
                    return guard.json_frame(b"q", {"lines": None}) + guard.json_frame(b"c", {})
                return guard.json_frame(b"c", {}) if close == "command" else b""
            chunk = next(chunks)
            now[0] += 0.2
            if not chunk:
                proc.returncode = 0
            return chunk

        def send(chunk):
            if stalled:
                raise BlockingIOError
            count = min(4096, len(chunk))
            sent.append(bytes(chunk[:count]))
            if progressing:
                now[0] += count / (1 << 20)
            return count

        peer.send.side_effect = send

        def select(readers, writers, _errors, _timeout):
            if stalled or sizeless:
                now[0] += 0.1
            if close and runtime.exit_sent and now[0] - runtime.exit_at >= 0.2:
                if not requested:
                    requested.append(now[0])
                return [0] if 0 in readers else [], writers, []
            ready = [20] if 20 in readers else []
            if peer in readers and not sizeless:
                ready.append(peer)
            return ready, writers, []

        with (
            spawned(sockets=[hook_server, display_server], proc=proc),
            mock.patch.object(os, "waitpid", side_effect=ChildProcessError),
            mock.patch.object(os, "read", side_effect=read),
            mock.patch.object(
                os, "write", side_effect=lambda _fd, chunk: captured.append(chunk) or len(chunk)
            ),
            mock.patch.object(guard.time, "monotonic", side_effect=lambda: now[0]),
            mock.patch.object(guard.select, "select", side_effect=select),
        ):
            self.assertEqual(runtime.run(), 0)
        if close:
            self.assertTrue(requested)
            self.assertLess(now[0] - requested[0], 10)
            self.assertLess(len(b"".join(sent)), len(data))
        else:
            self.assertEqual(b"".join(sent), b"" if stalled or sizeless else data.encode())
        if sizeless:
            self.assertGreaterEqual(now[0] - runtime.exit_at, guard.DISPLAY_DRAIN_WAIT)
        frames = guard.Decoder().feed(b"".join(captured))
        kinds = [kind for kind, _ in frames]
        self.assertEqual(kinds[-1], b"x")
        self.assertEqual(kinds.count(b"x"), 1)
        self.assertEqual(
            json.loads(frames[-1][1]),
            {"returncode": 0, "text": "current screen", "reason": "client exited"},
        )


class CellTest(Base):
    def test_sgr_sets_and_clears_each_slot_from_integers(self):
        cases = (
            ("1;31", {0: "1", 8: "31"}),
            ("1;22", {}),
            ("38;5;208;48;2;1;2;3", {8: "38;5;208", 9: "48;2;1;2;3"}),
            ("38:2::1:2:3;58:5:9", {8: "38;2;1;2;3", 10: "58;5;9"}),
            ("38:2:1:2:3", {8: "38;2;1;2;3"}),
            ("4:3;53", {2: "4:3", 7: "53"}),
            ("4:3;4:0", {}),
            ("7;9;0;3", {1: "3"}),
            ("38;5;256;31", {8: "31"}),
            ("38;7;1", {0: "1"}),  # an unknown color kind consumes only itself
            ("x;1;;95", {8: "95"}),
            ("101;49", {}),
        )
        for raw, slots in cases:
            with self.subTest(raw=raw):
                expected = tuple(slots.get(i) for i in range(len(guard.PLAIN)))
                self.assertEqual(guard.sgr(guard.PLAIN, raw), expected)

    def test_only_a_bare_sgr_sets_the_pen(self):
        for wire in (b"\x1b[4:3$m", b"\x1b[?4m", b"\x1b[>4;2m", b"\x1b[31 m"):
            with self.subTest(wire=wire):
                screen = guard.Screen(rows=2, columns=8)
                screen.append(wire + b"x")
                self.assertEqual(screen.cells[0][0], ("x", guard.PLAIN))

    def test_cells_keep_their_pen_and_erase_keeps_the_background(self):
        screen = guard.Screen(rows=2, columns=6)
        screen.append(b"\x1b[1;31ma\x1b[44mb\x1b[0mc\x1b[42m\x1b[K")
        red = guard.sgr(guard.PLAIN, "1;31")
        self.assertEqual(
            screen.cells[0][:3], [("a", red), ("b", guard.sgr(red, "44")), ("c", guard.PLAIN)]
        )
        self.assertEqual(screen.cells[0][3], (" ", guard.sgr(guard.PLAIN, "42")))
        self.assertEqual(screen.text(None), "abc")

    def test_c1_code_points_never_become_cells(self):
        screen = guard.Screen(rows=2, columns=12)
        screen.append("a\x9b6n\x9d52;x\x07b".encode())
        self.assertEqual(screen.text(None), "a6n52;x\x07b".replace("\x07", ""))
        self.assertFalse(any("\x80" <= text <= "\x9f" for text, _ in screen.cells[0]))

    def test_autowrap_marks_the_row_and_a_newline_or_erase_clears_it(self):
        screen = guard.Screen(rows=4, columns=4)
        screen.append(b"abcdef\r\nxy")
        self.assertEqual([row.wrapped for row in screen.cells], [True, False, False, False])
        screen.append(b"\x1b[1;1H\n")
        self.assertFalse(screen.cells[0].wrapped)
        screen.append(b"\x1b[3;1Hwxyz12\x1b[3;2H\x1b[K")
        self.assertFalse(screen.cells[2].wrapped)
        screen.append(b"\x1b[3;1Hwxyz12\x1b[3;2H\x1b[1K")
        self.assertTrue(screen.cells[2].wrapped)

    def test_a_wide_character_at_the_margin_leaves_an_empty_skipped_cell(self):
        screen = guard.Screen(rows=2, columns=4)
        screen.append("abc中".encode())
        self.assertEqual(screen.cells[0][3], ("", guard.PLAIN))
        self.assertTrue(screen.cells[0].wrapped)
        self.assertEqual(screen.text(None), "abc\n中")


class HistoryTest(Base):
    def test_display_history_keeps_the_last_2000_rows_at_output_width(self):
        screen = guard.Screen(rows=5, columns=10)
        screen.append(b"".join(b"line-%04d\r\n" % i for i in range(3000)))
        self.assertEqual(len(screen.lines), guard.LINES)
        self.assertEqual(
            (history(screen)[0], history(screen)[-1]), ("line-0996\r\n", "line-2995\r\n")
        )
        screen.append(b"x" * 25 + b"\r\n" + b"\r\n" * 5)
        retired = history(screen)
        start = retired.index("x" * 10)
        self.assertEqual(retired[start : start + 3], ["x" * 10, "x" * 10, "xxxxx\r\n"])

    def test_rows_render_their_colors(self):
        screen = guard.Screen(rows=2, columns=20)
        screen.append(b"\x1b[1;31mred\x1b[0m plain\x1b[44m\r\n\r\n")
        self.assertEqual(history(screen)[0], "\x1b[0;1;31mred\x1b[0m plain\r\n")

    def test_the_byte_bound_drops_the_oldest_rows(self):
        screen = guard.Screen(rows=1, columns=4000)
        heavy = "a" + "\u0301" * 15  # 31 bytes a cell
        for number in range(80):
            screen.cells[0] = guard.Row(
                [(str(number % 10), guard.PLAIN)] + [(heavy, guard.PLAIN)] * 3999
            )
            screen.append(b"\n")
        row = len(history(screen)[-1].encode())
        self.assertEqual(len(screen.lines), guard.LINES_SIZE // row)
        self.assertEqual(screen.lines_size, len(screen.lines) * row)
        self.assertTrue(history(screen)[-1].startswith("9"))

    def test_display_and_read_histories_are_independent(self):
        screen = guard.Screen(rows=2, columns=10)
        screen.append(b"".join(b"r%d\r\n" % i for i in range(2100)))
        self.assertEqual((len(screen.lines), history(screen)[0]), (guard.LINES, "r99\r\n"))
        self.assertEqual(screen.text(2100).split("\n")[:2], ["r0", "r1"])
        screen = guard.Screen(20, rows=2, columns=10)
        screen.append(b"".join(b"r%d\r\n" % i for i in range(9)))
        self.assertEqual(screen.text(9), "r6\nr7\nr8")
        self.assertEqual(len(screen.lines), 8)

    def test_ed3_clears_both_histories(self):
        screen = guard.Screen(rows=2, columns=10)
        screen.append(b"a\r\nb\r\nc\r\n\x1b[3J")
        self.assertEqual((history(screen), screen.lines_size, screen.text(5)), ([], 0, ""))

    def test_a_narrower_width_rewraps_lines_and_retires_the_rows_above(self):
        screen = guard.Screen(rows=3, columns=12)
        screen.append(b"abcdefghijklmnopqrstu")
        screen.resize(3, 5)
        self.assertEqual(screen.text(None), "pqrst\nu")  # bottom rows shown, its blank one too
        self.assertEqual((screen.row, screen.column), (1, 1))
        screen.append(b"\r\n\r\n\r\n")
        self.assertEqual(history(screen), ["abcde", "fghij", "klmno", "pqrst", "u\r\n"])

    def test_widening_rejoins_a_wrapped_line(self):
        screen = guard.Screen(rows=3, columns=4)
        screen.append(b"abcdef")
        screen.resize(3, 8)
        self.assertEqual((screen.text(None), screen.column), ("abcdef", 6))
        screen.append(b"\r\n\r\n\r\n")
        self.assertEqual(history(screen), ["abcdef\r\n"])

    def test_a_height_change_keeps_the_width_and_retires_above_the_cursor(self):
        screen = guard.Screen(rows=3, columns=4)
        screen.append(b"abcdef\r\nX")
        screen.resize(2, 4)
        self.assertEqual((screen.text(None), screen.row, history(screen)), ("ef\nX", 1, ["abcd"]))

    def test_rows_below_the_cursor_stay_when_a_narrower_width_overflows(self):
        screen = guard.Screen(rows=5, columns=80)
        screen.append("\r\n".join(letter * 80 for letter in "ABCDE").encode() + b"\x1b[H")
        screen.resize(5, 40)
        self.assertEqual(logical(shown(screen, 5, 40))[:5], [letter * 80 for letter in "ABCDE"])
        self.assertEqual((screen.row, screen.column), (0, 0))

    def test_a_reflow_moves_a_wide_character_past_the_margin_and_keeps_a_pending_wrap(self):
        screen = guard.Screen(rows=3, columns=5)
        screen.append("ab中中\r\n".encode())
        screen.resize(3, 3)
        self.assertEqual((history(screen), screen.row), (["ab"], 2))
        self.assertEqual(logical(shown(screen, 3, 3))[0], "ab中中")
        screen = guard.Screen(rows=2, columns=4)
        screen.append(b"abcd")
        screen.resize(2, 2)
        self.assertEqual((screen.text(None), screen.row, screen.column), ("cd", 0, 2))
        screen.append(b"e")
        self.assertEqual(screen.text(None), "cd\ne")

    def test_the_main_screen_under_the_alternate_one_reflows(self):
        screen = guard.Screen(rows=3, columns=4)
        screen.append(b"abcdef\x1b[?1049hX")
        screen.resize(3, 8)
        self.assertEqual(screen.text(None), "\n  X")
        screen.append(b"\x1b[?1049l")
        self.assertEqual((screen.text(None), screen.column), ("abcdef", 6))

    def test_a_reflow_keeps_written_blanks_as_tmux_does(self):
        """tmux 3.3a measured: written spaces and a mid-row erase keep a row's width; an erase
        from its first column drops it.
        """
        screen = guard.Screen(rows=24, columns=80)
        screen.append(
            b"x" * 80
            + b"\r\x1b[Kel\r\n"
            + b"y" * 80
            + b"\r\x1b[10C\x1b[K\r\n"
            + b"z" * 80
            + b"\r\x1b[2Ktwo\r\n"
            + b" " * 79
            + b"s\r\n> "
        )
        screen.resize(24, 62)
        rows = ["el", "y" * 10, "", "two", "", " " * 17 + "s", ">"]
        self.assertEqual(screen.text(30).split("\n"), rows)

    def test_rows_on_screen_at_a_narrower_width_survive_a_full_repaint(self):
        """Claude Code redraws a resize as home, every row erased, its tail from the top."""
        screen = guard.Screen(rows=6, columns=20)
        screen.append(b"".join(letter * 20 + b"\r\n" for letter in (b"a", b"b", b"c", b"d")))
        screen.append(b"> \r\nfooter\x1b[1A\r\x1b[2C")
        screen.resize(6, 10)
        screen.append(repainted(6, [b"d" * 10, b"d" * 10, b"> ", b"footer"]))
        lines = logical(shown(screen, 6, 10))
        self.assertEqual((lines.count("a" * 20), lines.count("b" * 20)), (1, 1))

    def test_a_narrower_show_after_3000_lines_keeps_the_last_2000_rows_whole(self):
        screen = guard.Screen(rows=24, columns=80)
        lines = [f"line {n:04} " + "x" * 60 for n in range(1, 3001)]
        screen.append("".join(f"{line}\r\n" for line in lines).encode() + b"> ")
        screen.resize(30, 62)
        layout = [part for line in lines for part in (line[:62], line[62:])] + ["> "]
        screen.append(repainted(30, [line.encode() for line in layout[-30:]]))
        self.assertEqual(len(screen.lines), guard.LINES)
        # 2000 rows held lines 978-2977; the reflow retires 17 rows at 62 columns past them
        self.assertEqual(logical(screen)[:2], lines[994:996])
        for found, kept in (("\n".join(logical(screen)), lines[994:]), (screen.text(5000), lines)):
            counted = Counter(re.findall(r"line \d{4}", found))
            self.assertEqual(counted, Counter(line[:9] for line in kept))

    def test_a_resized_show_matches_tmux_on_either_screen(self):
        """tmux 3.3a measured: a pane at 80x24 gets the output, resize-window, then the redraw;
        its rows are the redraw's layout[:kept] + its last rows, the cursor after `status`.
        """
        lines = [f"line {n:04} " + "x" * 60 for n in range(1, 501)]
        rows = [f"row {n:04}" for n in range(1, 11)]

        def layout(columns):
            parts = [line[i : i + columns] for line in lines for i in range(0, len(line), columns)]
            return [*parts, "❯ LINES:10", *rows, "─" * columns, "> ", "─" * columns, "status"]

        names = re.compile(r"line \d{4}|row \d{4}|❯ LINES:10")
        kept = {(30, 62): 988, (30, 80): 485, (24, 62): 994, (20, 80): 493, (20, 62): 995}
        for (height, width), count in kept.items():
            for alternate in (False, True):
                with self.subTest(size=f"{width}x{height}", alternate=alternate):
                    screen = guard.Screen(rows=24, columns=80)
                    output = [*lines, "❯ LINES:10" + " " * 70, *rows]
                    screen.append("".join(f"{line}\r\n" for line in output).encode())
                    screen.append("\r\n".join(layout(80)[-4:]).encode() + b"\x1b[2A\r\x1b[2C")
                    if alternate:
                        screen.append(b"\x1b[?1049h\x1b[Halt screen\r\n> ")
                    screen.resize(height, width)
                    display = shown(screen, height, width)
                    redraw = repainted(height, [row.encode() for row in layout(width)[-height:]])
                    if alternate:
                        redraw = repainted(height, [b"alt screen", b"> "]) + b"\x1b[?1049l" + redraw
                    display.append(redraw)
                    screen.append(redraw)
                    expected = [
                        row.rstrip() for row in layout(width)[:count] + layout(width)[-height:]
                    ]
                    self.assertEqual(text_rows(display), expected)
                    self.assertEqual((display.row, display.column), (height - 1, 6))
                    counted = Counter(names.findall("\n".join(expected)))
                    self.assertEqual(Counter(names.findall(screen.text(5000))), counted)

    def test_a_resize_takes_back_scrolled_rows_and_resizes_a_saved_screen_once(self):
        """tmux 3.3a measured: the visible rows and cursor after each case."""
        lines = [b"line %04d" % n for n in range(1, 101)]
        long = [line + b" " + b"x" * 60 for line in lines]
        footer = b"> \r\n-----\r\nstatus\x1b[2A\r\x1b[2C"
        cases = (  # (rows, columns), output, sizes, output after them, visible rows, cursor
            (
                (24, 80),
                b"\r\n".join(lines) + b"\r\n\x1b[2J\x1b[Hprompt",
                [(30, 80)],
                b"",
                [b"prompt"],
                (0, 6),
            ),
            (
                (24, 62),
                b"\r\n".join(long) + b"\r\n> ",
                [(24, 80)],
                b"",
                [*long[77:], b">"],
                (23, 2),
            ),
            (
                (24, 80),
                b"\r\n".join(lines) + b"\r\n" + footer + b"\x1b[?1049h",
                [(30, 80), (24, 80)],
                b"\x1b[?1049l",
                [*lines[79:], b">", b"-----", b"status"],
                (21, 2),
            ),
        )
        for size, output, sizes, after, visible, cursor in cases:
            with self.subTest(sizes=sizes):
                screen = guard.Screen(rows=size[0], columns=size[1])
                screen.append(output)
                for rows, columns in sizes:
                    screen.resize(rows, columns)
                screen.append(after)
                found = [guard.line_text(row).encode() for row in screen.cells]
                while found and not found[-1]:
                    found.pop()
                self.assertEqual((found, (screen.row, screen.column)), (visible, cursor))

    def test_a_row_emptied_whole_ends_the_line_above_it_in_history_too(self):
        """tmux 3.3a measured (capture-pane -J): only an erase of the whole row unwraps the one above."""
        cut = ["top", "aaaaaaaaaa", "", "r"]
        for tail, lines in (
            (b"\x1b[H\x1b[2K", cut),
            (b"\x1b[H\x1b[K", cut),
            (b"\x1b[H\x1b[9C\x1b[1K", cut),
            (b"\x1b[H\x1b[L", ["top", "aaaaaaaaaa", "", "BBBB", "r"]),
            (b"\x1b[H\x1b[M", ["top", "aaaaaaaaaa", "r"]),
            (b"\x1b[H\x1b[5C\x1b[K", ["top", "aaaaaaaaaaBBBB", "r"]),
            (b"\x1b[H\x1b[1K", ["top", "aaaaaaaaaa BBB", "r"]),
        ):
            with self.subTest(tail=tail):
                screen = guard.Screen(rows=3, columns=10)
                screen.append(b"top\r\n" + b"a" * 10 + b"B" * 4 + b"\r\nr\r\n" + tail)
                found = logical(shown(screen))
                while found and not found[-1]:
                    found.pop()
                self.assertEqual(found, lines)

    def test_a_clear_screen_keeps_none_of_its_rows_and_ends_the_line_above(self):
        """Unlike tmux's scroll-on-clear, the cleared rows never reach history or a display."""
        screen = guard.Screen(rows=3, columns=10)
        screen.append(b"top\r\n" + b"a" * 10 + b"B" * 4 + b"\r\nr\r\n\x1b[2J\x1b[Hprompt")
        self.assertEqual(logical(shown(screen))[:3], ["top", "aaaaaaaaaa", "prompt"])
        self.assertEqual(screen.text(10), "top\naaaaaaaaaa\nprompt")

    def test_a_wrapped_history_row_joins_the_screen_only_where_it_continues(self):
        for output, first in (
            (b"abcdefghij", "abcdefghij"),  # continued
            (b"abcdefgh\x1b[2K\r\n", "abcd"),  # its continuation erased
            ("abc中\r\n\x1b[Hxy".encode(), "abc"),  # the wide character it skipped a column for
        ):
            with self.subTest(output=output):
                screen = guard.Screen(rows=2, columns=4)
                screen.append(output)
                display = shown(screen)
                self.assertEqual(
                    ([guard.line_text(row) for row in display.cells], display.row, display.column),
                    ([guard.line_text(row) for row in screen.cells], screen.row, screen.column),
                )
                self.assertEqual(logical(display)[0], first)

    def test_an_unchanged_width_keeps_rows_and_their_flags(self):
        screen = guard.Screen(rows=3, columns=4)
        screen.append(b"abcdef")
        row = screen.cells[0]
        screen.resize(4, 4)
        self.assertIs(screen.cells[0], row)
        self.assertTrue(row.wrapped)

    def test_an_alternate_screen_resize_retires_main_rows_to_both_histories(self):
        screen = guard.Screen(rows=4, columns=8)
        screen.append(b"a\r\nb\r\nc\r\nd\x1b[?1049h")
        screen.resize(2, 8)
        screen.append(b"\x1b[?1049l")
        self.assertEqual(history(screen), ["a\r\n", "b\r\n"])
        self.assertEqual(screen.text(10), "a\nb\nc\nd")

    def test_a_narrower_width_under_the_alternate_screen_keeps_main_rows_readable(self):
        screen = guard.Screen(rows=4, columns=10)
        screen.append(b"0123456789abc\r\nline 2\r\nline 3\x1b[?1049h\x1b[Halt")
        screen.resize(4, 5)
        self.assertEqual(screen.text(20).split("\n"), ["01234", "56789", "abc", "alt"])
        screen.append(b"\x1b[?1049l")
        rows = ["01234", "56789", "abc", "line", "2", "line", "3"]
        self.assertEqual(screen.text(20).split("\n"), rows)
        self.assertEqual(logical(shown(screen)), ["0123456789abc", "line 2", "line 3"])

    def test_a_narrower_show_keeps_every_line_once_on_either_screen(self):
        lines = [f"line {n:02} " + "x" * (n % 3 * 30 + 1) for n in range(1, 21)]
        for alternate in (False, True):
            with self.subTest(alternate=alternate):
                screen = guard.Screen(rows=8, columns=80)
                screen.append("\r\n".join(lines).encode())
                if alternate:
                    screen.append(b"\x1b[?1049h\x1b[Hfull screen")
                screen.resize(8, 62)
                if alternate:
                    screen.append(b"\x1b[?1049l")
                self.assertEqual(logical(shown(screen)), lines)
                self.assertEqual(screen.text(100).replace("\n", ""), "".join(lines))

    def test_a_rendered_row_spans_its_columns(self):
        plain = guard.PLAIN
        cases = (
            ([("中", plain), ("", plain), ("x", plain)], False, False, "中x\r\n"),
            ([("中", plain), ("x", plain)], False, False, " x\r\n"),
            ([("a", plain), ("", plain), ("b", plain)], False, False, "a b\r\n"),
            ([("a", plain), ("中", plain)], False, False, "a \r\n"),
            ([("a", plain), ("", plain)], True, True, "a"),
            ([("a", plain), ("", plain)], True, False, "a "),
            ([("a", plain), (" ", plain), (" ", plain)], False, False, "a\r\n"),
            ([("a", plain), (" ", plain)], True, False, "a "),
        )
        for cells, wrapped, margin, expected in cases:
            with self.subTest(cells=cells, wrapped=wrapped, margin=margin):
                self.assertEqual(guard.render(cells, wrapped=wrapped, margin=margin), expected)

    def test_a_wrapped_margin_before_a_wide_character_renders_nothing(self):
        screen = guard.Screen(rows=2, columns=4)
        screen.append("abc中\r\n\r\n".encode())
        self.assertEqual(history(screen)[:2], ["abc", "中\r\n"])


class StateTest(Base):
    def modes(self, wire, screen=None):
        screen = screen or guard.Screen(rows=2, columns=8)
        screen.append(wire)
        return screen.modes

    def test_replayed_modes_keep_their_last_value_in_the_order_last_set(self):
        modes = self.modes(b"\x1b[?2004h\x1b[?25l\x1b[?2004l\x1b[?1000;1006;9999h")
        self.assertEqual(
            list(modes.items()),
            [
                ("?25", "\x1b[?25l"),
                ("?2004", "\x1b[?2004l"),
                ("?1000", "\x1b[?1000h"),
                ("?1006", "\x1b[?1006h"),
            ],
        )
        self.assertEqual(
            self.modes(b"\x1b[4h\x1b[20l\x1b[2h\x1b[5 q\x1b=\x1b[>4;2m"),
            {
                "4": "\x1b[4h",
                "20": "\x1b[20l",
                " q": "\x1b[5 q",
                "keypad": "\x1b=",
                ">4": "\x1b[>4;2m",
            },
        )
        self.assertEqual(self.modes(b"\x1b=\x1b>\x1b[>4;2m\x1b[>4n"), {"keypad": "\x1b>"})

    def test_queries_side_effects_and_unlisted_modes_are_never_kept(self):
        for wire in (
            b"\x1b[?2026h",
            b"\x1b[?6h",
            b"\x1b[?3h",
            b"\x1b[?69h",
            b"\x1b[?47h",
            b"\x1b[?1047h",
            b"\x1b[?1048h",
            b"\x1b[?9999h",
            b"\x1b[?2004$p",
            b"\x1b[c",
            b"\x1b[>c",
            b"\x1b[6n",
            b"\x1b[>q",
            b"\x1b[?u",
            b"\x1b[9 q",
            b"\x1b[>7;1m",
            b"\x1b[18t",
            b"\x1b]52;c;eA==\x07",
            b"\x1b]0;title\x07",
            b"\x07",
            "\x9b6n".encode(),
        ):
            with self.subTest(wire=wire):
                screen = guard.Screen(rows=2, columns=8)
                screen.append(wire)
                self.assertEqual((screen.modes, screen.keyboard), ({}, []))

    def test_the_kitty_keyboard_stack(self):
        screen = guard.Screen(rows=2, columns=8)
        screen.append(b"\x1b[>1u\x1b[>3u\x1b[=4;2u")
        self.assertEqual(screen.keyboard, [1, 7])
        screen.append(b"\x1b[=2;3u\x1b[<u")
        self.assertEqual(screen.keyboard, [1])
        screen.append(b"\x1b[<5u\x1b[=2u")
        self.assertEqual(screen.keyboard, [2])
        screen.append(b"\x1b[=9u")
        self.assertEqual(screen.keyboard, [9])

    def test_keyboard_stack_is_per_screen(self):
        screen = guard.Screen(rows=2, columns=8)
        screen.append(b"\x1b[>1u\x1b[?1049h")
        self.assertEqual(screen.keyboard, [])
        screen.append(b"\x1b[>8u")
        screen.resize(3, 8)
        screen.append(b"\x1b[?1049l")
        self.assertEqual(screen.keyboard, [1])

    def test_resets_clear_modes_keyboards_and_pen_but_not_cells(self):
        for reset in (b"\x1bc", b"\x1b[!p"):
            with self.subTest(reset=reset):
                screen = guard.Screen(rows=2, columns=8)
                screen.append(b"\x1b[>1u\x1b[?1049h\x1b[>2u\x1b[?2004h\x1b[31mx" + reset)
                self.assertEqual((screen.modes, screen.keyboard, screen.pen), ({}, [], guard.PLAIN))
                self.assertEqual(screen.text(None), "x")
                screen.append(b"\x1b[?1049l")
                self.assertEqual(screen.keyboard, [])

    def test_state_is_bounded(self):
        screen = guard.Screen(rows=2, columns=8)
        for number in range(0, 70000, 7):
            screen.append(b"\x1b[?%dh\x1b[%dh\x1b[>%d;1m" % (number, number, number))
        screen.append(b"\x1b[>1u" * 50 + b"\x1b[>2u" * 50)
        allowed = set(guard.MODES) | {f">{n}" for n in guard.MODIFY_KEYS}
        self.assertLessEqual(set(screen.modes), allowed)
        self.assertEqual(screen.keyboard, [2] * guard.KEYBOARD_DEPTH)

    def test_reset_restores_every_allowlisted_default(self):
        screen = guard.Screen(rows=2, columns=8)
        screen.append(guard.RESET.encode())
        self.assertEqual(screen.keyboard, [])
        for key in guard.MODES:
            self.assertIn(f"\x1b[{key}", guard.RESET)
        self.assertTrue(guard.RESET.endswith("\x1b[<99u"))


class ReplayTest(Base):
    def test_history_and_screen_keep_their_colors(self):
        screen = guard.Screen(rows=6, columns=30)
        screen.append(b"".join(b"\x1b[31mred-%d\x1b[0m\r\n" % i for i in range(10)))
        screen.append(b"\x1b[42mgreen\x1b[0m\r\n\x1b[36m> \x1b[33m")
        terminal = shown(screen)
        self.assertEqual(history(terminal)[0], "\x1b[0;31mred-0\x1b[0m\r\n")
        self.assertEqual(terminal.text(None), screen.text(None))
        self.assertEqual(terminal.cells, screen.cells)
        self.assertEqual(
            (terminal.row, terminal.column, terminal.pen), (screen.row, screen.column, screen.pen)
        )

    def test_long_lines_rewrap_at_a_narrower_display_without_spinner_repeats(self):
        long = ["a" * 200, "b" * 130, "中" * 70]
        screen = guard.Screen(rows=10, columns=120)
        screen.append("".join(line + "\r\n" for line in long).encode() + b"spin\r\n")
        for frame in range(20):
            screen.append(b"\x1b[1A\r\x1b[2Kspinner-%d\r\n" % frame)
        screen.append(b"".join(b"filler-%d\r\n" % i for i in range(12)))
        screen.resize(10, 50)
        lines = logical(shown(screen, 10, 50))
        self.assertEqual(lines[:4], [*long, "spinner-19"])
        self.assertEqual(sum("spin" in line for line in lines), 1)

    def test_lines_visible_at_a_narrower_attach_rewrap_whole(self):
        line = "".join(chr(ord("a") + i % 26) for i in range(200))
        screen = guard.Screen(rows=10, columns=120)
        screen.append(line.encode() + "\r\n中文中文\r\n> ".encode())
        screen.resize(10, 50)
        first = shown(screen, 10, 50)
        self.assertEqual(first.text(None).splitlines()[:3], [line[100:150], line[150:], "中文中文"])
        self.assertEqual(logical(first)[:1], [line])
        screen.append(b"\r\n" * 12)
        self.assertEqual(logical(shown(screen, 10, 50))[:2], [line, "中文中文"])
        screen.resize(10, 120)
        self.assertEqual(logical(shown(screen, 10, 120))[:2], [line, "中文中文"])

    def test_cursor_pen_and_pending_wrap_after_replay(self):
        for setup in (b"", b"\x1b[?6h\x1b[4h\x1b[?7l"):
            with self.subTest(setup=setup):
                screen = guard.Screen(rows=5, columns=20)
                screen.append(b"out\r\n" * 8 + setup + b"\x1b[36m> \x1b[0m\x1b[33m")
                terminal = shown(screen)
                self.assertEqual((terminal.row, terminal.column), (screen.row, screen.column))
                self.assertEqual(terminal.pen, screen.pen)
                self.assertEqual(effective(terminal.modes), effective(screen.modes))
                wire = "".join(screen.replay())
                self.assertTrue(wire.startswith(guard.RESET))
                self.assertNotIn("\x1b[?6h", wire)
                last_cup = max(m.end() for m in re.finditer(r"\x1b\[\d+;\d+H", wire))
                for sequence in screen.modes.values():
                    self.assertGreaterEqual(wire.rindex(sequence), last_cup)
        for text in ("abcdefghij", "abcdefgh中", "abcdefghié́"):
            with self.subTest(text=text):
                screen = guard.Screen(rows=3, columns=10)
                screen.append(b"x\r\n" * 5 + text.encode())
                terminal = shown(screen)
                for each in (screen, terminal):
                    each.append(b"X")
                self.assertEqual(terminal.text(None), screen.text(None))

    def test_never_replayed_sequences_stay_out_of_the_replay(self):
        for wire, absent in (
            (b"\x1b[6n", "\x1b[6n"),
            (b"\x1b[c", "\x1b[c"),
            (b"\x1b[?2004$p", "$p"),
            (b"\x1b[>q", "\x1b[>q"),
            (b"\x1b[?u", "\x1b[?u"),
            (b"\x1b]52;c;eA==\x07", "52;"),
            (b"\x1b]9;hi\x07", "]9;"),
            (b"\x07", "\x07"),
            (b"\x1b[?2026h", "2026"),
            (b"\x1b[?9999h", "9999"),
            (b"\x1b[4:3$m", "4:3"),
            ("\x9b6n".encode(), "\x9b"),
            ("\x9d52;x\x07".encode(), "\x9d"),
        ):
            with self.subTest(wire=wire):
                screen = guard.Screen(rows=3, columns=20)
                screen.append(b"a\r\n" * 5 + wire + b"z")
                self.assertNotIn(absent, "".join(screen.replay()))

    def test_replayed_modes_and_keyboards_reach_the_display(self):
        screen = guard.Screen(rows=3, columns=20)
        screen.append(b"\x1b[?2004h\x1b[?25l\x1b[>1u\x1b[?1049h\x1b[>3u\x1b[5 q\x1b=alt")
        terminal = shown(screen)
        self.assertEqual(effective(terminal.modes), effective(screen.modes))
        self.assertEqual(terminal.keyboard, [3])
        terminal.append(b"\x1b[?1049l")
        self.assertEqual(terminal.keyboard, [1])

    def test_attach_mid_sequence_continues_the_parse(self):
        for start, rest in (
            (b"ok\x1bPtmux;", b"\x1b\x1b[6n\x1b\\done"),
            (b"ok\x1b[?20", b"04hdone"),
            (b"ok\x1b(", b"B\x1b[mdone"),
            (b"ok\x1b]2;abc", b"10;?\x07done"),
        ):
            with self.subTest(start=start):
                screen = guard.Screen(rows=3, columns=20)
                screen.append(start)
                terminal = shown(screen)
                for each in (screen, terminal):
                    each.append(rest)
                self.assertEqual(terminal.text(None), screen.text(None))
                self.assertEqual(effective(terminal.modes), effective(screen.modes))

    def test_orphaned_wide_half_keeps_rows_aligned(self):
        for wire in ("中\x1b[2Gx\r\nnext", "中文\x1b[1;2H\x1b[P\r\nnext", "ab中文\r\nnext"):
            with self.subTest(wire=wire):
                screen = guard.Screen(rows=4, columns=6)
                screen.append(b"top\r\n" + wire.encode())
                terminal = shown(screen)
                self.assertEqual((terminal.row, terminal.column), (screen.row, screen.column))
                self.assertEqual(terminal.text(None).splitlines()[-1], "next")
        screen = guard.Screen(rows=4, columns=11)
        screen.append("abcdefghij中文\r\nnext".encode())
        screen.resize(4, 10)
        terminal = shown(screen)
        self.assertEqual((terminal.row, terminal.column), (screen.row, screen.column))
        self.assertTrue(all(len(row) == 10 for row in terminal.cells))

    def test_a_wrapped_row_before_an_empty_row_keeps_every_row(self):
        screen = guard.Screen(rows=4, columns=10)
        screen.append(b"top\r\n0123456789ab\r\x1b[K\r\nnext")
        terminal = shown(screen)
        self.assertEqual(terminal.text(None), screen.text(None))
        self.assertEqual((terminal.row, terminal.column), (screen.row, screen.column))

    def test_a_pending_wrap_on_a_cut_wide_character_keeps_the_cursor(self):
        for wire in ("\r\n\r\nabcd中", "\r\n\r\nabc中\x1b[1;1H\x1b[3;4H\x1b[P"):
            with self.subTest(wire=wire):
                screen = guard.Screen(rows=3, columns=12)
                screen.append(wire.encode())
                screen.resize(3, 5)
                screen.column = screen.columns
                terminal = shown(screen)
                self.assertEqual((terminal.row, terminal.column), (screen.row, screen.column))
                for each in (screen, terminal):
                    each.append(b"X")
                self.assertEqual((terminal.row, terminal.column), (screen.row, screen.column))
                self.assertEqual(terminal.text(None).splitlines()[-1], "X")

    def test_autowrap_after_narrowing_continues_the_rewrapped_line(self):
        screen = guard.Screen(rows=3, columns=120)
        screen.append(b"a" * 100)
        screen.resize(3, 50)
        screen.append(b"bc\r\n\n\n\n")
        self.assertEqual(history(screen)[:3], ["a" * 50, "a" * 50, "bc\r\n"])

    def test_the_default_cursor_style_replaces_a_set_one(self):
        screen = guard.Screen(rows=2, columns=8)
        screen.append(b"\x1b[5 q\x1b[ q")
        self.assertEqual(screen.modes, {" q": "\x1b[0 q"})

    def test_an_unfinished_sequence_replays_only_a_safe_prefix(self):
        for wire, tail in (
            ("\x1b[\x9d11;?\x07", ""),
            ("\x1b[\x1b#8", ""),
            ("\x1b[?20", "\x1b[?20"),
            ("\x1b]2;ab", "\x1b]x"),
            ("\x1b]2;ab\x1b", "\x1b]x\x1b"),
            ("\x1b(", "\x1b("),
            ("\x1b", "\x1b"),
        ):
            with self.subTest(wire=wire):
                screen = guard.Screen(rows=2, columns=20)
                screen.append(b"ok" + wire.encode())
                replay = "".join(screen.replay())
                self.assertTrue(replay.endswith(guard.sgr_code(screen.pen) + tail))
                self.assertFalse(any("\x80" <= char <= "\x9f" for char in replay))

    def test_a_split_character_reaches_the_display_whole(self):
        character = "中".encode()
        for held in (1, 2):
            with self.subTest(held=held):
                screen = guard.Screen(rows=3, columns=20)
                screen.append(b"ab" + character[:held])
                terminal = shown(screen)
                rest = character[held:] + b"c\r\nnext"
                screen.append(rest)
                terminal.append(rest)
                self.assertEqual(terminal.text(None), "ab中c\nnext")
                self.assertEqual(terminal.text(None), screen.text(None))
        screen = guard.Screen(rows=3, columns=20)
        screen.append(b"ok\x1b]2;\xe4")
        self.assertTrue(replayed(screen).endswith(b"\x1b]x\xe4"))

    def test_a_replay_shares_the_history_strings(self):
        screen = guard.Screen(rows=2, columns=8)
        screen.append(b"a\r\nb\r\nc\r\n")
        parts = screen.replay()
        self.assertTrue(all(any(part is line for part in parts) for line in history(screen)))


class GuardTest(Base):
    def test_private_csi_queries_do_not_execute_normal_screen_commands(self):
        for query in (b"\x1b[?1;1;0S", b"\x1b[?1T", b"\x1b[?1L", b"\x1b[?1M", b"\x1b[?2J"):
            with self.subTest(query=query):
                screen = guard.Screen(rows=3, columns=8)
                screen.append(b"a\r\nb\r\nc")
                screen.append(query)
                self.assertEqual(screen.text(None), "a\nb\nc")
                self.assertEqual(screen.text(6), "a\nb\nc")

    def test_scroll_up_from_top_region_retains_removed_lines_in_last_lines(self):
        screen = guard.Screen(rows=5, columns=8)
        screen.append(b"top\r\na\r\nb\r\nc\r\nfooter\x1b[1;3r\x1b[S")
        self.assertEqual(screen.text(None), "a\nb\n\nc\nfooter")
        self.assertEqual(screen.text(6), "top\na\nb\n\nc\nfooter")

    def test_alternate_screen_entry_keeps_cursor_and_exit_restores_primary_cursor(self):
        screen = guard.Screen(rows=3, columns=8)
        screen.append(b"main\x1b[2;3H\x1b[?1049hX")
        self.assertEqual(screen.text(None), "\n  X")
        screen.append(b"\x1b[?1049lY")
        self.assertEqual(screen.text(None), "main\n  Y")

    def test_replay_selects_active_buffer_and_restores_primary_on_alternate_exit(self):
        screen = guard.Screen(rows=3, columns=8)
        screen.append(b"main\x1b[2;3H\x1b[?1049h\x1b[Halt\x1b[2;1Hsecond")
        shown = guard.Screen(rows=3, columns=8)
        shown.append(replayed(screen))
        self.assertIn(b"\x1b[?1049h", replayed(screen))
        self.assertEqual(shown.text(None), "alt\nsecond")
        shown.append(b"!\x1b[?1049lX")
        self.assertEqual(shown.text(None), "main\n  X")

    def test_inline_replay_leaves_alternate_screen_and_preserves_region_on_more_output(self):
        screen = guard.Screen(rows=5, columns=8)
        screen.append(b"top\r\na\r\nb\r\nc\r\nfooter\x1b[2;4r\x1b[4;1H")
        shown = guard.Screen(rows=5, columns=8)
        shown.append(b"\x1b[?1049hwrong\x1b[1;2r")
        shown.append(replayed(screen))
        self.assertIn(b"\x1b[?1049l", replayed(screen))
        self.assertEqual(shown.text(None), "top\na\nb\nc\nfooter")
        shown.append(b"\r\nnew")
        self.assertEqual(shown.text(None), "top\nb\nc\nnew\nfooter")
        shown.append(b"\x1b[?1049hignored\x1b[?1049l")
        self.assertEqual(shown.text(None), "top\nb\nc\nnew\nfooter")

    def test_replay_preserves_pending_wrap_for_narrow_and_wide_text(self):
        for text in ("abcd", "ab中", "abcé́"):
            with self.subTest(text=text):
                screen = guard.Screen(rows=3, columns=4)
                screen.append(text.encode())
                shown = guard.Screen(rows=3, columns=4)
                shown.append(replayed(screen))
                shown.append(b"X")
                self.assertEqual(shown.text(None), text + "\nX")

    def test_replay_puts_history_above_the_screen(self):
        screen = guard.Screen(rows=2, columns=8)
        screen.append(b"old\r\nmain\r\nlast")
        shown = guard.Screen(rows=2, columns=8)
        shown.append(replayed(screen))
        self.assertEqual(shown.text(4), "old\nmain\nlast")

    def test_reconnecting_display_gets_the_active_alternate_mode(self):
        runtime = self.runtime(terminal=True)
        runtime.screen.append(b"\x1b[?1049halt")
        server, peer = mock.Mock(), mock.Mock()
        server.accept.return_value = peer, ""
        peer.send.side_effect = len
        runtime.take_display(server)
        runtime.display_frame(peer, b"w", SIZED[5:])
        runtime.write_display(peer)
        self.assertIn(b"\x1b[?1049h", peer.send.call_args.args[0])

    def test_scroll_region_linefeed_index_nextline_and_wrap_preserve_footer(self):
        for ending in (b"\r\n", b"\r\x1bD", b"\x1bE", b"\x1b[4;12HX"):
            with self.subTest(ending=ending):
                screen = guard.Screen(rows=5, columns=12)
                screen.append(b"top\r\na\r\nb\r\nc\r\nfooter")
                screen.append(b"\x1b[2;4r\x1b[4;1H" + ending + b"new")
                expected = (
                    "top\nb\nc          X\nnew\nfooter"
                    if ending.endswith(b"X")
                    else "top\nb\nc\nnew\nfooter"
                )
                self.assertEqual(screen.text(None), expected)
                self.assertEqual(screen.text(8), expected)

    def test_reverse_index_scrolls_only_at_region_top_without_history(self):
        screen = guard.Screen(rows=5, columns=8)
        screen.append(b"top\r\na\r\nb\r\nc\r\nfooter\x1b[2;4r\x1b[2;1H\x1bMnew")
        self.assertEqual(screen.text(8), "top\nnew\na\nb\nfooter")
        screen.append(b"\x1b[5;1H\x1bMX")
        self.assertEqual(screen.text(None), "top\nnew\na\nX\nfooter")

    def test_codex_inline_reverse_index_then_linefeed_preserves_last_lines(self):
        screen = guard.Screen(rows=4, columns=8)
        screen.append(b"old\r\nrecent\r\nprompt\r\nfooter")
        screen.append(b"\x1b[1;2r\x1b[1;1H\x1bM\rfirst\r\n\r\nsecond")
        self.assertEqual(screen.text(None), "old\nsecond\nprompt\nfooter")
        self.assertEqual(screen.text(6), "first\nold\nsecond\nprompt\nfooter")

    def test_scroll_region_defaults_invalid_bounds_and_split_sequences(self):
        screen = guard.Screen(rows=4, columns=8)
        screen.append(b"a\r\nb\r\nc\r\nfooter\x1b[1;3r")
        for invalid in (b"\x1b[3;2r", b"\x1b[0;9r", b"\x1b[2;2r", b"\x1b[?1;2r"):
            screen.append(b"\x1b[2;2H" + invalid + b"X")
            self.assertEqual(screen.text(None), "a\nbX\nc\nfooter")
        for byte in b"\x1b[0;0r":
            screen.append(bytes([byte]))
        screen.append(b"Z\x1b[4;1H\r\nend")
        self.assertEqual(screen.text(None), "bX\nc\nfooter\nend")
        self.assertEqual(screen.text(5), "Z\nbX\nc\nfooter\nend")
        for reset in (b"\x1b[r", b"\x1b[;r", b"\x1b[0r"):
            screen.append(reset + b"Q")
            self.assertTrue(screen.text(None).startswith("QX"))

    def test_scroll_up_down_insert_delete_lines_clip_to_region(self):
        cases = (
            (b"\x1b[S", "top\nb\nc\n\nfooter"),
            (b"\x1b[T", "top\n\na\nb\nfooter"),
            (b"\x1b[3;1H\x1b[L", "top\na\n\nb\nfooter"),
            (b"\x1b[3;1H\x1b[M", "top\na\nc\n\nfooter"),
            (b"\x1b[99S", "top\n\n\n\nfooter"),
            (b"\x1b[99T", "top\n\n\n\nfooter"),
            (b"\x1b[3;1H\x1b[99L", "top\na\n\n\nfooter"),
            (b"\x1b[3;1H\x1b[99M", "top\na\n\n\nfooter"),
            (b"\x1b[5;1H\x1b[L\x1b[M\n", "top\na\nb\nc\nfooter"),
        )
        for wire, expected in cases:
            with self.subTest(wire=wire):
                screen = guard.Screen(rows=5, columns=8)
                screen.append(b"top\r\na\r\nb\r\nc\r\nfooter\x1b[2;4r" + wire)
                self.assertEqual(screen.text(8), expected)

    def test_alternate_screen_scrolling_does_not_pollute_primary_history(self):
        screen = guard.Screen(rows=2, columns=8)
        screen.append(b"old\r\nmain\r\nlast\x1b[?1049halt\r\none\r\ntwo\x1b[S")
        screen.append(b"\x1b[?1049l")
        self.assertEqual(screen.text(4), "old\nmain\nlast")

    def test_resize_resets_scroll_region(self):
        screen = guard.Screen(rows=4, columns=8)
        screen.append(b"a\r\nb\r\nc\r\nd\x1b[1;2r")
        screen.resize(5, 8)
        screen.append(b"\x1b[5;1Hlast\r\nnext")
        self.assertEqual(screen.text(6), "a\nb\nc\nd\nlast\nnext")

    def test_wide_character_at_right_margin_and_combining_mark_wrap_safely(self):
        screen = guard.Screen()
        screen.append(("a" * 79 + "中\u0301").encode())
        self.assertEqual(screen.text(None), "a" * 79 + "\n中\u0301")
        self.assertTrue(all(len(row) == 80 for row in screen.cells))

    def test_size_parses_columns_x_rows_into_rows_and_columns(self):
        self.assertEqual(guard.size("100x30"), (30, 100))
        self.assertEqual(guard.size("65535x1"), (1, 65535))
        for value in ("0x24", "80x0", "-80x24", "80x-24", "80.5x24", "80", "axb", "80x24x1"):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                guard.size(value)
        with self.assertRaises(argparse.ArgumentTypeError):
            guard.size("65536x24")

    def test_size_defaults_to_80x24_and_parses_the_given_one(self):
        command = ["--hook-socket", self.home + "/hook", "--", "true"]
        self.assertEqual(guard.arguments().parse_args(command).size, (24, 80))
        self.assertEqual(
            guard.arguments().parse_args(["--size", "100x30", *command]).size, (30, 100)
        )

    def test_an_invalid_size_is_a_usage_error(self):
        with (
            mock.patch.object(sys, "stderr", io.StringIO()) as stderr,
            self.assertRaises(SystemExit) as raised,
        ):
            guard.main(["--size", "0x24", "--hook-socket", self.home + "/hook", "--", "true"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--size", stderr.getvalue())

    def test_the_pty_and_screen_start_at_the_given_size(self):
        runtime = self.runtime(terminal=True, size=(30, 100))
        self.assertEqual((runtime.screen.rows, runtime.screen.columns), (30, 100))
        with spawned() as (ioctl, _, _):
            runtime.start()
        sized = [c for c in ioctl.call_args_list if c.args[1] == termios.TIOCSWINSZ]
        self.assertEqual([struct.unpack("HHHH", c.args[2]) for c in sized], [(30, 100, 0, 0)])

    def test_pending_uninspectable_child_has_a_bounded_close_deadline(self):
        runtime = self.runtime()
        runtime.proc = mock.Mock(pid=10, returncode=0)
        runtime.closing = 0
        with (
            mock.patch.object(os, "listdir", return_value=[]),
            mock.patch.object(os, "waitpid", return_value=(0, 0)),
            mock.patch.object(guard.time, "monotonic", return_value=10),
            self.assertRaisesRegex(OSError, "exit unconfirmed"),
        ):
            runtime.tick()

    def test_detach_ready_during_output_cannot_end_worker(self):
        runtime = self.runtime(terminal=True)
        peer = mock.Mock()
        peer.send.return_value = 0
        peer.recv.return_value = b""
        runtime.peers[peer] = ("display", guard.Decoder())
        proc = mock.Mock(returncode=0, pid=100)
        captured = []
        with (
            spawned(proc=proc) as (_, _, sockets),
            mock.patch.object(os, "waitpid", side_effect=ChildProcessError),
            mock.patch.object(
                guard.select, "select", side_effect=[([20, peer], [], []), ([20], [], [])]
            ),
            mock.patch.object(os, "read", side_effect=[b"prompt", b""]),
            mock.patch.object(
                os, "write", side_effect=lambda _fd, data: captured.append(data) or len(data)
            ),
        ):
            sockets.return_value.accept.side_effect = BlockingIOError
            self.assertEqual(runtime.run(), 0)
        self.assertEqual(
            [kind for kind, _ in guard.Decoder().feed(b"".join(captured))], [b"s", b"x"]
        )

    def test_new_display_receives_existing_idle_screen(self):
        runtime = self.runtime(terminal=True)
        runtime.args.display_socket = self.home + "/display"
        hook_server, display_server, peer = mock.Mock(), mock.Mock(), mock.Mock()
        hook_server.accept.side_effect = BlockingIOError
        display_server.accept.return_value = (peer, "")
        peer.send.side_effect = len
        peer.recv.return_value = SIZED
        proc = mock.Mock(returncode=0, pid=100)
        ready = [[20], [display_server], [peer], [20]]
        with (
            spawned(sockets=[hook_server, display_server], proc=proc),
            mock.patch.object(os, "waitpid", side_effect=ChildProcessError),
            mock.patch.object(
                guard.select,
                "select",
                side_effect=lambda _r, writers, _e, _t: (
                    ready.pop(0) if ready else [],
                    writers,
                    [],
                ),
            ),
            mock.patch.object(os, "read", side_effect=[b"idle prompt", b""]),
            mock.patch.object(os, "write", side_effect=lambda _fd, data: len(data)),
        ):
            self.assertEqual(runtime.run(), 0)
        self.assertIn(b"idle prompt", peer.send.call_args.args[0])

    def test_screen_erased_dialog_does_not_survive_in_visible_text(self):
        screen = guard.Screen(rows=3, columns=20)
        screen.append(b"permission question\x1b[2J\x1b[Haccepted")
        self.assertEqual(screen.text(None), "accepted")
        self.assertNotIn("permission", replayed(screen).decode())
        screen.append(b"\r\x1b[2Kdone")
        self.assertEqual(screen.text(None), "done")

    def test_screen_cursor_overwrite_insert_delete_and_restore(self):
        screen = guard.Screen(rows=3, columns=8)
        screen.append(b"abcd\x1b[1;2H\x1b[P\x1b[2@X")
        self.assertEqual(screen.text(None), "aX cd")
        screen.append(b"\x1b[s\x1b[3;1Hz\x1b[uY")
        self.assertEqual(screen.text(None), "aXYcd\n\nz")
        screen.append(b"\x1b[1A\x1b[1B\x1b[1C\x1b[1D\x1b[2d\x1b[3GQ")
        self.assertEqual(screen.text(None), "aXYcd\n  Q\nz")
        screen.append(b"\x1b[1J")
        self.assertEqual(screen.text(None), "\n\nz")

    def test_screen_scrollback_is_separate_and_alternate_screen_restores(self):
        screen = guard.Screen(rows=2, columns=8)
        screen.append(b"a\r\nb\r\nc")
        self.assertEqual(screen.text(None), "b\nc")
        self.assertEqual(screen.text(3), "a\nb\nc")
        screen.append(b"\x1b[?1049halt\x1b[?1049l")
        self.assertEqual(screen.text(None), "b\nc")
        screen.append(b"\x1b[3J")
        self.assertEqual(screen.text(3), "")

    def test_screen_split_unicode_osc_and_character_sets(self):
        screen = guard.Screen(rows=2, columns=8)
        wire = "\x1b]0;title\x07\x1b(B中é\rA\bB\tQ".encode()
        for byte in wire:
            screen.append(bytes([byte]))
        self.assertNotIn("title", screen.text(None))
        self.assertNotIn("\x1b", screen.text(None))
        self.assertTrue(screen.text(None).startswith("B"))
        self.assertIn("Q", screen.text(None))

    def test_screen_swallows_every_string_sequence_however_long(self):
        """The client's own kitty-graphics query (APC) once showed as prompt text."""
        screen = guard.Screen(rows=2, columns=40)
        screen.append(b"> \x1b_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\typed")
        self.assertEqual(screen.text(None), "> typed")
        for start, end in ((b"\x1bP", b"\x1b\\"), (b"\x1b^", b"\x1b\\"), (b"\x1bX", b"\x07")):
            with self.subTest(start=start):
                screen = guard.Screen(rows=2, columns=40)
                screen.append(start + b"+q544e" + end + b"ok")
                self.assertEqual(screen.text(None), "ok")
        screen = guard.Screen(rows=2, columns=40)
        for part in (b"\x1b]8;;https://example.com/", b"x" * 1000, b"\x1b", b"\\link"):
            screen.append(part)
        self.assertEqual(screen.text(None), "link")
        self.assertLess(len(screen.escape), 4)

    def test_live_client_adopted_zombie_is_reaped_and_direct_exit_code_kept(self):
        runtime = self.runtime()
        runtime.proc = mock.Mock(pid=10, returncode=None)
        with mock.patch.object(os, "waitpid", side_effect=[(12, 0), (0, 0)]) as waited:
            runtime.reap()
        self.assertEqual(waited.call_count, 2)
        self.assertIsNone(runtime.proc.returncode)
        with mock.patch.object(os, "waitpid", side_effect=[(10, 7 << 8), ChildProcessError]):
            runtime.reap()
        self.assertEqual(runtime.proc.returncode, 7)

    def test_uninspectable_tracked_child_stays_alive_as_itself(self):
        with (
            mock.patch.object(os, "listdir", return_value=["12"]),
            mock.patch.object(Path, "read_text", side_effect=PermissionError),
        ):
            self.assertEqual(guard.processes(), {})
            self.assertEqual(guard.processes({12: "original"}), {12: (0, "original", False)})

    def test_setuid_exec_in_the_tree_neither_fails_the_guard_nor_escapes_its_close(self):
        """A tracked child execs a setuid program; the kernel then refuses its info (EPERM)."""
        runtime = self.runtime()
        runtime.proc = mock.Mock(pid=20, returncode=None)
        setuid, gone = set(), set()

        def info(pid, _kind, _arg, data, _size):
            if pid in setuid:
                return 0
            struct.pack_into("=I", data, 4, 2)
            struct.pack_into("=I", data, 16, {1: 0, 20: os.getpid(), 21: 20}[pid])
            struct.pack_into("=QQ", data, 120, 1, pid)
            return 136

        def listing(_kind, _arg, slots, _size):
            live = [pid for pid in (1, 20, 21) if pid not in gone]
            if slots is None:
                return 4 * len(live)
            for slot, pid in enumerate(live):
                slots[slot] = pid
            return 4 * len(live)

        library = mock.Mock()
        library.proc_pidinfo.side_effect = info
        library.proc_listpids.side_effect = listing
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.object(guard.ctypes, "CDLL", return_value=library),
            mock.patch.object(guard.ctypes, "get_errno", return_value=errno.EPERM),
            mock.patch.object(os, "waitpid", return_value=(0, 0)),
            mock.patch.object(guard.time, "monotonic", return_value=5.0),
            mock.patch.object(os, "kill") as killed,
        ):
            self.assertFalse(runtime.tick())
            self.assertEqual(runtime.known, {20: "1:20", 21: "1:21"})
            setuid.add(20)
            self.assertFalse(runtime.tick())
            self.assertEqual(runtime.known, {20: "1:20", 21: "1:21"}, "child and grandchild kept")
            runtime.closing = 5.0
            self.assertFalse(runtime.tick(), "an unreadable child is not confirmed dead")
            killed.assert_any_call(20, signal.SIGHUP)
            killed.assert_any_call(21, signal.SIGHUP)
            gone.update((20, 21))
            runtime.tick()
            self.assertEqual(runtime.known, {})

    def test_unreadable_tracked_process_is_still_signalled(self):
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.object(guard.ctypes, "CDLL") as library,
            mock.patch.object(guard.ctypes, "get_errno", return_value=errno.EPERM),
            mock.patch.object(os, "kill", side_effect=[None, PermissionError]) as killed,
        ):
            library.return_value.proc_pidinfo.return_value = 0
            guard.signal_process(9, "token", signal.SIGTERM)
            guard.signal_process(9, "token", signal.SIGKILL)
        self.assertEqual(
            killed.call_args_list,
            [mock.call(9, signal.SIGTERM), mock.call(9, signal.SIGKILL)],
        )
        with (
            mock.patch.object(os, "pidfd_open", return_value=7),
            mock.patch.object(os, "close") as closed,
            mock.patch.object(Path, "read_text", side_effect=PermissionError),
            mock.patch.object(signal, "pidfd_send_signal") as sent,
        ):
            guard.signal_process(9, "token", signal.SIGTERM)
        sent.assert_called_once_with(7, signal.SIGTERM)
        closed.assert_called_once_with(7)

    def test_late_adoption_after_snapshot_prevents_false_tree_exit(self):
        runtime = self.runtime()
        runtime.proc = mock.Mock(pid=10, returncode=0)
        with (
            mock.patch.object(os, "listdir", return_value=[]),
            mock.patch.object(os, "waitpid", return_value=(0, 0)),
        ):
            self.assertFalse(runtime.tick())

    def attached(self, *, terminal, ready, sizes=(), peers=None):
        """guard.main --attach: (what it sent the guard, what it wrote out, restore, raw) with
        stdin, the SIGWINCH pipe (30) and peers (by name, connected in order) read in ready's order.
        """
        if peers is None:
            peer = mock.Mock()
            peer.recv.side_effect = [b"terminal output", b""]
            peers = {"peer": peer}
        output = io.BytesIO()
        reads = {0: b"typed", 30: b"\x1c"}
        sizes = iter(sizes)

        def size(fd):
            if fd != 0:
                raise OSError(errno.ENOTTY, "not a terminal")
            return next(sizes)

        with (
            mock.patch.object(guard.socket, "socket", side_effect=list(peers.values())),
            mock.patch.object(os, "isatty", return_value=terminal),
            mock.patch.object(termios, "tcgetattr", return_value=["saved"]),
            mock.patch.object(termios, "tcsetattr") as restore,
            mock.patch.object(tty, "setraw") as raw,
            mock.patch.object(os, "pipe", return_value=(30, 31)),
            mock.patch.object(os, "set_blocking"),
            mock.patch.object(os, "close"),
            mock.patch.object(signal, "signal", return_value=signal.SIG_DFL) as handlers,
            mock.patch.object(signal, "set_wakeup_fd", return_value=-1) as wakeup,
            mock.patch.object(os, "get_terminal_size", side_effect=size),
            mock.patch.object(
                guard.select,
                "select",
                side_effect=[([peers.get(fd, fd)], [], []) for fd in ready],
            ),
            mock.patch.object(os, "read", side_effect=lambda fd, _size: reads[fd]),
            mock.patch.object(sys, "stdout", buffer=output),
        ):
            self.assertEqual(guard.main(["--attach", self.home + "/display"]), 0)
        self.assertEqual(wakeup.call_args_list, [mock.call(31), mock.call(-1)])
        self.assertEqual(handlers.call_args_list[-1], mock.call(signal.SIGWINCH, signal.SIG_DFL))
        sent = {}
        for name, peer in peers.items():
            peer.close.assert_called_once()
            wire = b"".join(c.args[0] for c in peer.sendall.call_args_list)
            sent[name] = guard.Decoder().feed(wire)
        return sent if len(peers) > 1 else sent["peer"], output.getvalue(), restore, raw

    def test_display_attach_sends_its_size_typing_and_each_resize(self):
        sent, output, restore, raw = self.attached(
            terminal=True,
            ready=[0, 30, "peer", "peer"],
            sizes=[os.terminal_size((33, 19)), os.terminal_size((80, 24))],
        )
        self.assertEqual(
            sent,
            [
                (b"w", b'{"rows":19,"columns":33}'),
                (b"i", b"typed"),
                (b"w", b'{"rows":24,"columns":80}'),
            ],
        )
        self.assertEqual(output, b"terminal output")
        raw.assert_called_once_with(0, termios.TCSANOW)  # keeps what was typed before it
        restore.assert_called_once_with(0, termios.TCSADRAIN, ["saved"])

    def test_display_attach_to_a_guard_before_replay_shows_a_second_connection(self):
        """That guard paints its screen at its own size on connect; a connection made after it
        took the display's size gets it at that size. The first stays open: its close would size
        the PTY back.
        """
        calls, old, shown = mock.Mock(), mock.Mock(), mock.Mock()
        calls.attach_mock(old, "old")
        calls.attach_mock(shown, "shown")
        old.recv.side_effect = [
            b"\x1b[?1049l\x1b[r\x1b[2J\x1b[1;1Hat its own size",
            b"repaint",
            b"",
        ]
        shown.recv.side_effect = [b"terminal output", b" to its end", b""]
        sent, output, _, _ = self.attached(
            terminal=True,
            ready=["old", "shown", 0, "old", 30, "old", "shown", "shown"],
            sizes=[os.terminal_size((33, 19))] * 2 + [os.terminal_size((80, 24))],
            peers={"old": old, "shown": shown},
        )
        sized, resized = (b"w", b'{"rows":19,"columns":33}'), (b"w", b'{"rows":24,"columns":80}')
        self.assertEqual(sent, {"old": [sized], "shown": [sized, (b"i", b"typed"), resized]})
        self.assertEqual(output, b"terminal output to its end")
        order = [name for name, _, _ in calls.mock_calls]
        self.assertLess(order.index("old.sendall"), order.index("shown.connect"))

    def test_display_attach_without_a_terminal_sends_no_size(self):
        sent, output, restore, raw = self.attached(terminal=False, ready=[0, 30, "peer", "peer"])
        self.assertEqual((sent, output), ([(b"i", b"typed")], b"terminal output"))
        raw.assert_not_called()
        restore.assert_not_called()

    def test_a_missing_display_socket_is_one_line_not_a_traceback(self):
        peer = mock.Mock()
        peer.connect.side_effect = FileNotFoundError(errno.ENOENT, "No such file or directory")
        err = io.StringIO()
        with (
            mock.patch.object(guard.socket, "socket", return_value=peer),
            mock.patch.object(sys, "stderr", err),
        ):
            self.assertEqual(guard.main(["--attach", self.home + "/display"]), 1)
        self.assertEqual(
            err.getvalue(), f"guard: display {self.home}/display: No such file or directory\n"
        )
        peer.close.assert_called_once()

    def test_a_client_dead_before_any_display_lingers_for_its_first_one(self):
        """A --display-grace terminal guard waits DISPLAY_GRACE s after the exit for a display."""
        runtime = self.runtime(terminal=True, display_grace=True)
        runtime.exit_at = 100.0
        self.assertFalse(runtime.lingers(100.5))  # headless: no PTY
        runtime.master = 20
        self.assertTrue(runtime.lingers(100.5))
        runtime.args.display_grace = False
        self.assertFalse(runtime.lingers(100.5))  # no display starts with it
        runtime.args.display_grace = True
        self.assertFalse(runtime.lingers(100.0 + guard.DISPLAY_GRACE))
        server, peer = mock.Mock(), mock.Mock()
        server.accept.side_effect = BlockingIOError
        runtime.take_display(server)
        self.assertTrue(runtime.lingers(100.5))
        runtime.screen.append(b"claude: error: unrecognized arguments: --bogus")
        server.accept.side_effect, server.accept.return_value = None, (peer, "")
        peer.send.side_effect = len
        runtime.take_display(server)
        runtime.display_frame(peer, b"w", SIZED[5:])
        runtime.write_display(peer)
        self.assertIn(b"unrecognized arguments", peer.send.call_args.args[0])
        self.assertFalse(runtime.lingers(100.5))

    def test_a_close_with_no_display_ever_connected_skips_the_grace(self):
        """Explicit close skips display grace on every Host."""
        self.assertEqual(self.closed_without_display(display_grace=False), 0)
        self.assertEqual(self.closed_without_display(display_grace=True), 0)

    def closed_without_display(self, *, display_grace):
        """A terminal guard told to close before any display connected, the clock frozen."""
        runtime = self.runtime(terminal=True, display_grace=display_grace)
        runtime.args.display_socket = self.home + "/display"
        hook_server, display_server = mock.Mock(), mock.Mock()
        hook_server.accept.side_effect = BlockingIOError
        display_server.accept.side_effect = BlockingIOError
        proc = mock.Mock(returncode=None, pid=100)
        with (
            spawned(sockets=[hook_server, display_server], proc=proc),
            mock.patch.object(os, "waitpid", side_effect=ChildProcessError),
            mock.patch.object(guard.select, "select", side_effect=[([0], [], []), ([20], [], [])]),
            mock.patch.object(os, "read", side_effect=[guard.frame(b"c", b"{}"), b""]),
            mock.patch.object(os, "write", side_effect=lambda _fd, data: len(data)),
            mock.patch.object(guard.time, "monotonic", return_value=100.0),
            mock.patch.object(
                guard.time, "sleep", side_effect=AssertionError("lingered for a display")
            ),
        ):
            proc.poll.side_effect = lambda: setattr(proc, "returncode", 0)
            return runtime.run()

    def test_macos_kernel_process_identity_and_enumeration(self):
        library = mock.Mock()

        def info(_pid, _kind, _arg, data, _size):
            struct.pack_into("=I", data, 4, 2)
            struct.pack_into("=I", data, 16, 5)
            struct.pack_into("=QQ", data, 120, 123, 456)
            return 136

        def listing(_kind, _arg, slots, _size):
            if slots is None:
                return 4
            slots[0] = 9
            return 4

        library.proc_pidinfo.side_effect = info
        library.proc_listpids.side_effect = listing
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.object(guard.ctypes, "CDLL", return_value=library),
            mock.patch.object(os, "kill") as killed,
        ):
            self.assertEqual(guard.process_info(9), (5, "123:456", False))
            self.assertEqual(guard.processes(), {9: (5, "123:456", False)})
            guard.signal_process(9, "123:456", signal.SIGKILL)
            killed.assert_called_once_with(9, signal.SIGKILL)
            guard.subreaper()
        library.proc_pidinfo.side_effect = None
        library.proc_pidinfo.return_value = 0
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.object(guard.ctypes, "CDLL", return_value=library),
            mock.patch.object(guard.ctypes, "get_errno", return_value=errno.ESRCH),
        ):
            self.assertIsNone(guard.process_info(9))

    def test_missing_linux_process_and_unreadable_mac_inventory(self):
        with mock.patch.object(Path, "read_text", side_effect=FileNotFoundError):
            self.assertIsNone(guard.process_info(9))
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.object(guard.ctypes, "CDLL") as library,
        ):
            library.return_value.proc_listpids.return_value = 0
            with self.assertRaises(OSError):
                guard.processes()
            library.return_value.proc_pidinfo.return_value = 0
            with (
                mock.patch.object(guard.ctypes, "get_errno", return_value=errno.EPERM),
                self.assertRaises(PermissionError),
            ):
                guard.process_info(9)

    def test_child_clears_signal_mask_and_claims_controlling_terminal(self):
        with (
            mock.patch.object(signal, "pthread_sigmask") as mask,
            mock.patch.object(guard.fcntl, "ioctl") as ioctl,
        ):
            guard.child_setup(9)
        mask.assert_called_once_with(signal.SIG_SETMASK, ())
        ioctl.assert_called_once_with(9, termios.TIOCSCTTY, 0)

    def test_guard_control_output_has_a_hard_bound(self):
        runtime = self.runtime()
        with self.assertRaises(ValueError):
            runtime.emit(b"x" * (guard.BUFFER_MAX + 1))
        self.assertFalse(runtime.output)

    def test_fragmented_frames(self):
        decoder = guard.Decoder()
        wire = guard.frame(b"i", b"hello") + guard.frame(b"c", b"{}")
        got = []
        for byte in wire:
            got.extend(decoder.feed(bytes([byte])))
        self.assertEqual(got, [(b"i", b"hello"), (b"c", b"{}")])

    def test_frame_limit_before_payload(self):
        with self.assertRaises(ValueError):
            guard.Decoder().feed(b"i" + (guard.FRAME_MAX + 1).to_bytes(4, "big"))

    def test_hook_validation_and_stable_id(self):
        request = {"label": "done", "payload": {"sid": "original"}, "delivery_id": "a" * 32}
        self.assertEqual(guard.hook_message(json.dumps(request).encode()), request)
        for change in ({"delivery_id": "bad"}, {"payload": []}, {"label": ""}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                guard.hook_message(json.dumps({**request, **change}).encode())

    def test_tree_includes_detached_and_adopted_children(self):
        rows = {
            10: (1, "root", False),
            11: (10, "child", False),
            12: (11, "setsid", False),
            13: (99, "adopted", False),
            14: (1, "other", False),
        }
        self.assertEqual(
            guard.descendants(rows, {10: "root"}, 99),
            {10: "root", 11: "child", 12: "setsid", 13: "adopted"},
        )

    def test_pid_reuse_is_not_a_target(self):
        self.assertEqual(guard.descendants({10: (1, "new", False)}, {10: "old"}, 99), {})

    def test_escalation(self):
        self.assertEqual(
            [guard.close_signal(t) for t in (0, 0.49, 0.5, 1.49, 1.5, 9)],
            [
                signal.SIGHUP,
                signal.SIGHUP,
                signal.SIGTERM,
                signal.SIGTERM,
                signal.SIGKILL,
                signal.SIGKILL,
            ],
        )

    def test_screen_bound_and_escape_sequences(self):
        screen = guard.Screen(32)
        screen.append(b"old\n\x1b[31mhello\x1b[0m\r\nworld")
        self.assertEqual(screen.text(1), "world")
        self.assertNotIn("\x1b", screen.text(None))
        screen.append(b"x" * 100)
        self.assertLessEqual(len(screen.text(None)), 32)

    def test_subreaper_failure_refuses_start(self):
        with (
            mock.patch.object(guard.sys, "platform", "linux"),
            mock.patch.object(guard.ctypes, "CDLL") as lib,
        ):
            lib.return_value.prctl.return_value = -1
            with self.assertRaises(OSError):
                guard.subreaper()

    def test_linux_stat_comm_can_contain_parentheses(self):
        fields = ["S", "8", "9", "9", *("0" for _ in range(15)), "123", "0"]
        self.assertEqual(guard.parse_stat("9 (a (b)) " + " ".join(fields)), (8, "123", False))

    def test_a_hook_while_closing_is_acked_once_its_whole_frame_is_written(self):
        runtime = self.runtime()
        runtime.close("test")  # stdin no longer read: no k to wait for
        peer = mock.Mock()
        runtime.peers[peer] = ("ack", bytearray())
        runtime.emit(b"hello", peer, "a" * 32)
        with mock.patch.object(os, "write", side_effect=[2, 3]):
            runtime.flush()
            peer.sendall.assert_not_called()
            runtime.flush()
        self.assertEqual(runtime.output_size, 0)
        self.assertEqual(
            json.loads(peer.sendall.call_args.args[0]), {"ok": True, "delivery_id": "a" * 32}
        )
        peer.close.assert_called_once()

    def test_a_hook_is_acked_only_once_its_harness_took_it(self):
        runtime = self.runtime()
        peers = []
        for delivery in ("a" * 32, "b" * 32):
            peer = mock.Mock()
            value = {"label": "Stop", "payload": {}, "delivery_id": delivery}
            peer.recv.return_value = json.dumps(value).encode() + b"\n"
            runtime.peers[peer] = ("hook", bytearray())
            runtime.peer_read(peer)
            peers.append(peer)
        with mock.patch.object(os, "write", side_effect=lambda _fd, wire: len(wire)):
            runtime.flush()
        self.assertFalse(runtime.output)
        for peer in peers:
            peer.sendall.assert_not_called()
        runtime.command(b"k", b"{}")
        self.assertEqual(
            json.loads(peers[0].sendall.call_args.args[0]), {"ok": True, "delivery_id": "a" * 32}
        )
        peers[0].close.assert_called_once()
        peers[1].sendall.assert_not_called()
        runtime.command(b"k", b"{}")
        self.assertEqual(
            json.loads(peers[1].sendall.call_args.args[0]), {"ok": True, "delivery_id": "b" * 32}
        )
        runtime.command(b"k", b"{}")  # none left: ignored
        with self.assertRaises(ValueError):
            runtime.command(b"k", b"[]")

    def test_closing_acks_every_hook_still_waiting_for_its_take(self):
        runtime = self.runtime()
        peer = mock.Mock()
        runtime.peers[peer] = ("ack", bytearray())
        runtime.taken.append((peer, "a" * 32))
        runtime.close("test")
        self.assertEqual(
            json.loads(peer.sendall.call_args.args[0]), {"ok": True, "delivery_id": "a" * 32}
        )
        self.assertFalse(runtime.taken)

    def test_blocked_stdout_does_not_block_close(self):
        runtime = self.runtime()
        runtime.emit(b"hello")
        with mock.patch.object(os, "write", side_effect=BlockingIOError):
            runtime.flush()
        runtime.close("test")
        first = runtime.closing
        runtime.close("test")
        self.assertEqual(runtime.closing, first)
        self.assertEqual(runtime.output_size, 5)

    def test_broken_stdout_starts_reclamation(self):
        runtime = self.runtime()
        runtime.emit(b"hello")
        with mock.patch.object(os, "write", side_effect=BrokenPipeError):
            runtime.flush()
        self.assertFalse(runtime.channel)
        self.assertIsNotNone(runtime.closing)
        self.assertFalse(runtime.output)

    def test_input_screen_close_and_invalid_commands(self):
        runtime = self.runtime()
        runtime.master = 8
        runtime.screen.append(b"hello")
        runtime.command(b"i", b"text")
        runtime.command(b"q", b'{"lines":1}')
        self.assertEqual(runtime.input, b"text")
        self.assertEqual(guard.Decoder().feed(runtime.output[0][0]), [(b"v", b'{"text":"hello"}')])
        for kind, payload in ((b"q", b'{"lines":false}'), (b"z", b""), (b"c", b"[]")):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                runtime.command(kind, payload)
        with self.assertRaises(ValueError):
            runtime.command(b"i", b"x" * (guard.BUFFER_MAX + 1))
        runtime.command(b"c", b"{}")
        self.assertIsNotNone(runtime.closing)

    def test_hook_pending_ack_disconnect_and_invalid_shape(self):
        runtime = self.runtime()
        for data in (b"", b"bad\n", b"{}\n", b"a" * (guard.HOOK_MAX + 1)):
            peer = mock.Mock()
            peer.recv.return_value = data
            runtime.peers[peer] = ("hook", bytearray())
            runtime.peer_read(peer)
            self.assertNotIn(peer, runtime.peers)
        peer = mock.Mock()
        value = {"label": "done", "payload": {}, "delivery_id": "c" * 32}
        peer.recv.return_value = json.dumps(value).encode() + b"\n"
        runtime.peers[peer] = ("hook", bytearray())
        runtime.peer_read(peer)
        peer.sendall.assert_not_called()
        self.assertEqual(runtime.peers[peer][0], "ack")
        self.assertEqual(guard.Decoder().feed(runtime.output[0][0])[0][0], b"h")

    def test_display_input_and_backpressure(self):
        runtime = self.runtime()
        peer = mock.Mock()
        peer.recv.return_value = guard.frame(b"i", b"type")
        runtime.peers[peer] = ("display", guard.Decoder())
        runtime.peer_read(peer)
        self.assertEqual(runtime.input, b"type")
        peer.recv.return_value = guard.frame(b"i", b"x" * guard.BUFFER_MAX)
        runtime.peer_read(peer)
        self.assertNotIn(peer, runtime.peers)
        self.assertEqual(runtime.input, b"type")

    def display(self, runtime):
        peer = mock.Mock()
        runtime.peers[peer] = ("display", guard.Decoder())
        return peer

    def test_the_pty_takes_the_latest_display_size_and_without_one_the_given_one(self):
        runtime = self.runtime(terminal=True, size=(30, 100))
        runtime.master = 20
        first, second = self.display(runtime), self.display(runtime)

        def sized(peer, rows, columns, extra=b""):
            peer.recv.return_value = (
                guard.json_frame(b"w", {"rows": rows, "columns": columns}) + extra
            )
            runtime.peer_read(peer)

        with mock.patch.object(guard.fcntl, "ioctl") as ioctl:
            sized(first, 19, 33, guard.frame(b"i", b"typed"))
            sized(second, 50, 200)
            sized(first, 20, 34)  # a resize is the latest too
            runtime.drop(first)
            sized(second, 50, 200)  # unchanged: no redraw
            runtime.drop(second)
        self.assertEqual(
            [
                (c.args[0], c.args[1], struct.unpack("HHHH", c.args[2]))
                for c in ioctl.call_args_list
            ],
            [
                (20, termios.TIOCSWINSZ, (rows, columns, 0, 0))
                for rows, columns in ((19, 33), (50, 200), (20, 34), (50, 200), (30, 100))
            ],
        )
        self.assertEqual(runtime.input, b"typed")
        runtime.screen.append(b"x" * 100)
        runtime.command(b"q", b'{"lines": null}')
        self.assertEqual(json.loads(runtime.output[-1][0][5:]), {"text": "x" * 100})

    def test_a_display_closing_with_its_client_redraws_nothing(self):
        runtime = self.runtime(terminal=True)
        runtime.master = 20
        peer = self.display(runtime)
        peer.recv.return_value = guard.json_frame(b"w", {"rows": 19, "columns": 33})
        with mock.patch.object(guard.fcntl, "ioctl") as ioctl:
            runtime.peer_read(peer)
            runtime.close("test")
            runtime.drop(peer)
        self.assertEqual(ioctl.call_count, 1)

    def test_an_invalid_display_frame_drops_only_that_display(self):
        for wire in (
            b"typed by an old display",
            guard.frame(b"z", b""),
            guard.frame(b"w", b"not json"),
            guard.json_frame(b"w", {"rows": 19}),
            guard.json_frame(b"w", {"rows": 0, "columns": 33}),
            guard.json_frame(b"w", {"rows": True, "columns": 33}),
            guard.json_frame(b"w", {"rows": 19, "columns": 65536}),
            guard.json_frame(b"w", {"rows": 19, "columns": 33, "x": 1}),
            guard.frame(b"i", b"x")[:5] + b"x" * (guard.BUFFER_MAX + 1),
        ):
            with self.subTest(wire=wire[:30]):
                runtime = self.runtime(terminal=True)
                runtime.master = 20
                peer, other = self.display(runtime), self.display(runtime)
                peer.recv.return_value = wire
                with mock.patch.object(guard.fcntl, "ioctl") as ioctl:
                    runtime.peer_read(peer)
                self.assertEqual(list(runtime.peers), [other])
                ioctl.assert_not_called()
                self.assertEqual(runtime.input, b"")

    def test_screen_resize_keeps_lines_and_the_cursor_line(self):
        screen = guard.Screen(rows=3, columns=10)
        screen.append(b"one\r\ntwo\r\nabcde")
        screen.resize(2, 4)
        self.assertEqual((screen.text(None), screen.text(3)), ("abcd\ne", "two\nabcd\ne"))
        self.assertEqual((screen.row, screen.column), (1, 1))
        screen.resize(4, 12)
        screen.append(b"!")
        self.assertEqual(screen.text(None), "one\ntwo\nabcde!")
        self.assertEqual([len(line) for line in screen.cells], [12] * 4)
        screen = guard.Screen(rows=3, columns=10)
        screen.append(b"main\x1b[?1049halt")
        screen.resize(2, 6)
        screen.append(b"\x1b[?1049l")
        self.assertEqual(screen.text(None), "main")
        self.assertEqual([len(line) for line in screen.cells], [6] * 2)

    def test_terminal_output_keeps_short_writes_for_the_next_writable_event(self):
        runtime = self.runtime()
        peer = mock.Mock()
        peer.send.side_effect = [1, 4]
        runtime.peers[peer] = ("display", guard.Decoder())
        runtime.displays[peer] = guard.Display(deque(), 0.0)
        runtime.displayed = True
        runtime.streams[8] = b"t"
        with mock.patch.object(os, "read", return_value=b"hello"):
            runtime.read_stream(8)
        runtime.write_display(peer)
        runtime.write_display(peer)
        self.assertEqual(runtime.screen.text(None), "hello")
        self.assertIn(peer, runtime.peers)
        self.assertEqual(peer.send.call_args_list, [mock.call(b"hello"), mock.call(b"ello")])
        self.assertFalse(runtime.output)

    def test_headless_output_and_pty_eof(self):
        runtime = self.runtime()
        runtime.streams[8] = b"e"
        with mock.patch.object(os, "read", return_value=b"stderr"):
            runtime.read_stream(8)
        self.assertEqual(guard.Decoder().feed(runtime.output[0][0]), [(b"e", b"stderr")])
        with mock.patch.object(os, "read", side_effect=OSError(errno.EIO, "end")):
            runtime.read_stream(8)
        self.assertFalse(runtime.streams)

    def test_an_empty_input_frame_closes_stdin_after_the_queued_bytes(self):
        runtime = self.runtime()
        runtime.proc, runtime.input_fd = mock.Mock(), 10
        runtime.command(b"i", b"queued")
        runtime.command(b"i", b"")
        runtime.command(b"i", b"late")
        written = []
        with mock.patch.object(
            os, "write", side_effect=lambda _fd, data: written.append(bytes(data)) or 3
        ):
            runtime.write_input(ended=False)
            runtime.proc.stdin.close.assert_not_called()
            runtime.write_input(ended=False)
            runtime.write_input(ended=False)
        self.assertEqual(written, [b"queued", b"ued"])
        runtime.proc.stdin.close.assert_called_once()

    def test_a_terminal_guard_ignores_an_empty_input_frame(self):
        runtime = self.runtime(terminal=True)
        runtime.proc, runtime.master, runtime.input_fd = mock.Mock(), 8, 8
        runtime.command(b"i", b"")
        runtime.command(b"i", b"typed")
        written = []
        with mock.patch.object(
            os, "write", side_effect=lambda _fd, data: written.append(bytes(data)) or len(data)
        ):
            runtime.write_input(ended=False)
        self.assertEqual(written, [b"typed"])
        runtime.proc.stdin.close.assert_not_called()

    def test_input_queued_at_the_clients_exit_is_dropped(self):
        runtime = self.runtime()
        runtime.proc, runtime.input_fd = mock.Mock(), 10
        runtime.command(b"i", b"queued")
        runtime.command(b"i", b"")
        with mock.patch.object(os, "write") as write:
            runtime.write_input(ended=True)
        write.assert_not_called()
        runtime.proc.stdin.close.assert_not_called()

    def test_pidfd_prevents_recycled_pid_signal(self):
        with (
            mock.patch.object(os, "pidfd_open", return_value=9),
            mock.patch.object(os, "close") as closed,
            mock.patch.object(
                Path, "read_text", return_value="8 (fake) S 1 8 8 " + "0 " * 15 + "new 0"
            ),
            mock.patch.object(signal, "pidfd_send_signal") as sent,
        ):
            guard.signal_process(8, "old", signal.SIGKILL)
        sent.assert_not_called()
        closed.assert_called_once_with(9)

    def test_tick_confirms_exit_after_adopted_children_reaped(self):
        runtime = self.runtime()
        runtime.proc = mock.Mock(returncode=0)
        runtime.known = {10: "client"}
        with (
            mock.patch.object(os, "listdir", return_value=[]),
            mock.patch.object(os, "waitpid", side_effect=ChildProcessError),
        ):
            self.assertTrue(runtime.tick())

    def up_frames(self, returncode: int | None, now: float) -> list[bytes]:
        """The u frames two ticks at `now` emit for a client spawned at 100, reaped as
        `returncode` (None: still running).
        """
        runtime = self.runtime()
        runtime.proc = mock.Mock(pid=10, returncode=None)
        runtime.spawned = 100.0
        reaped = (0, 0) if returncode is None else (10, returncode << 8)
        with (
            mock.patch.object(os, "listdir", return_value=[]),
            mock.patch.object(os, "waitpid", side_effect=[reaped, ChildProcessError] * 2),
            mock.patch.object(guard.time, "monotonic", return_value=now),
        ):
            runtime.tick()
            runtime.tick()
        return [wire for wire, _, _ in runtime.output if wire[:1] == b"u"]

    def test_a_client_running_up_seconds_after_exec_gets_one_up(self):
        self.assertEqual(self.up_frames(None, 100 + guard.UP), [guard.json_frame(b"u", {})])

    def test_a_client_running_less_than_up_seconds_gets_no_up_yet(self):
        self.assertEqual(self.up_frames(None, 100 + guard.UP - 0.1), [])

    def test_a_client_that_exited_before_up_never_gets_up_however_late_its_guard_looks(self):
        self.assertEqual(self.up_frames(2, 100 + guard.UP + 60), [])

    def test_up_is_timed_by_the_clock_read_before_its_reap(self):
        """Running when reaped just under UP: it may die before a later clock read says UP."""
        runtime = self.runtime()
        runtime.proc = mock.Mock(pid=10, returncode=None)
        runtime.spawned = 100.0
        reaped = []
        answers = iter([(0, 0), (10, 2 << 8), ChildProcessError()])  # its next reap: exited

        def waitpid(*_):
            reaped.append(True)
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with (
            mock.patch.object(os, "listdir", return_value=[]),
            mock.patch.object(os, "waitpid", side_effect=waitpid),
            mock.patch.object(
                guard.time,
                "monotonic",
                side_effect=lambda: 100 + guard.UP + (len(reaped) * 60 if reaped else -0.001),
            ),
        ):
            runtime.tick()
            runtime.tick()
        self.assertEqual(runtime.proc.returncode, 2)
        self.assertEqual([wire for wire, _, _ in runtime.output if wire[:1] == b"u"], [])

    def test_stopped_child_requires_escalation_and_no_false_confirmation(self):
        runtime = self.runtime()
        runtime.proc = mock.Mock(returncode=None)
        runtime.known = {10: "123"}
        runtime.closing = 1
        with (
            mock.patch.object(os, "listdir", return_value=["10"]),
            mock.patch.object(
                Path, "read_text", return_value="10 (fake) S 1 10 10 " + "0 " * 15 + "123 0"
            ),
            mock.patch.object(guard.time, "monotonic", return_value=3),
            mock.patch.object(os, "pidfd_open", return_value=9),
            mock.patch.object(os, "close"),
            mock.patch.object(signal, "pidfd_send_signal") as sent,
        ):
            self.assertFalse(runtime.tick())
            self.assertFalse(runtime.tick())
        sent.assert_called_once_with(9, signal.SIGKILL)
        with (
            mock.patch.object(os, "listdir", return_value=["10"]),
            mock.patch.object(
                Path, "read_text", return_value="10 (fake) S 1 10 10 " + "0 " * 15 + "123 0"
            ),
            mock.patch.object(guard.time, "monotonic", return_value=20),
            self.assertRaises(OSError),
        ):
            runtime.tick()

    def test_state_is_only_written_by_guard_after_confirmation(self):
        runtime = self.runtime()
        runtime.state("running")
        self.assertFalse(os.path.exists(self.home + "/state.json"))
        runtime.lease = "9"
        runtime.state("exited")
        with open(self.home + "/state.json") as stream:
            self.assertEqual(json.load(stream)["state"], "exited")

    def test_confirmed_terminal_exit_saves_a_bounded_private_final_diagnostic(self):
        runtime = self.runtime(terminal=True)
        runtime.lease = "9"
        runtime.screen = mock.Mock()
        runtime.screen.text.return_value = "雪" * 10000 + "\nfinal error"
        runtime.state("running")
        path = self.home + "/diagnostic.json"
        self.assertFalse(os.path.exists(path))
        runtime.state("exited")
        with open(path, encoding="utf-8") as stream:
            value = json.load(stream)
        self.assertTrue(value["text"].endswith("final error"))
        self.assertLessEqual(os.stat(path).st_size, 64 << 10)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_start_client_exec_failure_never_emits_started(self):
        runtime = self.runtime()
        with spawned(terminal=False) as (_, popen, _), self.assertRaises(FileNotFoundError):
            popen.side_effect = FileNotFoundError
            runtime.start()
        self.assertFalse(runtime.output)

    def started_env(self, *, terminal, **environ):
        """The env a started guard gave its client, under environ."""
        runtime = self.runtime(terminal=terminal)
        with mock.patch.dict(os.environ, environ), spawned() as (_, spawn, _):
            if "TERM" not in environ:
                os.environ.pop("TERM", None)
            runtime.start()
        return spawn.call_args.kwargs["env"]

    def test_a_pty_client_without_term_gets_a_color_term(self):
        """A Docker client inherits no TERM: without one it drew no color."""
        env = self.started_env(terminal=True, KEEP="1")
        self.assertEqual((env["TERM"], env["KEEP"]), ("xterm-256color", "1"))
        self.assertEqual(self.started_env(terminal=True, TERM="screen")["TERM"], "screen")
        self.assertIsNone(self.started_env(terminal=False))

    def test_run_places_exit_after_last_output(self):
        runtime = self.runtime()
        proc = mock.Mock(returncode=0, pid=100)
        proc.stdin.fileno.return_value = 10
        proc.stdout.fileno.return_value = 11
        proc.stderr.fileno.return_value = 12
        captured = []
        peer = mock.Mock()
        message = {"label": "last", "payload": {}, "delivery_id": "a" * 32}
        peer.recv.return_value = json.dumps(message).encode() + b"\n"
        runtime.peers[peer] = ("hook", bytearray())
        with (
            spawned(terminal=False, proc=proc) as (_, _, sockets),
            mock.patch.object(os, "waitpid", side_effect=ChildProcessError),
            mock.patch.object(
                guard.select, "select", side_effect=[([11, 12], [], []), ([11], [], [])]
            ),
            mock.patch.object(os, "read", side_effect=[b"last", b"", b"", b""]),
            mock.patch.object(
                os, "write", side_effect=lambda _fd, data: captured.append(data) or len(data)
            ),
        ):
            sockets.return_value.accept.side_effect = BlockingIOError
            self.assertEqual(runtime.run(), 0)
        frames = guard.Decoder().feed(b"".join(captured))
        self.assertEqual([kind for kind, _ in frames], [b"s", b"o", b"h", b"x"])
        self.assertEqual(json.loads(frames[-1][1]), {"returncode": 0, "reason": "client exited"})
        self.assertEqual(
            json.loads(peer.sendall.call_args.args[0]), {"ok": True, "delivery_id": "a" * 32}
        )


class EndTest(Base):
    """How a run ended, in its state.json: its guard records it on every way out of run."""

    def setUp(self):
        super().setUp()
        self.client_alive = True
        self.proc = mock.Mock(pid=100, returncode=None)
        self.proc.stdin.fileno.return_value = 10
        self.proc.stdout.fileno.return_value = 11
        self.proc.stderr.fileno.return_value = 12

    def client_ends(self):
        self.client_alive, self.proc.returncode = False, 0

    @contextlib.contextmanager
    def world(
        self, select, *, ignores_signals=False, unlisted=False, write=lambda _fd, data: len(data)
    ):
        """run's: client pid 100 (start token 777) listed while it lives, ending at its first
        signal unless it ignores them; a second passes per select, which `select(readers)` answers.
        unlisted: listing /proc fails.
        """
        now = [0.0]
        stat = f"100 (client) S {os.getpid()} 100 100 " + "0 " * 15 + "777 0"

        def pidfd_open(_pid):
            if not ignores_signals:
                self.client_ends()
            raise ProcessLookupError

        def listdir(_path):
            if unlisted:
                raise OSError(errno.EMFILE, "Too many open files")
            return ["100"] * self.client_alive

        def selected(readers, _writers, _errors, _timeout):
            now[0] += 1
            return select(readers), [], []

        with (
            spawned(terminal=False, proc=self.proc) as (_, popen, sockets),
            mock.patch.object(guard.sys, "platform", "linux"),
            mock.patch.object(os, "listdir", side_effect=listdir),
            mock.patch.object(Path, "read_text", return_value=stat),
            mock.patch.object(os, "waitpid", side_effect=ChildProcessError),
            mock.patch.object(os, "pidfd_open", side_effect=pidfd_open, create=True),
            mock.patch.object(os, "read", return_value=b""),
            mock.patch.object(os, "write", side_effect=write),
            mock.patch.object(guard.time, "monotonic", side_effect=lambda: now[0]),
            mock.patch.object(guard.select, "select", side_effect=selected),
        ):
            sockets.return_value.accept.side_effect = BlockingIOError
            yield popen

    def record(self):
        with open(self.home + "/state.json") as stream:
            return json.load(stream)

    def expected(self, state, error, reason=None, **fields):
        return {
            "generation": os.path.basename(self.home),
            "state": state,
            **fields,
            "error": error,
            **({} if reason is None else {"reason": reason}),
        }

    def test_a_running_record_names_its_client(self):
        runtime = self.runtime(lease="9")
        with self.world(lambda _: []):
            runtime.start()
        self.assertEqual(
            self.record(),
            {"generation": os.path.basename(self.home), "state": "running", "client": [100, "777"]},
        )

    def test_a_guard_killed_at_its_first_scan_leaves_its_client_recorded(self):
        """A SIGKILL runs no handler: the record on disk at the guard's first process scan is its
        last; with the lease free, its run ends once that client is gone.
        """
        generation = os.path.basename(self.home)
        runtime, records = self.runtime(lease="9"), []
        with self.world(lambda _: []):
            listdir = os.listdir

            def scan(path):
                if path == "/proc" and not records:
                    try:
                        records.append(self.record())
                    except FileNotFoundError:
                        records.append(None)
                return listdir(path)

            with mock.patch.object(os, "listdir", side_effect=scan):
                runtime.start()
            self.assertEqual(
                records, [{"generation": generation, "state": "running", "client": [100, "777"]}]
            )
            self.assertFalse(guard.ended(records[0], generation))
        with mock.patch.object(Path, "read_text", side_effect=FileNotFoundError):
            self.assertTrue(guard.ended(records[0], generation))

    def test_an_unconfirmed_tree_exit_records_failed_with_its_client(self):
        """The harness hangs up; the client outlives every signal past the close deadline."""
        runtime = self.runtime(lease="9")
        with (
            self.world(lambda readers: [0] if 0 in readers else [], ignores_signals=True),
            self.assertRaisesRegex(OSError, "worker tree exit unconfirmed"),
        ):
            runtime.run()
        self.assertEqual(
            self.record(),
            self.expected(
                "failed",
                "OSError: worker tree exit unconfirmed",
                "harness channel closed",
                client=[100, "777"],
            ),
        )

    def test_an_invalid_harness_command_records_the_exit_its_close_confirmed(self):
        runtime = self.runtime(lease="9", pending=guard.frame(b"z", b""))
        with self.world(lambda _: []), self.assertRaisesRegex(ValueError, "invalid guard command"):
            runtime.run()
        self.assertFalse(self.client_alive)
        self.assertEqual(
            self.record(),
            self.expected("exited", "ValueError: invalid guard command", "guard error"),
        )

    def test_a_failed_scan_after_the_client_starts_records_failed_with_its_client(self):
        runtime = self.runtime(lease="9")
        with (
            self.world(lambda _: [], unlisted=True),
            self.assertRaisesRegex(OSError, "Too many open files"),
        ):
            runtime.run()
        self.assertEqual(
            self.record(),
            self.expected(
                "failed",
                "OSError: [Errno 24] Too many open files",
                "guard error",
                client=[100, "777"],
            ),
        )

    def test_output_still_open_9_s_after_the_client_exit_records_the_exit_and_error(self):
        def select(_readers):
            self.client_ends()
            return []

        runtime = self.runtime(lease="9")
        with self.world(select), self.assertRaisesRegex(OSError, "output open after its exit"):
            runtime.run()
        self.assertEqual(
            self.record(),
            self.expected("exited", "OSError: worker output open after its exit", "client exited"),
        )

    def test_output_undelivered_9_s_after_the_exit_keeps_exited_with_the_error(self):
        def select(readers):
            self.client_ends()
            return [fd for fd in readers if fd in (11, 12)]

        def write(_fd, _data):
            raise BlockingIOError

        runtime = self.runtime(lease="9")
        with (
            self.world(select, write=write),
            self.assertRaisesRegex(OSError, "guard output undelivered"),
        ):
            runtime.run()
        self.assertTrue(runtime.exit_sent)
        self.assertEqual(
            self.record(),
            self.expected("exited", "OSError: guard output undelivered", "client exited"),
        )

    def test_a_client_that_never_started_records_failed_with_no_client(self):
        runtime = self.runtime(lease="9")
        with self.world(lambda _: []) as popen, self.assertRaises(FileNotFoundError):
            popen.side_effect = FileNotFoundError(2, "No such file", "fake")
            runtime.run()
        self.assertEqual(
            self.record(),
            self.expected(
                "failed", "FileNotFoundError: [Errno 2] No such file: 'fake'", client=None
            ),
        )

    def test_a_recorded_error_is_bounded(self):
        runtime = self.runtime(lease="9")
        with self.world(lambda _: []) as popen, self.assertRaises(OSError):
            popen.side_effect = OSError("\x01" * 5000)
            runtime.run()
        self.assertEqual(len(self.record()["error"]), guard.ERROR_CHARS)
        self.assertLessEqual(os.stat(self.home + "/state.json").st_size, 4096)

    def test_an_error_carrying_undecodable_bytes_is_recorded_escaped(self):
        """A surrogate-escaped byte (os.fsdecode's) is no UTF-8: the record shows it escaped."""
        for message, error in (
            ("cannot run fake\udcff", "OSError: cannot run fake\\udcff"),
            ("\udcff" * 5000, ("OSError: " + "\\udcff" * 5000)[: guard.ERROR_CHARS]),
        ):
            with self.subTest(message=message[:20]):
                runtime = self.runtime(lease="9")
                with self.world(lambda _: []) as popen, self.assertRaises(OSError):
                    popen.side_effect = OSError(message)
                    runtime.run()
                self.assertEqual(self.record(), self.expected("failed", error, client=None))
                self.assertLessEqual(os.stat(self.home + "/state.json").st_size, 4096)

    def test_a_non_ascii_error_is_recorded_as_utf_8_in_an_ascii_locale(self):
        real = os.fdopen

        def fdopen(descriptor, mode="r", *args, encoding=None, **kwargs):
            return real(descriptor, mode, *args, encoding=encoding or "ascii", **kwargs)

        runtime = self.runtime(lease="9")
        with (
            self.world(lambda _: []) as popen,
            mock.patch.object(os, "fdopen", fdopen),
            self.assertRaises(OSError),
        ):
            popen.side_effect = OSError("cannot run /opt/中/client")
            runtime.run()
        with open(self.home + "/state.json", encoding="utf-8") as stream:
            self.assertEqual(
                json.load(stream),
                self.expected("failed", "OSError: cannot run /opt/中/client", client=None),
            )

    def signalled(self, sig) -> dict:
        """The exit frame of a supervised guard that got `sig` at its first select."""
        self.client_alive, self.proc.returncode = True, None
        handlers, written = {}, []

        def select(readers):
            handlers[sig](sig, None)
            return [fd for fd in readers if fd in (11, 12)]

        def write(_fd, data):
            written.append(data)
            return len(data)

        with (
            self.world(select, write=write),
            mock.patch.object(signal, "pthread_sigmask"),
            mock.patch.object(signal, "signal", side_effect=handlers.__setitem__),
        ):
            self.assertEqual(guard.supervise(self.runtime().args, None), 0)
        return json.loads(guard.Decoder().feed(b"".join(written))[-1][1])

    def test_a_signal_to_the_guard_is_named_in_its_exit_frame(self):
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig.name):
                self.assertEqual(
                    self.signalled(sig), {"returncode": 0, "reason": f"guard got {sig.name}"}
                )


class LeaseTest(Case):
    def setUp(self):
        super().setUp()
        self.run = os.path.join(self.home, "run", "a" * 32)
        self.lease = os.path.join(self.run, "lease")

    def main(self):
        """A serve guard's start on this lease, its run dir's."""
        args, _, options = guard.launched({**HANDOFF, "argv": ["true"]}, b"")
        return guard.supervise(args, self.lease, **options)

    def test_argv_mode_takes_no_lease(self):
        with mock.patch.object(sys, "stderr", io.StringIO()), self.assertRaises(SystemExit):
            guard.main(["--hook-socket", self.run + "/hook", "--lease", self.lease, "--", "true"])

    def test_creates_its_private_dir_and_holds_the_lease_for_life(self):
        lease = guard.hold_lease(self.lease)
        assert lease is not None
        self.addCleanup(os.close, lease)
        self.assertEqual(os.stat(self.run).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.lease).st_mode & 0o777, 0o600)
        self.assertFalse(os.get_inheritable(lease))
        self.assertIsNone(guard.hold_lease(self.lease))
        args = argparse.Namespace(
            hook_socket=self.run + "/hook", lease=self.lease, size=guard.SIZE, terminal=False
        )
        runtime = guard.Guard(args, lease)
        self.assertEqual(runtime.directory, self.run)
        runtime.state("exited")
        with open(self.run + "/state.json") as stream:
            self.assertEqual(json.load(stream), {"generation": "a" * 32, "state": "exited"})

    def test_a_held_lease_exits_1(self):
        os.makedirs(self.run, 0o700)
        held = os.open(self.lease, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, held)
        guard.fcntl.flock(held, guard.fcntl.LOCK_EX)
        stderr = io.StringIO()
        with mock.patch.object(sys, "stderr", stderr):
            self.assertEqual(self.main(), 1)
        self.assertEqual(stderr.getvalue(), "guard: lease held\n")

    def test_a_symlinked_lease_is_refused(self):
        os.makedirs(self.run, 0o700)
        os.symlink(os.path.join(self.home, "elsewhere"), self.lease)
        with mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(self.main(), 1)
        self.assertFalse(os.path.exists(os.path.join(self.home, "elsewhere")))


class ProbeTest(Case):
    def setUp(self):
        super().setUp()
        self.run = os.path.join(self.home, "a" * 32)

    def probe(self):
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            self.assertEqual(guard.main(["--probe", self.run]), 0)
        return out.getvalue()

    def write(self, state=None, *, lease=True):
        os.makedirs(self.run, 0o700, exist_ok=True)
        if lease:
            os.close(os.open(self.run + "/lease", os.O_RDWR | os.O_CREAT, 0o600))
        if state is not None:
            with open(self.run + "/state.json", "w") as stream:
                stream.write(state)

    def test_absent_dir(self):
        self.assertEqual(self.probe(), "absent\n")

    def test_held_lease_is_live(self):
        self.write('{"generation": "x", "state": "running"}')
        held = os.open(self.run + "/lease", os.O_RDWR)
        self.addCleanup(os.close, held)
        guard.fcntl.flock(held, guard.fcntl.LOCK_EX)
        self.assertEqual(self.probe(), "live\n")

    def test_free_lease_with_its_exited_state_is_exited(self):
        self.write(json.dumps({"generation": "a" * 32, "state": "exited"}))
        self.assertEqual(self.probe(), "exited\n")

    def test_free_lease_with_its_recorded_client_gone_is_exited(self):
        """Linux's /proc listing only pid 10, started at 777."""
        real = Path.read_text

        def read_text(path, *args, **kwargs):
            if path.parts[:2] != ("/", "proc"):
                return real(path, *args, **kwargs)
            if path.parts[2] != "10":
                raise FileNotFoundError(path)
            return "10 (client) S 1 " + "0 " * 17 + "777 0"

        self.enterContext(mock.patch.object(guard.sys, "platform", "linux"))
        self.enterContext(mock.patch.object(Path, "read_text", read_text))
        live = [10, "777"]
        for value, word in (
            ({"state": "running", "client": [11, "777"]}, "exited"),
            ({"state": "failed", "client": None, "error": "OSError: x"}, "exited"),
            ({"state": "exited", "error": "OSError: guard output undelivered"}, "exited"),
            ({"state": "running", "client": live}, "dead"),
            ({"state": "failed", "error": "OSError: x"}, "dead"),
        ):
            with self.subTest(value=value):
                self.write(json.dumps({"generation": "a" * 32, **value}))
                self.assertEqual(self.probe(), word + "\n")

    def test_anything_else_is_dead(self):
        for state, lease in (
            (json.dumps({"generation": "a" * 32, "state": "running"}), True),
            (json.dumps({"generation": "b" * 32, "state": "exited"}), True),
            ("{", True),
            ("[]", True),
            (None, True),
            (json.dumps({"generation": "a" * 32, "state": "exited"}), False),
        ):
            with self.subTest(state=state, lease=lease):
                for name in ("lease", "state.json"):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(os.path.join(self.run, name))
                self.write(state, lease=lease)
                self.assertEqual(self.probe(), "dead\n")


GEN = "a" * 32
HANDOFF = {
    "argv": ["client", "--flag"],
    "env": {"SECRET": "s3cret"},
    "terminal": True,
    "generation": GEN,
    "size": "100x30",
}


def handoff(**changes) -> bytes:
    return json.dumps({**HANDOFF, **changes}).encode()


class LaunchTest(Case):
    def test_a_valid_handoff_is_its_fields(self):
        self.assertEqual(guard.launch(handoff()), HANDOFF)
        self.assertEqual(guard.launch(handoff(terminal=False, env={}))["terminal"], False)

    def test_every_defect_is_one_message_without_its_content(self):
        defects = [
            b"not json s3cret",
            b"\xff",
            b"[]",
            json.dumps({k: v for k, v in HANDOFF.items() if k != "env"}).encode(),
            handoff(extra="s3cret"),
            handoff(argv=[]),
            handoff(argv="client"),
            handoff(argv=["cli\0ent"]),
            handoff(argv=[1]),
            handoff(env=[]),
            handoff(env={"": "s3cret"}),
            handoff(env={"A=B": "s3cret"}),
            handoff(env={"A\0": "s3cret"}),
            handoff(env={"A": "s3\0cret"}),
            handoff(env={"A": 1}),
            handoff(terminal=1),
            handoff(generation="A" * 32),
            handoff(generation="a" * 31),
            handoff(generation=1),
            handoff(size="80"),
            handoff(size="0x24"),
            handoff(size="65536x24"),
            handoff(size=[80, 24]),
        ]
        for data in defects:
            with self.subTest(data=data[:40]), self.assertRaises(ValueError) as caught:
                guard.launch(data)
            self.assertEqual(str(caught.exception), "invalid launch handoff")

    def await_launch(self, reads, *, clock=None):
        times = iter(clock or [0.0] * 20)
        with (
            mock.patch.object(guard.time, "monotonic", side_effect=lambda: next(times)),
            mock.patch.object(guard.select, "select", return_value=([0], [], [])),
            mock.patch.object(os, "read", side_effect=reads),
        ):
            return guard.await_launch(10.0)

    def test_the_first_frame_is_the_handoff_and_later_bytes_stay_pending(self):
        wire = guard.frame(b"l", handoff()) + guard.frame(b"p", b"{}") + b"i\x00"
        found, pending = self.await_launch([wire[:3], wire[3:]])
        self.assertEqual(found, HANDOFF)
        self.assertEqual(pending, guard.frame(b"p", b"{}") + b"i\x00")

    def test_another_first_frame_or_an_oversized_one_is_invalid(self):
        for wire in (guard.frame(b"p", b"{}"), b"l\xff\xff\xff\xff"):
            with (
                self.subTest(wire=wire),
                self.assertRaisesRegex(ValueError, "^invalid launch handoff$"),
            ):
                self.await_launch([wire])

    def test_eof_or_the_deadline_is_no_handoff(self):
        with self.assertRaisesRegex(ValueError, "^no launch handoff$"):
            self.await_launch([b""])
        with self.assertRaisesRegex(ValueError, "^no launch handoff$"):
            self.await_launch([b"l\x00"], clock=[0.0, 11.0])

    def test_the_deadline_bounds_each_wait(self):
        times = iter([0.0, 4.0, 10.0])
        with (
            mock.patch.object(guard.time, "monotonic", side_effect=lambda: next(times)),
            mock.patch.object(guard.select, "select", return_value=([], [], [])) as wait,
            mock.patch.object(os, "read") as read,
            self.assertRaisesRegex(ValueError, "^no launch handoff$"),
        ):
            guard.await_launch(10.0)
        self.assertEqual([call.args[3] for call in wait.call_args_list], [10.0, 6.0])
        read.assert_not_called()


class ServeTest(Case):
    def serve(self, reads, *, clock=(100.0, 100.0, 100.0), argv=("--serve",)):
        """main(argv) over stdin `reads`: its code and stderr; it wrote and spawned nothing."""
        stderr, times = io.StringIO(), iter(clock)
        with (
            mock.patch.object(guard.time, "monotonic", side_effect=lambda: next(times)),
            mock.patch.object(guard.select, "select", return_value=([0], [], [])) as wait,
            mock.patch.object(os, "read", side_effect=reads),
            mock.patch.object(os, "write") as write,
            mock.patch.object(guard.subprocess, "Popen") as spawn,
            mock.patch.object(sys, "stderr", stderr),
        ):
            code = guard.main(list(argv))
        write.assert_not_called()
        spawn.assert_not_called()
        return code, stderr.getvalue(), wait

    def test_the_handoff_wait_starts_with_the_guard(self):
        _, _, wait = self.serve([b""])
        self.assertEqual(wait.call_args.args[3], guard.LAUNCH_WAIT)

    def test_the_handoff_wait_takes_the_network_slow_factor(self):
        for factor in ("1", "2.5", "10"):
            with self.subTest(factor=factor):
                argv = ("--serve", "--network-slow-factor", factor)
                _, _, wait = self.serve([b""], argv=argv)
                self.assertEqual(wait.call_args.args[3], float(factor) * guard.LAUNCH_WAIT)

    def test_a_network_slow_factor_outside_one_to_ten_or_without_serve_is_refused(self):
        for argv in (
            ["--serve", "--network-slow-factor", "0.5"],
            ["--serve", "--network-slow-factor", "11"],
            ["--serve", "--network-slow-factor", "nan"],
            ["--serve", "--network-slow-factor", "x"],
            ["--network-slow-factor", "2", "--hook-socket", "/x", "client"],
        ):
            with (
                self.subTest(argv=argv),
                mock.patch.object(sys, "stderr", io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                guard.main(argv)

    def test_no_or_a_bad_handoff_exits_1_with_its_fixed_message_and_no_client(self):
        for reads, message in (
            ([b""], "no launch handoff"),
            ([guard.frame(b"p", b"{}")], "invalid launch handoff"),
            ([guard.frame(b"l", handoff(env={"A": 1}))], "invalid launch handoff"),
        ):
            with self.subTest(message=message):
                code, stderr, _ = self.serve(reads)
                self.assertEqual((code, stderr), (1, f"guard: {message}\n"))

    def test_a_handoff_runs_its_client_under_its_run_dir(self):
        args, lease, options = guard.launched(HANDOFF, b"pending")
        run = f"{guard.RUN}/{GEN}"
        self.assertEqual(
            vars(args),
            {
                "terminal": True,
                "hook_socket": f"{run}/hook",
                "display_socket": f"{run}/display",
                "display_grace": False,
                "size": (30, 100),
                "command": ["client", "--flag"],
            },
        )
        self.assertEqual(lease, f"{run}/lease")
        self.assertEqual(
            options,
            {
                "env": {"SECRET": "s3cret", "ENSEMBLE_GUARD_HOOK_SOCKET": f"{run}/hook"},
                "heartbeat": guard.HEARTBEAT,
                "pending": b"pending",
            },
        )

    def test_run_paths_are_the_ones_the_docker_host_names(self):
        run = f"/run/ensemble/guard/{GEN}"
        self.assertEqual(
            guard.run_paths(GEN),
            {
                "dir": run,
                "hook": f"{run}/hook",
                "lease": f"{run}/lease",
                "display": f"{run}/display",
            },
        )
        self.assertEqual(guard.HOOK_ENV, GUARD_HOOK_SOCKET)

    def test_a_headless_handoff_has_no_display_socket(self):
        args, _, _ = guard.launched({**HANDOFF, "terminal": False}, b"")
        self.assertIsNone(args.display_socket)

    def test_serve_takes_no_other_option(self):
        for argv in (["--terminal"], ["--hook-socket", "/x"], ["--", "client"]):
            with (
                self.subTest(argv=argv),
                mock.patch.object(sys, "stderr", io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                guard.main(["--serve", *argv])


class HeartbeatTest(Base):
    def test_the_limit_outlasts_host_stalls(self):
        self.assertEqual(guard.HEARTBEAT, 60.0)
        runtime = self.runtime(heartbeat=guard.HEARTBEAT)
        runtime.heard = 100.0
        self.assertFalse(runtime.lost(160.0))
        self.assertTrue(runtime.lost(160.1))

    def test_a_serve_guard_closes_once_its_harness_is_silent_over_the_limit(self):
        runtime = self.runtime(heartbeat=5.0)
        runtime.heard = 100.0
        self.assertFalse(runtime.lost(105.0))
        self.assertTrue(runtime.lost(105.1))
        runtime.close("test")
        self.assertFalse(runtime.lost(200.0))
        self.assertFalse(self.runtime().lost(1e9))

    def test_every_channel_read_restarts_the_limit_and_feeds_its_frames(self):
        runtime = self.runtime(heartbeat=5.0)
        with (
            mock.patch.object(os, "read", side_effect=[b"i\x00\x00", b"\x00\x02hi"]),
            mock.patch.object(guard.time, "monotonic", side_effect=[50.0, 60.0]),
        ):
            runtime.read_channel()
            self.assertEqual((runtime.heard, runtime.input), (50.0, b""))
            runtime.read_channel()
        self.assertEqual((runtime.heard, runtime.input), (60.0, b"hi"))

    def test_a_silent_harness_closes_the_guard_only_with_no_bytes_waiting(self):
        runtime = self.runtime(heartbeat=5.0)
        runtime.heard = 0.0
        with mock.patch.object(guard.time, "monotonic", return_value=100.0):
            runtime.listen([0])
            self.assertIsNone(runtime.closing)
            runtime.listen([])
        self.assertEqual(runtime.closing, 100.0)

    def test_eof_on_the_channel_closes(self):
        runtime = self.runtime()
        with mock.patch.object(os, "read", return_value=b""):
            runtime.read_channel()
        self.assertIsNotNone(runtime.closing)

    def test_a_heartbeat_frame_is_accepted_and_does_nothing_else(self):
        runtime = self.runtime()
        runtime.command(b"p", b"{}")
        self.assertEqual((runtime.output, runtime.input, runtime.closing), (deque(), b"", None))
        with self.assertRaises(ValueError):
            runtime.command(b"p", b"[]")

    def test_pending_frames_from_the_handoff_read_are_handled_at_run(self):
        runtime = self.runtime(pending=guard.frame(b"i", b"early") + guard.frame(b"p", b"{}"))
        runtime.proc = mock.Mock(returncode=None)
        with (
            mock.patch.object(runtime, "start"),
            mock.patch.object(runtime, "tick", side_effect=OSError("stop")),
            mock.patch.object(guard.time, "monotonic", return_value=42.0),
            self.assertRaisesRegex(OSError, "stop"),
        ):
            runtime.run()
        self.assertEqual((runtime.input, runtime.heard), (b"early", 42.0))

    def test_the_handed_off_env_reaches_the_client_over_the_guards_own(self):
        runtime = self.runtime(env={"KEEP": "handoff", "NEW": "1"})
        runtime.args.terminal = True
        with (
            mock.patch.dict(os.environ, {"KEEP": "own", "OWN": "1"}),
            spawned() as (_, spawn, _),
        ):
            os.environ.pop("TERM", None)
            runtime.start()
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(
            (env["KEEP"], env["NEW"], env["OWN"], env["TERM"]),
            ("handoff", "1", "1", "xterm-256color"),
        )


class CloseReasonTest(Base):
    def test_the_first_close_names_the_reason_and_later_ones_keep_it(self):
        runtime = self.runtime()
        self.assertIsNone(runtime.reason)
        runtime.close("first")
        runtime.close("second", display=True)
        self.assertEqual(runtime.reason, "first")
        self.assertTrue(runtime.display_closed)

    def test_a_silent_harness_is_named_with_its_measured_silence(self):
        runtime = self.runtime(heartbeat=60.0)
        runtime.heard = 10.0
        with mock.patch.object(guard.time, "monotonic", return_value=83.26):
            runtime.listen([])
        self.assertEqual(runtime.reason, "no harness byte for 73.3 s")

    def test_channel_eof_is_named(self):
        runtime = self.runtime()
        with mock.patch.object(os, "read", return_value=b""):
            runtime.read_channel()
        self.assertEqual(runtime.reason, "harness channel closed")

    def test_a_broken_channel_is_named(self):
        runtime = self.runtime()
        runtime.emit(guard.json_frame(b"u", {}))
        with mock.patch.object(os, "write", side_effect=BrokenPipeError):
            runtime.flush()
        self.assertEqual(runtime.reason, "harness channel broken")

    def test_a_close_command_is_named(self):
        runtime = self.runtime()
        runtime.command(b"c", b"{}")
        self.assertEqual(runtime.reason, "harness asked to close")

    def test_a_client_that_exited_first_is_named(self):
        runtime = self.runtime()
        runtime.proc = mock.Mock(returncode=0)
        with (
            mock.patch.object(os, "listdir", return_value=[]),
            mock.patch.object(os, "waitpid", side_effect=ChildProcessError),
        ):
            runtime.tick()
        self.assertEqual(runtime.reason, "client exited")

    def test_a_record_without_a_close_has_no_reason(self):
        runtime = self.runtime(lease="9")
        runtime.state("exited")
        with open(self.home + "/state.json") as stream:
            self.assertNotIn("reason", json.load(stream))

    def test_a_record_names_a_bounded_reason(self):
        runtime = self.runtime(lease="9")
        runtime.close("r" * 5000)
        for status in ("exited", "failed"):
            runtime.state(status)
            with open(self.home + "/state.json") as stream:
                self.assertEqual(json.load(stream)["reason"], "r" * guard.ERROR_CHARS)
