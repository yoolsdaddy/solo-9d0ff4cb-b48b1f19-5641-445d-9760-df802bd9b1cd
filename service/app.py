#!/usr/bin/env python3
"""
Weighing-station acquisition diagnostic API.

Why this exists: the legacy collector was moved to background operation and
its stdout was reconnected to a pipe — after which the scale-ready line
("READY") never arrived. The collector never flushes stdout, and glibc
stdout is *fully buffered* on a pipe but *line buffered* on a terminal, so
on a pipe the ready line stays inside the process while it blocks waiting
for the confirmation: a silent deadlock.

This service runs one and the same Linux ELF sample in two modes and
reports exactly what happens on the wire:

  pipe  — "原样管道":  sample stdout/stdin connected to plain pipes.
                        Expected result: the ready line never arrives
                        (outcome "timeout"); the sample process is killed
                        and reaped before the response is sent.
  pty   — "兼容试跑":  sample attached to a pseudo-terminal (raw termios,
                        so the binary receipt is not mangled). Expected
                        result: the handshake completes and the receipt is
                        02 0A 0D 00 03.

Endpoints (GET and POST both accepted):
  /health          liveness probe
  /diagnose        run both modes, return the side-by-side comparison
  /diagnose/pipe   run only the raw-pipe mode
  /diagnose/pty    run only the compatible pty mode

Query parameters (optional, clamped to [50, 30000]):
  line_timeout_ms     how long to wait for the ready line  (default 2000)
  receipt_timeout_ms  how long to wait for the receipt     (default 2000)

Environment:
  SAMPLE_PATH         path of the ELF sample   (default /app/bin/scale_sample)
  CONFIRMATION        confirmation line sent after the ready line (default OPEN)
  LINE_TIMEOUT_MS / RECEIPT_TIMEOUT_MS / PORT
"""
from __future__ import annotations

import errno
import json
import os
import pty
import selectors
import subprocess
import time
import tty
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SAMPLE_PATH = os.environ.get("SAMPLE_PATH", "/app/bin/scale_sample")
CONFIRMATION = os.environ.get("CONFIRMATION", "OPEN")
EXPECTED_RECEIPT = bytes((0x02, 0x0A, 0x0D, 0x00, 0x03))
LINE_TIMEOUT_MS = float(os.environ.get("LINE_TIMEOUT_MS", "2000"))
RECEIPT_TIMEOUT_MS = float(os.environ.get("RECEIPT_TIMEOUT_MS", "2000"))
MAX_TIMEOUT_MS = 30000.0
MAX_LINE_BYTES = 1 << 16
REAP_GRACE_S = 1.0
PORT = int(os.environ.get("PORT", "8080"))

ROOT_CAUSE = (
    "The sample never flushes stdout. glibc stdout is fully buffered on a "
    "pipe, so 'READY\\n' stays in the user-space buffer while the process "
    "blocks waiting for the confirmation — the ready line is never "
    "delivered and both sides wait forever. On a pty, stdout is line "
    "buffered, the newline flushes the ready line, and the handshake "
    "completes."
)
RECOMMENDATION = (
    "Run the collector on a pty (as the compatible mode does), or force "
    "line buffering, e.g. 'stdbuf -oL -eL <cmd>', or add fflush()/setvbuf "
    "to the collector."
)


def _hex(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


def _ms_since(t0: float) -> float:
    return round((time.monotonic() - t0) * 1000.0, 1)


def run_session(mode: str, line_timeout_ms: float, receipt_timeout_ms: float) -> dict:
    """Run the ELF sample once in *mode* ("pipe" or "pty") and report timings.

    The sample process is always reaped (waitpid) before this returns.
    """
    if mode not in ("pipe", "pty"):
        raise ValueError(f"unknown mode: {mode}")
    if not os.path.isfile(SAMPLE_PATH):
        raise FileNotFoundError(SAMPLE_PATH)
    if not os.access(SAMPLE_PATH, os.X_OK):
        raise PermissionError(f"sample not executable: {SAMPLE_PATH}")

    t0 = time.monotonic()
    master_fd = None

    if mode == "pty":
        master_fd, slave_fd = pty.openpty()
        # Raw termios on the slave: no ONLCR translation and no echo, so the
        # 5-byte binary receipt (which contains 0A and 0D) arrives verbatim.
        # libc still sees a tty, so stdout stays line buffered.
        tty.setraw(slave_fd)
        proc = subprocess.Popen(
            [SAMPLE_PATH],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave_fd)  # parent keeps only the master side
        read_fd = write_fd = master_fd
    else:
        proc = subprocess.Popen(
            [SAMPLE_PATH],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        read_fd = proc.stdout.fileno()
        write_fd = proc.stdin.fileno()

    os.set_blocking(read_fd, False)
    sel = selectors.DefaultSelector()
    sel.register(read_fd, selectors.EVENT_READ)

    report = {
        "mode": mode,
        "sample": SAMPLE_PATH,
        "pid": proc.pid,
        "outcome": None,
        "timed_out": False,
        "first_byte_at_ms": None,
        "ready_line_at_ms": None,
        "ready_line": None,
        "ready_line_hex": None,
        "confirmation": CONFIRMATION,
        "confirmation_sent": False,
        "confirmation_sent_at_ms": None,
        "receipt_hex": None,
        "receipt_length": 0,
        "receipt_matches_expected": None,
        "expected_receipt_hex": _hex(EXPECTED_RECEIPT),
        "process_reaped": False,
        "returncode": None,
        "exit_detail": None,
        "elapsed_ms": None,
        "timeouts": {"line_ms": line_timeout_ms, "receipt_ms": receipt_timeout_ms},
    }

    line_buf = bytearray()   # pending bytes of the ready line
    receipt = bytearray()    # bytes received after the ready line
    got_line = False
    eof = False
    oversized = False

    try:
        phase_start = t0
        while True:
            if got_line and len(receipt) >= len(EXPECTED_RECEIPT):
                break
            budget_ms = line_timeout_ms if not got_line else receipt_timeout_ms
            remaining_s = budget_ms / 1000.0 - (time.monotonic() - phase_start)
            if remaining_s <= 0:
                break
            if not sel.select(remaining_s):
                break  # phase timeout
            try:
                chunk = os.read(read_fd, 4096)
            except BlockingIOError:
                continue
            except OSError as exc:
                if exc.errno == errno.EIO:  # pty master: child exited
                    eof = True
                    break
                raise
            if not chunk:
                eof = True
                break

            if report["first_byte_at_ms"] is None:
                report["first_byte_at_ms"] = _ms_since(t0)

            if not got_line:
                line_buf += chunk
                nl = line_buf.find(b"\n")
                if nl < 0:
                    if len(line_buf) > MAX_LINE_BYTES:
                        oversized = True
                        break
                    continue
                got_line = True
                line_bytes = bytes(line_buf[:nl]).rstrip(b"\r")
                report["ready_line_at_ms"] = _ms_since(t0)
                report["ready_line"] = line_bytes.decode("utf-8", "replace")
                report["ready_line_hex"] = _hex(line_bytes)
                receipt += line_buf[nl + 1:]
                # Ready line complete -> send the scale-open confirmation.
                try:
                    os.write(write_fd, CONFIRMATION.encode("utf-8") + b"\n")
                    report["confirmation_sent"] = True
                    report["confirmation_sent_at_ms"] = _ms_since(t0)
                except OSError:
                    pass
                phase_start = time.monotonic()
            else:
                receipt += chunk
    finally:
        sel.close()
        # --- reap the sample process before any response is produced ---
        if proc.poll() is None and got_line:
            # Handshake path: give the sample a moment to exit on its own.
            try:
                proc.wait(timeout=REAP_GRACE_S)
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass
        report["process_reaped"] = proc.returncode is not None
        report["returncode"] = proc.returncode
        if proc.returncode is not None:
            report["exit_detail"] = (
                f"exited with code {proc.returncode}" if proc.returncode >= 0
                else f"killed by signal {-proc.returncode}"
            )
        if master_fd is not None:
            os.close(master_fd)
        if mode == "pipe":
            for stream in (proc.stdout, proc.stdin):
                try:
                    stream.close()
                except OSError:
                    pass

    # --- outcome ---
    if not got_line:
        if oversized:
            report["outcome"] = "ready_line_too_long"
        elif eof:
            report["outcome"] = "exited_before_ready_line"
        else:
            report["outcome"] = "timeout"
            report["timed_out"] = True
    elif len(receipt) >= len(EXPECTED_RECEIPT):
        report["outcome"] = "handshake_complete"
    elif eof:
        report["outcome"] = "receipt_truncated"
    else:
        report["outcome"] = "receipt_timeout"

    if receipt:
        report["receipt_hex"] = _hex(bytes(receipt))
        report["receipt_length"] = len(receipt)
        report["receipt_matches_expected"] = bytes(receipt) == EXPECTED_RECEIPT
    elif got_line:
        report["receipt_matches_expected"] = False
    report["elapsed_ms"] = _ms_since(t0)
    return report


def _clamp_timeouts(query: dict) -> tuple:
    def pick(name: str, default: float) -> float:
        try:
            value = float(query[name][0])
        except (KeyError, IndexError, TypeError, ValueError):
            return default
        return min(max(value, 50.0), MAX_TIMEOUT_MS)

    return (
        pick("line_timeout_ms", LINE_TIMEOUT_MS),
        pick("receipt_timeout_ms", RECEIPT_TIMEOUT_MS),
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "ScaleDiag/1.0"
    protocol_version = "HTTP/1.1"

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._route()

    def do_POST(self) -> None:
        self._route()

    def _route(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            if path == "/":
                self._send_json(200, {
                    "service": "scale-acquisition diagnostic API",
                    "sample": SAMPLE_PATH,
                    "endpoints": {
                        "/health": "liveness probe",
                        "/diagnose": "run pipe and pty modes, side by side",
                        "/diagnose/pipe": "raw-pipe run (expected: timeout)",
                        "/diagnose/pty": "compatible pty run (expected: handshake_complete)",
                    },
                })
            elif path == "/health":
                self._send_json(200, {
                    "status": "ok",
                    "sample": SAMPLE_PATH,
                    "sample_present": os.path.isfile(SAMPLE_PATH),
                })
            elif path == "/diagnose/pipe":
                self._run_one("pipe", parsed.query)
            elif path == "/diagnose/pty":
                self._run_one("pty", parsed.query)
            elif path == "/diagnose":
                line_ms, receipt_ms = _clamp_timeouts(parse_qs(parsed.query))
                pipe = run_session("pipe", line_ms, receipt_ms)
                compat = run_session("pty", line_ms, receipt_ms)
                self._send_json(200, {
                    "sample": SAMPLE_PATH,
                    "pipe": pipe,
                    "pty": compat,
                    "comparison": {
                        "pipe_ready_line_received": pipe["ready_line_at_ms"] is not None,
                        "pty_ready_line_received": compat["ready_line_at_ms"] is not None,
                        "pipe_confirmation_sent": pipe["confirmation_sent"],
                        "pty_confirmation_sent": compat["confirmation_sent"],
                        "pty_receipt_hex": compat["receipt_hex"],
                        "root_cause": ROOT_CAUSE,
                        "recommendation": RECOMMENDATION,
                    },
                })
            else:
                self._send_json(404, {"error": "not_found", "path": parsed.path})
        except FileNotFoundError:
            self._send_json(500, {
                "error": "sample_missing",
                "sample": SAMPLE_PATH,
                "detail": "ELF sample not found; check SAMPLE_PATH.",
            })
        except PermissionError as exc:
            self._send_json(500, {"error": "sample_not_executable", "detail": str(exc)})
        except Exception as exc:  # noqa: BLE001 - report, don't crash the server
            self._send_json(500, {"error": type(exc).__name__, "detail": str(exc)})

    def _run_one(self, mode: str, query: str) -> None:
        line_ms, receipt_ms = _clamp_timeouts(parse_qs(query))
        self._send_json(200, run_session(mode, line_ms, receipt_ms))

    def log_message(self, fmt: str, *args) -> None:
        print(f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}",
              flush=True)


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"scale-diag listening on 0.0.0.0:{PORT}  sample={SAMPLE_PATH}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
