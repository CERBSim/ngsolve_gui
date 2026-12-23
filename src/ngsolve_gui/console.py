"""The console of the GUI: output of the process (python and C++) and the
IPython shell, shown by ``console_panel``.

``install`` redirects the file descriptors 1 and 2 to a pty (Windows: a pipe),
a child process (``_console_pump``) reads it. The shell does not use a terminal
of the system: prompt_toolkit reads a pipe with the keys from the browser and
writes escape codes to the browser. Output is printed above a waiting prompt.
"""

import codecs
import contextvars
import ctypes
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path

from ._console_pump import SYNC, split_sync

_console = None

# Completion menu: colors 52-57 of the 256 color palette, which console_panel
# sets to colors of the theme
_MENU_STYLE = {
    "completion-menu": "bg:#5f0000 #5f005f",  # style: ok
    "completion-menu.completion.current": "noreverse bg:#5f0087 #5f00af bold",  # style: ok
    "completion-menu.meta.completion": "bg:#5f0000 #5f00d7",  # style: ok
    "completion-menu.meta.completion.current": "bg:#5f0087 #5f00d7",  # style: ok
    "scrollbar.background": "bg:#5f0000",  # style: ok
    "scrollbar.button": "bg:#5f00ff",  # style: ok
}

_HISTORY = 1_000_000  # characters kept for a new page, and waiting for a slow one
_ESCAPES = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|.)")


def get():
    """The installed console, or None (output goes to the terminal)."""
    return _console


def install():
    """Redirect the output of the process, call it before anything is printed."""
    global _console
    if _console is None:
        _console = Console()
    return _console


def _visible(line):
    """What is left of a line with ``\\r`` progress output."""
    return line.rstrip("\r").rsplit("\r", 1)[-1]


def _completer(completer):
    """``completer`` without the type column where IPython has no type."""
    from prompt_toolkit.completion import Completer, Completion

    class KnownTypes(Completer):
        def get_completions(self, document, event):
            for c in completer.get_completions(document, event):
                if c.display_meta_text == "<unknown>":
                    c = Completion(c.text, c.start_position, c.display)
                yield c

    return KnownTypes()


class _Buffer:
    """Text for a consumer, the oldest is dropped above ``_HISTORY``."""

    def __init__(self):
        self.parts, self.size = deque(), 0

    def add(self, text):
        self.parts.append(text)
        self.size += len(text)
        while self.size > _HISTORY and len(self.parts) > 1:
            self.size -= len(self.parts.popleft())

    def text(self):
        return "".join(self.parts)


class _TerminalFile:
    """File object prompt_toolkit writes to."""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, write):
        self.write = write

    def flush(self):
        pass

    def isatty(self):
        return True


class Console:
    def __init__(self):
        self.on_show = None  # called when the user has to see the console
        self.shell = None
        self._size = (100, 24)
        self._changed = threading.Condition()
        self._history = _Buffer()
        self._pending = _Buffer()
        self._sink = None
        self._thread = None
        self._session = None
        self._input = None
        self._state = threading.Lock()
        self._prompting = False
        self._tail = ""  # incomplete last line above the prompt
        self._line_start = True
        self._synced = threading.Event()
        self._redirect()
        threading.Thread(target=self._read, daemon=True, name="console-read").start()
        threading.Thread(target=self._send, daemon=True, name="console-send").start()

    # -- output of the process ----------------------------------------------

    def _redirect(self):
        for f in (sys.stdout, sys.stderr):
            if f is not None:
                f.flush()
        try:
            source, sink = os.openpty()
        except (AttributeError, OSError):
            source, sink = os.pipe()
        else:
            import termios

            mode = termios.tcgetattr(sink)
            mode[1] &= ~termios.OPOST
            termios.tcsetattr(sink, termios.TCSANOW, mode)
        try:
            original = os.dup(1)
        except OSError:  # started without stdout
            original = os.open(os.devnull, os.O_WRONLY)
        self._pump = subprocess.Popen(
            [sys.executable, "-I", "-S", str(Path(__file__).with_name("_console_pump.py"))],
            stdin=source, stdout=subprocess.PIPE, stderr=original, bufsize=0)
        os.close(source)
        os.close(original)
        os.dup2(sink, 1)
        os.dup2(sink, 2)
        os.close(sink)
        for name, fd in (("stdout", 1), ("stderr", 2)):
            f = open(fd, "w", buffering=1, encoding="utf-8", errors="backslashreplace",
                     closefd=False)
            setattr(sys, name, f)
            setattr(sys, f"__{name}__", f)
        if os.environ.get("TERM", "dumb") == "dumb":
            os.environ["TERM"] = "xterm-256color"
        self._set_window_size()

    def _set_window_size(self):
        try:
            import termios

            termios.tcsetwinsize(1, self._size[::-1])
        except (ImportError, AttributeError, OSError):
            pass

    def _read(self):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        rest = b""
        while data := self._pump.stdout.read(65536):
            data, rest = split_sync(rest + data)
            text = decoder.decode(data.replace(SYNC, b""))
            if text:
                self._print(text)
            if SYNC in data:
                self._synced.set()

    def _sync(self):
        """Wait until the output so far is shown."""
        self._synced.clear()
        self._write_output(SYNC)
        self._synced.wait(1)

    @staticmethod
    def _write_output(data):
        sys.__stdout__.flush()
        while data:
            data = data[os.write(1, data):]

    def _write_prompt(self, text):
        """Output of prompt_toolkit. In a cell (``Out[1]:``) it has to keep
        the order with the other output."""
        if self._prompting:
            self.write(text)
        else:
            self._write_output(text.encode("utf-8", "replace"))

    def _app(self):
        """The prompt waiting for input, or None."""
        app = self._session.app if self._session is not None else None
        if app is not None and app.is_running and app.loop is not None:
            return app
        return None

    def _print(self, text):
        while True:
            with self._state:
                if not self._prompting:
                    self._tail = ""
                    self.write(text)
                    return
            app = self._app()
            if app is not None and self._print_above(app, text):
                time.sleep(0.01)  # leaves the prompt time for keys
                return
            time.sleep(0.002)

    def _print_above(self, app, text):
        """Print above the prompt of ``app``; False if it ended before."""
        todo = [text]
        done = threading.Event()

        def write():
            with self._state:
                if todo:
                    self.write(self._above(todo.pop()))
            done.set()

        try:
            self._run_in_terminal(app, write)
        except RuntimeError:  # the loop is closed
            return False
        while not done.wait(0.05):
            if self._app() is not app:
                with self._state:
                    if todo:
                        todo.clear()
                        return False
        return True

    def _run_in_terminal(self, app, func, **kwargs):
        """Run ``func`` with the prompt of ``app`` hidden, from any thread."""
        from prompt_toolkit.application import run_in_terminal

        future = Future()

        def finished(task):
            if task.cancelled():
                future.set_exception(EOFError())
            elif task.exception() is not None:
                future.set_exception(task.exception())
            else:
                future.set_result(task.result())

        # prompt_toolkit finds the running prompt by a context variable
        app.loop.call_soon_threadsafe(
            lambda: run_in_terminal(func, **kwargs).add_done_callback(finished),
            context=self._context.copy())
        return future

    def _above(self, text):
        """Complete lines, as the prompt starts a new one. An incomplete line
        (progress output) is written again when it goes on."""
        out = ""
        if self._tail:
            width = len(_ESCAPES.sub("", _visible(self._tail)))
            rows = max(1, -(-width // self._size[0]))
            out = f"\x1b[{rows}A\r\x1b[J"
        *lines, tail = (self._tail + text).split("\n")
        self._tail = _visible(tail) + ("\r" if tail.endswith("\r") else "")
        if self._tail:
            lines.append(tail)
        return out + "".join(_visible(line) + "\n" for line in lines)

    # -- terminal in the browser --------------------------------------------

    def write(self, text):
        with self._changed:
            self._line_start = text.endswith("\n")
            self._history.add(text)
            if self._sink is not None:
                self._pending.add(text)
                self._changed.notify()

    def attach(self, sink):
        """``sink(text)`` gets the output so far and everything that follows,
        it replaces the sink of a previous page."""
        with self._changed:
            self._sink = sink
            self._pending = _Buffer()
            self._pending.add(self._history.text())
            self._changed.notify()

    def clear(self):
        with self._changed:
            self._history = _Buffer()
        # ctrl+l: the prompt is drawn again at the top
        if self._app() is not None:
            self.key_input("\x0c")

    def _send(self):
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._pending.size)
                text, sink = self._pending.text(), self._sink
                self._pending = _Buffer()
            try:
                sink(text)
            except Exception:  # the page is gone, a new one attaches again
                with self._changed:
                    if self._sink is sink:
                        self._sink = None
            time.sleep(0.01)

    def resize(self, cols, rows):
        self._size = (max(20, int(cols)), max(2, int(rows)))
        self._set_window_size()

    def key_input(self, text):
        """Keys typed in the browser."""
        if "\x03" in text and not self._prompting and self._app() is None:
            self._interrupt()
            text = text.rsplit("\x03", 1)[1]
        if text and self._input is not None:
            self._input.send_text(text)

    def _interrupt(self):
        """KeyboardInterrupt in the running cell."""
        if self._thread is not None and self._thread.is_alive():
            ctypes.pythonapi.PyThreadState_SetAsyncExc(
                ctypes.c_ulong(self._thread.ident), ctypes.py_object(KeyboardInterrupt))

    def show(self):
        if self.on_show is not None:
            self.on_show()

    # -- shell --------------------------------------------------------------

    def start_shell(self, namespace, after_cell):
        """Run IPython in a thread, once per process (a page reload keeps it).
        ``after_cell()`` runs after each cell. ImportError without IPython."""
        import IPython.terminal.embed  # noqa: F401

        if self._thread is not None:
            return
        started = threading.Event()
        self._thread = threading.Thread(
            target=self._run_shell, args=(namespace, after_cell, started), daemon=True,
            name="IPythonEmbedder")
        self._thread.start()
        started.wait(10)

    def _run_shell(self, namespace, after_cell, started):
        import platform

        import IPython
        import IPython.terminal.interactiveshell as ipt
        import ngsolve
        from IPython.terminal.embed import InteractiveShellEmbed
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.application.current import get_app_session
        from prompt_toolkit.data_structures import Size
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output.vt100 import Vt100_Output
        from prompt_toolkit.styles import Style, merge_styles

        output = Vt100_Output(
            _TerminalFile(self._write_prompt), lambda: Size(rows=self._size[1], columns=self._size[0]),
            term="xterm-256color", enable_cpr=False)
        ipt.patch_stdout = self._prompt_state
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            self._context = contextvars.copy_context()
            self._session, self._input = get_app_session(), pipe
            self.shell = InteractiveShellEmbed(
                user_ns=namespace, simple_prompt=False, confirm_exit=False,
                display_completions="column",
                banner1=f"NGSolve {ngsolve.__version__}, Python {platform.python_version()}, "
                        f"IPython {IPython.__version__}\n")
            prompt = self.shell.pt_app
            prompt.completer = _completer(prompt.completer)
            prompt.style = merge_styles([prompt.style, Style.from_dict(_MENU_STYLE)])
            self.shell.events.register("post_run_cell", lambda result: after_cell())
            self._install_input()
            started.set()
            while True:  # `exit` gives a new prompt, the GUI has its own quit
                try:
                    self.shell.mainloop()
                except KeyboardInterrupt:
                    pass

    @contextmanager
    def _prompt_state(self, raw=True):
        self._sync()
        with self._state:
            self._prompting = True
            if not self._line_start:
                self.write("\n")
        try:
            yield
        finally:
            with self._state:
                self._prompting = False

    def _install_input(self):
        """``input()`` (also of pdb) asks in the console, from any thread."""
        import builtins

        from prompt_toolkit import PromptSession
        from prompt_toolkit.formatted_text import ANSI

        def read(prompt):
            return PromptSession().prompt(ANSI(prompt))

        def console_input(prompt=""):
            prompt = str(prompt)
            self.show()
            if threading.current_thread() is self._thread:
                with self._prompt_state():
                    return read(prompt)
            while (app := self._app()) is None:
                time.sleep(0.02)

            future = self._run_in_terminal(app, lambda: read(prompt), in_executor=True)
            try:
                # wakes up for the KeyboardInterrupt of a cancel
                while not future.done():
                    time.sleep(0.02)
            except KeyboardInterrupt:
                self.key_input("\x03")
                raise
            return future.result()

        builtins.input = console_input
