"""Child process of the console: stdin -> stdout, copied to stderr (the
terminal or log the GUI was started from).

Takes output without a limit: C++ code of the GUI prints while it holds the
GIL, a thread of the GUI could not empty a full pipe then. The copy also
survives a crash of the GUI."""

import os
import queue
import signal
import threading


# sent by the shell to know that everything before it was read, not copied
SYNC = b"\x1b]ngsolve-sync\x07"


def split_sync(data):
    """``data`` without a possible start of ``SYNC`` at its end, and that."""
    for n in range(min(len(SYNC) - 1, len(data)), 0, -1):
        if data.endswith(SYNC[:n]):
            return data[:-n], data[-n:]
    return data, b""


def write(fd, data):
    while data:
        data = data[os.write(fd, data):]


def main():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    chunks = queue.SimpleQueue()

    def forward():
        while (data := chunks.get()) is not None:
            try:
                write(1, data)
            except OSError:
                return

    thread = threading.Thread(target=forward, daemon=True)
    thread.start()
    rest = b""
    while True:
        try:
            data = os.read(0, 65536)
        except OSError:  # Linux: the last writer closed the pty
            data = b""
        if not data:
            break
        chunks.put(data)
        try:
            data, rest = split_sync(rest + data)
            write(2, data.replace(SYNC, b""))
        except OSError:
            pass
    chunks.put(None)
    thread.join(1)


if __name__ == "__main__":
    main()
