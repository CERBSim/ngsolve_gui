import os
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
import numpy as np
from typing import Any, Callable, Iterable

import netgen.occ as ngocc
import ngsolve as ngs

os.environ.setdefault("MPLBACKEND", "Agg")

from .app_data import AppData
from . import console
from .registry import get_component_info
from .view.core.backends import view_target
from .workspace import identifier
from .function import FunctionComponent
from .geometry import GeometryComponent
from .mesh import MeshComponent
from .plot import PlotComponent
from ngapp.components import Component

GEOMETRY_EXTENSIONS = (".step", ".stp", ".iges", ".brep")

_appdata: AppData
_redraw_func: Callable | None = None
_workspace = None


def _file_extension_matches(path: Path, suffixes: Iterable[str]) -> bool:
    """Helper to check file endings including multi-part like .vol.gz."""
    lower_path = str(path).lower()
    return any(lower_path.endswith(suffix) for suffix in suffixes)


def _build_loader_snippet(filename: str, name: str) -> tuple[str, str]:
    """Return ``(source, compile_name)`` for a supported file.
    """
    path = Path(filename)
    ext = path.suffix.lower()
    var = identifier(path.name.split(".")[0])

    if _file_extension_matches(path, (".vol", ".vol.gz")):
        return f"""import ngsolve
{var} = ngsolve.Mesh('{filename}')
ngsolve.Draw({var}, '{name}')""", "<ngsolve_gui:mesh>"

    if ext in GEOMETRY_EXTENSIONS:
        return f"""import netgen.occ
import ngsolve
# the task manager of the main thread does not reach the script thread
with ngsolve.TaskManager():
    {var} = netgen.occ.OCCGeometry("{filename}")
ngsolve.Draw({var}, name='{name}')""", "<ngsolve_gui:geometry>"

    if ext == ".dxf":
        import importlib.util
        if importlib.util.find_spec("planex") is None:
            raise ValueError("Loading .dxf files needs planex")
        return f"""import netgen.occ
import ngsolve
import planex
{var} = planex.FromDXF("{filename}")
try:
    {var} = planex.Face({var}).ToOCCFace()
except Exception as e:
    print("No face from the DXF wires, drawing the wires only:", e)
    {var} = netgen.occ.Compound([w.ToOCCShape() for w in {var}])
with ngsolve.TaskManager():
    {var} = netgen.occ.OCCGeometry({var}, dim=2)
ngsolve.Draw({var}, name='{name}')""", "<ngsolve_gui:dxf>"

    if ext == ".pkl":
        return f"""import netgen.occ
import ngsolve, pickle
import netgen.occ
{var} = pickle.load(open("{filename}", "rb"))
if isinstance({var}, netgen.occ.TopoDS_Shape):
    with ngsolve.TaskManager():
        {var} = netgen.occ.OCCGeometry({var})
print("Loaded object of type", type({var}))
if isinstance({var}, tuple):
    ngsolve.Draw(*{var}, name='{name}')
else:
    ngsolve.Draw({var}, name='{name}')""", "<ngsolve_gui:pickle>"

    if ext == ".py":
        import tokenize
        with tokenize.open(filename) as f:
            return f.read(), str(path)

    raise ValueError(f"Unsupported file type: {ext.lstrip('.')}")


def _build_progress_stdout():
    """Build a ``sys.stdout`` proxy that renders ``\\r`` progress in place.
    """
    from prompt_toolkit.patch_stdout import StdoutProxy

    class _ProgressStdoutProxy(StdoutProxy):
        _OVERWRITE = "\x1b[1A\r\x1b[2K"

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._cur = ""  # text accumulated since the last \n or \r
            self._progress_active = False

        def _emit(self, text, is_progress):
            prefix = self._OVERWRITE if is_progress and self._progress_active else ""
            self._flush_queue.put(prefix + text + "\n")
            self._progress_active = is_progress

        def _write(self, data):
            self._cur += data
            while "\n" in self._cur:
                before, self._cur = self._cur.split("\n", 1)
                self._emit(before.rsplit("\r", 1)[-1], is_progress=False)
            if "\r" in self._cur:
                *_segments, self._cur = self._cur.split("\r")
                self._emit(_segments[-1], is_progress=True)

    return _ProgressStdoutProxy(raw=True)


# Set to the thread running the embedded IPython shell, so ``input()`` can tell
# a call from the user script apart from a call inside an interactive cell.
_shell_thread: threading.Thread | None = None
_shell = None
# terminal settings before the first shell started
_tty_settings = None


def _install_coordinated_input():
    """Make the builtin ``input()`` cooperate with a live prompt_toolkit REPL.

    The user script runs in a background thread while the embedded IPython
    shell runs its prompt_toolkit application in another. Both want the
    terminal: a plain ``input()`` from the script thread reads stdin at the
    same time the REPL issues a cursor-position request (CPR), so the CPR
    reply gets stolen, prompt_toolkit warns that the terminal "doesn't support
    CPR", and prompt/output interleave.

    When an application is running we route ``input()`` through prompt_toolkit's
    ``run_in_terminal``, scheduled on that app's event loop. That suspends the
    REPL, drains pending CPRs, detaches its input reader and puts the tty in
    cooked mode, runs the real ``input()``, then repaints the prompt.

    The tricky case is the startup race: the script often calls ``input()``
    before the shell has finished coming up, so no app is running yet. Falling
    back to a raw read there is exactly what steals the shell's startup CPR
    reply. Instead, when called from the script thread we wait for the app to
    appear, leaving the terminal untouched so its CPR handshake completes, then
    route through ``run_in_terminal``. A call from the shell thread (``input()``
    inside a cell) must not wait -- the app is deliberately idle mid-cell and
    would never appear -- so there we read directly.
    """
    import builtins

    real_input = builtins.input
    if getattr(real_input, "_ngs_coordinated", False):
        return

    def _live_app():
        from prompt_toolkit.application.current import get_app_or_none

        app = get_app_or_none()
        if app is not None and getattr(app, "loop", None) is not None and app.is_running:
            return app
        return None

    def coordinated_input(prompt=""):
        import asyncio
        import time
        from prompt_toolkit.application import run_in_terminal

        app = _live_app()
        if app is None and threading.current_thread() is not _shell_thread:
            # Startup race: the REPL is still coming up. Wait for it (instead of
            # racing its CPR handshake with a raw read) but give up eventually
            # so a missing/failed shell can't hang the script forever.
            deadline = time.monotonic() + 10.0
            while app is None and time.monotonic() < deadline:
                time.sleep(0.02)
                app = _live_app()

        if app is None:
            return real_input(prompt)

        async def _read():
            return await run_in_terminal(lambda: real_input(prompt))

        try:
            future = asyncio.run_coroutine_threadsafe(_read(), app.loop)
        except RuntimeError:
            # App's loop stopped between the check above and scheduling.
            return real_input(prompt)
        return future.result()

    coordinated_input._ngs_coordinated = True
    builtins.input = coordinated_input


@contextmanager
def _progress_patch_stdout(raw: bool = True):
    """Drop-in replacement for prompt_toolkit's ``patch_stdout``.
    """
    import sys

    proxy = _build_progress_stdout()
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout = sys.stderr = proxy
    try:
        yield
    finally:
        sys.stdout, sys.stderr = old_out, old_err
        proxy.close()


def _exec_script(code: str, script_globals: dict, finish):
    """Run the script and call ``finish``; a canceled run ends silently."""
    try:
        try:
            exec(code, script_globals)
        except (SystemExit, KeyboardInterrupt):
            pass
        except Exception:
            if not getattr(threading.current_thread(), "canceled", False):
                import traceback

                traceback.print_exc()
                if console.get() is not None:
                    console.get().show()
        finally:
            finish()
    except KeyboardInterrupt:
        # the interrupt of a cancel can arrive after the script has ended
        finish()


def start_console_shell(namespace):
    """The shell of the GUI console works in ``namespace``, if none runs yet."""
    cons = console.get()
    cons.start_shell(
        namespace, lambda: _workspace is not None and _workspace.refresh())
    if _workspace is not None:
        _workspace.add_namespace(cons.shell.user_ns)


def _launch_with_console(code, script_globals, done_event):
    def finish():
        shell = console.get().shell
        if shell is not None and shell.user_ns is not script_globals:
            shell.user_ns.update(script_globals)
            if _workspace is not None:
                _workspace.add_namespace(shell.user_ns)
        done_event.set()

    def run_script():
        _lower_thread_priority()
        _force_headless_matplotlib()
        _exec_script(code, script_globals, finish)

    start_console_shell(script_globals)
    worker = threading.Thread(target=run_script, name="PythonRunner", daemon=True)
    worker.start()
    return worker


def _launch_interactive_shell(
    code: str, script_globals: dict, app, done_event: threading.Event
) -> threading.Thread:
    """Start IPython in a background thread; clean up terminal on exit."""
    if console.get() is not None:
        return _launch_with_console(code, script_globals, done_event)

    import sys
    import termios

    if not sys.stdin.isatty():
        raise ImportError("No TTY available for IPython shell.")

    global _shell_thread, _shell, _tty_settings
    fd = sys.stdin.fileno()
    if _tty_settings is None:
        _tty_settings = termios.tcgetattr(fd)
    _install_coordinated_input()
    from IPython.terminal.embed import InteractiveShellEmbed

    # a page reload creates a new app that runs the script again: keep one shell
    reuse = _shell_thread is not None and _shell_thread.is_alive()

    def finish():
        if reuse and _shell is not None:
            _shell.user_ns.update(script_globals)
        done_event.set()

    def run_script():
        _lower_thread_priority()
        _force_headless_matplotlib()
        _exec_script(code, script_globals, finish)

    worker = threading.Thread(target=run_script, name="PythonRunner", daemon=True)
    worker.start()

    def launch_shell():
        global _shell
        import IPython.terminal.interactiveshell as ipt

        ipt.patch_stdout = _progress_patch_stdout
        _force_headless_matplotlib()
        _shell = InteractiveShellEmbed(user_ns=script_globals)
        _shell.mainloop()

    if not reuse:
        _shell_thread = threading.Thread(
            target=launch_shell, name="IPythonEmbedder", daemon=True
        )
        _shell_thread.start()

    def exit_shell():
        # the process ends with os._exit, prompt_toolkit does not clean up the terminal
        sys.__stdout__.write("\x1b[?2004l\x1b[?25h\n")
        sys.__stdout__.flush()
        sys.stderr.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, _tty_settings)

    app.on_exit(exit_shell)
    return worker


def _lower_thread_priority():
    """Lower the calling thread's scheduling priority.

    On Linux this sets per-thread niceness so the script thread yields
    CPU time more readily to the GUI / render threads.
    On Windows it uses SetThreadPriority to achieve the same effect.
    Silently ignored on platforms where it is not supported.
    """
    try:
        import sys

        if sys.platform == "win32":
            import ctypes

            THREAD_PRIORITY_BELOW_NORMAL = -1
            handle = ctypes.windll.kernel32.GetCurrentThread()
            ctypes.windll.kernel32.SetThreadPriority(
                handle, THREAD_PRIORITY_BELOW_NORMAL
            )
        else:
            import os
            import threading

            os.setpriority(
                os.PRIO_PROCESS, threading.get_native_id(), 10
            )
    except Exception:
        pass


def _force_headless_matplotlib():
    """Force matplotlib onto the headless ``Agg`` backend.
    """
    try:
        import matplotlib

        matplotlib.use("Agg", force=True)
    except Exception:
        pass


def _run_script(
    code: str, script_globals: dict, app
) -> tuple[threading.Thread, threading.Event]:
    """Run user code with optional IPython; fall back to plain exec.

    Returns ``(worker_thread, done_event)`` where *done_event* is set
    when the initial code execution finishes (or is cancelled).
    """
    done_event = threading.Event()
    try:
        thread = _launch_interactive_shell(code, script_globals, app, done_event)
    except ImportError:
        print("IPython is not installed, skipping interactive shell.")

        def _run_and_signal():
            _lower_thread_priority()
            _force_headless_matplotlib()
            _exec_script(code, script_globals, done_event.set)

        thread = threading.Thread(
            target=_run_and_signal, name="PythonRunner", daemon=True
        )
        thread.start()
    return thread, done_event


def DrawImpl(
    obj: Any,
    mesh: ngs.Mesh | ngs.Region | None = None,
    name: str | None = None,
    **kwargs,
):
    """
    Open a tab for ``obj``; the view backends (``register_backend``) decide
    the kind of tab: geometry, mesh, function, plot.

    Provide `mesh` for general coefficient functions; grid functions use their space
    mesh automatically. Returns the tab; its component is built when first shown or used.
    """
    if _workspace is not None:
        _workspace.refresh()
    data = dict(**kwargs)
    if isinstance(obj, ngs.GridFunction) and mesh is None:
        mesh = obj.space.mesh
    if mesh is not None:
        data["mesh"] = mesh
    found = view_target(obj)
    info = get_component_info(found[0]) if found is not None else None
    if info is None:
        raise TypeError(f"Unsupported object type for Draw: {type(obj)}")
    kind, data["obj"] = found
    return _appdata.draw_tab(name or kind.title(), info["cls"], data, _appdata)


def RedrawImpl(*args, **kwargs):
    if _redraw_func is not None:
        _redraw_func(*args, **kwargs)


ngs.Draw = DrawImpl
ngs.Redraw = RedrawImpl

_custom_loaders: list[Callable[[str, Any], bool]] = []


def register_file_loader(loader: Callable[[str, Any], bool]):
    """
    Register a custom file loader function.

    :param loader: A function that takes a filename and an NgApp instance,
                   and returns True if it successfully loaded the file.
    """
    _custom_loaders.append(loader)


def connect(app):
    """Draw and Redraw of scripts and the shell go to ``app``."""
    global _appdata, _redraw_func, _workspace
    _appdata = app.app_data
    _workspace = app.app_data.workspace
    _redraw_func = app.redraw


def load_file(filename, app):
    """
    Load a file and store its content in the provided AppData instance.

    :param filename: The path to the file to be loaded.
    :param app: The running application instance providing app data and redraw hooks.
    :return: ``(thread, done_event)`` tuple, or ``None`` if no loading was started.
    """
    connect(app)
    if filename is None:
        return None

    filename = str(filename)
    for loader in _custom_loaders:
        if loader(filename, app):
            return None

    path = Path(filename).resolve()
    name = path.stem
    source, compile_name = _build_loader_snippet(str(path), name)

    script_globals = {
        "__name__": "__main__",
        "__file__": str(path),
        "__builtins__": __builtins__,
    }
    script_dir = str(path.parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)

    sys.argv = [str(path)] + list(getattr(app, "script_args", None) or [])

    code = compile(source, compile_name, "exec")
    if _workspace is not None:
        _workspace.add_namespace(script_globals)
    thread, done = _run_script(code, script_globals, app)
    if _workspace is not None:
        threading.Thread(target=lambda: (done.wait(), _workspace.refresh()), daemon=True).start()
    return thread, done


def DrawBadElements(mesh: ngs.Mesh, threshold_3d=100, threshold_2d=20, intorder=4):
    from ngsolve import Norm, Inv, specialcf

    cf = Norm(specialcf.JacobianMatrix(3, 3)) * Norm(
        Inv(specialcf.JacobianMatrix(3, 3))
    )

    intrule = ngs.IntegrationRule(ngs.ET.TET, intorder)
    pnts = mesh.MapToAllElements(intrule, ngs.VOL).flatten()
    vals: np.ndarray = cf(pnts)
    n = len(intrule)
    vals = vals.reshape((-1, n))
    max_val = np.max(vals, axis=1)
    el3d_bitarray = max_val > threshold_3d

    print("maximum 3d badness:", np.max(max_val))

    cf = ngs.BoundaryFromVolumeCF(cf)
    intrule = ngs.IntegrationRule(ngs.ET.TRIG, intorder)
    pnts = mesh.MapToAllElements(intrule, ngs.BND).flatten()
    vals = cf(pnts)
    n = len(intrule)
    vals = vals.reshape((-1, n))
    max_val = np.max(vals, axis=1)
    el2d_bitarray = max_val > threshold_2d
    el2d_bitarray = None

    n3d = np.sum(el3d_bitarray) if el3d_bitarray is not None else 0
    print("Found", n3d, "bad 3D elements")
    if n3d == 0:
        print("No bad elements found.")
        return

    _appdata.add_tab(
        "Bad Elements",
        MeshComponent,
        {"obj": mesh, "el2d_bitarray": el2d_bitarray, "el3d_bitarray": el3d_bitarray},
        _appdata,
    )


ngs.DrawBadElements = DrawBadElements
