"""Runs a command on a terminal, answers its prompts, and returns (exit code, output)."""
import os
import pty
import re
import select
import signal
import subprocess
import time

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def clean(text):
    """Output without color codes, with in-place updates split into lines."""
    return ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "\n")


def run(argv, answers=(), env=None, timeout=60, cwd=None, close_after=None, interrupt_at=None):
    """`answers` is [(prompt text, reply)], used in order; `close_after` hangs up once that text shows.

    An `answers` with `any_order` set is looked up by prompt, and prompts it doesn't name get Enter."""
    if isinstance(argv, str):
        argv = ["bash", "-c", argv]
    master, slave = pty.openpty()
    proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, cwd=cwd, close_fds=True,
                            env=env if env is not None else dict(os.environ), start_new_session=True,
                            preexec_fn=_take_terminal)
    os.close(slave)
    out, seen, todo, any_order = b"", 0, list(answers), getattr(answers, "any_order", False)
    asked, deadline = 0, time.monotonic() + timeout
    while time.monotonic() < deadline:
        ready, _, _ = select.select([master], [], [], 0.1)
        if ready:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        elif proc.poll() is not None:
            break
        fresh = clean(out[seen:].decode("utf-8", "replace"))
        if interrupt_at and interrupt_at in fresh:
            seen = len(out)
            os.write(master, b"\x03")
        elif any_order:
            line = fresh.rsplit("\n", 1)[-1]
            if re.match(r"\s+\? .*: $", line):
                seen, asked = len(out), asked + 1
                if asked > 60:
                    break
                i = next((i for i, (prompt, _) in enumerate(todo) if prompt in line), None)
                os.write(master, ((todo.pop(i)[1] if i is not None else "") + "\n").encode())
        elif todo and todo[0][0] in fresh:
            seen = len(out)
            os.write(master, (todo.pop(0)[1] + "\n").encode())
        elif close_after and close_after in fresh:
            seen = len(out)
            os.write(master, b"\x04")
    try:
        rc = proc.wait(timeout=10 if time.monotonic() < deadline else 0.1)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        rc = -9
    os.close(master)
    return rc, out.decode("utf-8", "replace")


def _take_terminal():
    import fcntl
    import termios
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    signal.signal(signal.SIGINT, signal.SIG_DFL)
