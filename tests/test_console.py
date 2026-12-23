"""Console without a browser, in a process of its own: it redirects stdout."""

import subprocess
import sys

_SCRIPT = r"""
import ctypes, threading, time
from ngsolve_gui import console

cons = console.install()
shown = []
cons.attach(shown.append)

def wait(text):
    end = time.time() + 20
    while text not in "".join(shown):
        assert time.time() < end, (text, "".join(shown)[-2000:])
        time.sleep(0.01)

ns = {}
cons.start_shell(ns, lambda: None)
for i in range(1, 11):  # the value stays between its Out prompt and the next prompt
    cons.key_input(f"{i}*1000\r")
    wait(f"{i}000\n")
out = "".join(shown)
assert all(out.index(f"{i}000\n") < out.index(f"{i + 1}000\n") for i in range(1, 10))

# input() of a script while the shell waits at its prompt
answer = []
script = threading.Thread(target=lambda: answer.append(input("name? ")), daemon=True)
script.start()
wait("name?")
cons.key_input("abc\r")
script.join(10)
assert answer == ["abc"]

cons.key_input("import time\rwhile True: time.sleep(0.01)\r\r")
time.sleep(0.5)
cons.key_input("\x03")
wait("KeyboardInterrupt")

# C++ code prints with the GIL held, more than a pipe takes
libc = ctypes.PyDLL(None)
for _ in range(1000):
    libc.write(1, b"x" * 999 + b"\n", 1000)
print("the end")
wait("the end")
"""


def test_console(tmp_path):
    import os

    import pytest

    pytest.importorskip("IPython")
    if sys.platform == "win32":
        pytest.skip("libc")
    run = subprocess.run([sys.executable, "-c", _SCRIPT], capture_output=True, text=True,
                         timeout=30, env=dict(os.environ, IPYTHONDIR=str(tmp_path)))
    assert run.returncode == 0, run.stdout[-3000:]
    assert "the end\n" in run.stdout  # copied to the original stdout
