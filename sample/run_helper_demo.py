#!/usr/bin/env python3
"""
Local demonstration of scale_helper_sample without the HTTP service.

Two scenarios, both with the raw ELF from SAMPLE_PATH (default
build/scale_helper_sample) whose stdout/stdin are plain pipes:

  happy     the helper keeps a write end (after closing its own stdout),
            completes the ready line with '\\n' after 2 s; this script then
            sends OPEN and must read the receipt 02 0A 0D 00 03.
  deadlock  the helper closes its last write end and keeps self-checking.
            The main process keeps its own stdout write end, so the pipe
            never reaches EOF — yet the single-threaded main is blocked in
            read(2) and can never write another byte. This script polls
            /proc like the service: it times the instant the helper's write
            end disappears and confirms the mutual-wait condition within
            one second of it.

Run:  python3 -I sample/run_helper_demo.py
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

SAMPLE_PATH = os.environ.get(
    "SAMPLE_PATH",
    os.path.join(os.path.dirname(__file__), "..", "build", "scale_helper_sample"),
)
EXPECTED_RECEIPT = bytes((0x02, 0x0A, 0x0D, 0x00, 0x03))

try:
    sys.stdout.reconfigure(line_buffering=True)
except (AttributeError, ValueError):
    pass


def _hex(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


def _reap(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        while True:
            os.waitpid(-proc.pid, 0)
    except ChildProcessError:
        pass


def scenario(mode: str) -> bool:
    print(f"\n=== scenario: {mode} ===")
    proc = subprocess.Popen(
        [os.path.abspath(SAMPLE_PATH), mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    t0 = time.monotonic()
    try:
        prefix = os.read(proc.stdout.fileno(), 64)
        print(f"  t={_ms(t0)}ms  received prefix: {_hex(prefix)} ({prefix!r})")

        if mode == "happy":
            # Blocking read returns the rest of the ready line plus nothing
            # else until OPEN is answered; first wait for the '\n'.
            rest = proc.stdout.readline()
            print(f"  t={_ms(t0)}ms  ready line completed by helper: {rest!r}")
            assert prefix + rest == b"READY\n", "unexpected ready line"
            proc.stdin.write(b"OPEN\n")
            proc.stdin.flush()
            print(f"  t={_ms(t0)}ms  confirmation OPEN sent")
            receipt = proc.stdout.read(5)
            print(f"  t={_ms(t0)}ms  receipt: {_hex(receipt)}")
            assert receipt == EXPECTED_RECEIPT, "unexpected receipt"
            proc.wait(timeout=3)
            print(f"  main exited with {proc.returncode} — OPEN succeeded")
            return True

        # deadlock: poll /proc like the service. The main keeps its own
        # stdout write end, so the pipe never EOFs; the decisive change is
        # the helper's write end disappearing while main is blocked.
        assert prefix == b"READY", f"unexpected prefix: {prefix!r}"
        readiness_inode = os.readlink(
            f"/proc/{proc.pid}/fd/1")[len("pipe:["):-1]
        deadline = time.monotonic() + 5.0
        close_seen_at = None
        declared_at = None
        helper = None
        while time.monotonic() < deadline:
            children = open(
                f"/proc/{proc.pid}/task/{proc.pid}/children").read().split()
            helper = int(children[0]) if children else None
            helper_keeps_end = False
            if helper is not None:
                for fd in os.listdir(f"/proc/{helper}/fd"):
                    link = os.readlink(f"/proc/{helper}/fd/{fd}")
                    if link.startswith("pipe:[") and \
                            link[len("pipe:["):-1] == readiness_inode:
                        helper_keeps_end = True
            syscall = open(f"/proc/{proc.pid}/syscall").read().split()[0]
            wchan = open(f"/proc/{proc.pid}/wchan").read().strip()
            blocked = syscall == "0" and wchan == "pipe_read"
            if not helper_keeps_end:
                if close_seen_at is None:
                    close_seen_at = time.monotonic()
                if blocked:
                    declared_at = time.monotonic()
                    break
            time.sleep(0.02)
        assert close_seen_at is not None, "helper never released its write end"
        assert declared_at is not None, "mutual-wait condition never observed"
        gap_ms = (declared_at - close_seen_at) * 1000
        print(f"  t={_ms(t0)}ms  helper's last write end closed; "
              f"helper={helper} still self-checking")
        print(f"  main syscall=0 wchan=pipe_read (blocked on confirmation)")
        print(f"  mutual wait observed {gap_ms:.0f} ms after the close "
              f"(service allows a 1000 ms window)")
        assert gap_ms <= 1000.0, "judgement took longer than one second"
        return True
    except AssertionError as exc:
        print(f"  FAILED: {exc}")
        return False
    finally:
        _reap(proc)


def _ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def main() -> int:
    if not os.path.isfile(SAMPLE_PATH):
        print(f"sample not found: {SAMPLE_PATH}", file=sys.stderr)
        return 2
    ok = all((scenario("happy"), scenario("deadlock")))
    print("\nALL SCENARIOS PASSED" if ok else "\nSOME SCENARIOS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
