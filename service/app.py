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

Early mutual-wait judgement (opt-in, pipe mode only):
  mutual_wait_detect=1 (alias: deadlock_detect=1)
    While the sample is still in its self-check phase, the original ready
    line timeout applies unchanged. Once the *main* process (at most one
    single-threaded helper exists; confirmation reads never time out and
    are not interrupted by signals) is observed blocked reading the
    confirmation while the received bytes do not make a complete ready
    line, and no live process that could still write keeps a write end of
    the readiness pipe (a blocked, single-threaded main holding one cannot
    produce further bytes either), no further byte can ever complete the
    ready line: the round is terminated within a one-second window and
    reported with outcome "mutual_wait", including the main PID and the
    hex of the prefix actually received.

Endpoints (GET and POST both accepted):
  /health          liveness probe
  /diagnose        run both modes, return the side-by-side comparison
  /diagnose/pipe   run only the raw-pipe mode
  /diagnose/pty    run only the compatible pty mode

Query parameters (optional, clamped to [50, 30000]):
  line_timeout_ms     how long to wait for the ready line  (default 2000)
  receipt_timeout_ms  how long to wait for the receipt     (default 2000)
  mutual_wait_detect  1/true/on/yes to enable the early mutual-wait
                      judgement in pipe mode (alias: deadlock_detect)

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
import signal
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
# Early mutual-wait judgement: once the condition is observed it must hold
# for MUTUAL_WAIT_GRACE_S before the round is declared a mutual wait. The
# poll period keeps the actual reaction comfortably inside that second.
MUTUAL_WAIT_GRACE_S = 1.0
MUTUAL_WAIT_POLL_S = 0.02
PORT = int(os.environ.get("PORT", "8080"))
TRUTHY = frozenset(("1", "true", "on", "yes"))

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


def _read_text(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return None


def _pipe_inode(link: str) -> str | None:
    """Extract the inode from a /proc/<pid>/fd/N symlink target 'pipe:[n]'."""
    if link.startswith("pipe:[") and link.endswith("]"):
        return link[6:-1]
    return None


def _has_live_children(pid: int) -> bool:
    text = _read_text(f"/proc/{pid}/task/{pid}/children")
    return bool(text and text.strip())


class MutualWaitWatcher:
    """Early mutual-wait judgement for a raw-pipe session.

    Contract relied upon (guaranteed by the exercised programs): the main
    process forks at most one helper, both are single threaded, confirmation
    reads use blocking read(2) without timeouts and no signal handler can
    interrupt them, and only these two processes hold write ends of the
    readiness pipe.

    A mutual wait is declared when, continuously for one second:
      * the main process is blocked in read(2) on the confirmation pipe;
      * the bytes received so far do not contain a complete ready line;
      * no live process (the main itself or its at-most-one helper) holds
        an open write end of the readiness pipe, or the only such end is
        held by the blocked, single-threaded main process itself.
    A blocked single-threaded process can never execute another write or
    flush, so the ready line can never be completed.
    """

    def __init__(self, main_pid: int, readiness_fd: int, confirmation_fd: int):
        self.main_pid = main_pid
        # readiness_fd belongs to this service process (its read end of the
        # readiness pipe); the sample's write end shares the same inode.
        self.readiness_inode = self._fd_inode(os.getpid(), readiness_fd)
        # confirmation_fd is the service's write end; the sample reads from
        # its own stdin (fd 0), which resolves to the same pipe inode.
        self.confirmation_inode = self._fd_inode(main_pid, 0)
        self._condition_since: float | None = None
        self.helper_pid: int | None = None
        self.last_prefix_hex: str | None = None
        self.prefix_length = 0

    @staticmethod
    def _fd_inode(pid: int, fd: int) -> str | None:
        try:
            link = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            return None
        return _pipe_inode(link)

    @staticmethod
    def _alive(pid: int) -> bool:
        if not os.path.isdir(f"/proc/{pid}"):
            return False
        status = _read_text(f"/proc/{pid}/status")
        return not (status and "\nState:\tZ" in status)

    def _find_helper(self) -> int | None:
        """Find the one (if any) child of the main process."""
        if self.helper_pid is not None:
            return self.helper_pid
        text = _read_text(f"/proc/{self.main_pid}/task/"
                          f"{self.main_pid}/children")
        if not text:
            return None
        for token in text.split():
            try:
                pid = int(token)
            except ValueError:
                continue
            if self._alive(pid):
                self.helper_pid = pid
                return pid
        return None

    def _blocked_on_confirmation(self) -> bool:
        """Main process blocked in read(2) on the confirmation pipe fd."""
        pid = self.main_pid
        stat = _read_text(f"/proc/{pid}/stat")
        if stat is None:
            return False
        # Field 3 is the state; skip the comm field which may contain spaces.
        rparen = stat.rfind(")")
        fields = stat[rparen + 2:].split()
        if not fields or fields[0] not in ("S", "D"):
            return False
        syscall = _read_text(f"/proc/{pid}/syscall")
        in_read = False
        if syscall is not None:
            head = syscall.split(None, 1)[0] if syscall.strip() else ""
            # /proc/pid/syscall prints the number on Linux (0 is read(2) on
            # every native architecture the sample images run on); accept the
            # name too in case a kernel prints it.
            in_read = head == "0" or head == "read"
        if not in_read:
            # wchan is the architecture-independent fallback.
            wchan = _read_text(f"/proc/{pid}/wchan")
            if wchan is None or "pipe_read" not in wchan:
                return False
        elif self.confirmation_inode is not None:
            args = syscall.split()
            # "read <fd> <buf> <count>" — fd is the first argument.
            try:
                fd = int(args[1], 0)
            except (IndexError, ValueError):
                fd = -1
            if self._fd_inode(pid, fd) != self.confirmation_inode:
                return False
        return True

    def _process_holds_readiness_end(self, pid: int) -> bool:
        """True if *pid* has any fd referring to the readiness pipe."""
        if self.readiness_inode is None:
            return False
        fd_dir = f"/proc/{pid}/fd"
        try:
            names = os.listdir(fd_dir)
        except OSError:
            return False
        for name in names:
            try:
                link = os.readlink(f"{fd_dir}/{name}")
            except OSError:
                continue
            if _pipe_inode(link) == self.readiness_inode:
                return True
        return False

    def _no_capable_writer_remains(self) -> bool:
        """Whether the ready line can still be completed by anyone.

        The main process is single threaded and currently blocked in
        read(2), so an fd it still holds cannot produce further bytes; only
        a *separate* live process (the at-most-one helper) keeping a write
        end could complete the line.
        """
        helper = self._find_helper()
        if helper is not None and self._alive(helper):
            if self._process_holds_readiness_end(helper):
                return False
        return True

    def check(self, prefix: bytes) -> tuple[bool, dict | None]:
        """Return (mutual_wait_declared, detail).

        detail is populated once the condition has been observed (the grace
        window is still running or has elapsed); it carries the evidence.
        """
        self.last_prefix_hex = _hex(prefix)
        self.prefix_length = len(prefix)
        condition = (
            self._alive(self.main_pid)
            and self._blocked_on_confirmation()
            and self._no_capable_writer_remains()
        )
        now = time.monotonic()
        if not condition:
            self._condition_since = None
            return False, None
        if self._condition_since is None:
            self._condition_since = now
            return False, self._detail(False, now)
        if now - self._condition_since < MUTUAL_WAIT_GRACE_S:
            return False, self._detail(False, now)
        return True, self._detail(True, now)

    def _detail(self, declared: bool, now: float) -> dict:
        return {
            "main_pid": self.main_pid,
            "helper_pid": self.helper_pid,
            "main_holds_readiness_end":
                self._process_holds_readiness_end(self.main_pid),
            "helper_holds_readiness_end": (
                self._process_holds_readiness_end(self.helper_pid)
                if self.helper_pid is not None else False),
            "readiness_pipe_inode": self.readiness_inode,
            "confirmation_pipe_inode": self.confirmation_inode,
            "received_prefix_hex": self.last_prefix_hex,
            "received_prefix_length": self.prefix_length,
            "condition_held_ms": round(
                (now - (self._condition_since or now)) * 1000.0, 1),
            "grace_ms": MUTUAL_WAIT_GRACE_S * 1000.0,
            "declared": declared,
        }


def run_session(mode: str, line_timeout_ms: float, receipt_timeout_ms: float,
                mutual_wait_detect: bool = False) -> dict:
    """Run the ELF sample once in *mode* ("pipe" or "pty") and report timings.

    The sample process is always reaped (waitpid) before this returns.
    """
    mutual_wait_detect = mutual_wait_detect and mode == "pipe"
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

    watcher = None
    if mutual_wait_detect:
        # stdout (read side in this service) == readiness pipe; stdin (write
        # side here) == confirmation pipe the sample blocks on.
        watcher = MutualWaitWatcher(
            proc.pid,
            readiness_fd=proc.stdout.fileno(),
            confirmation_fd=proc.stdin.fileno(),
        )

    report = {
        "mode": mode,
        "sample": SAMPLE_PATH,
        "pid": proc.pid,
        "outcome": None,
        "timed_out": False,
        "mutual_wait_detect": mutual_wait_detect,
        "mutual_wait": None,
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
    mutual_wait = False
    mutual_detail = None

    try:
        phase_start = t0
        while True:
            if got_line and len(receipt) >= len(EXPECTED_RECEIPT):
                break
            budget_ms = line_timeout_ms if not got_line else receipt_timeout_ms
            remaining_s = budget_ms / 1000.0 - (time.monotonic() - phase_start)
            if remaining_s <= 0:
                break
            # With the early judgement enabled, bound each select so the
            # /proc-based watcher is polled at a fixed cadence. The original
            # ready-line timeout still bounds the whole self-check phase.
            wait_s = remaining_s
            if watcher is not None:
                wait_s = min(wait_s, MUTUAL_WAIT_POLL_S)
            events = sel.select(wait_s)
            if not events:
                if watcher is not None and not got_line and not eof:
                    mutual_wait, mutual_detail = watcher.check(bytes(line_buf))
                    if mutual_wait:
                        break
                continue  # phase timeout (or another poll tick)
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
                if watcher is None or got_line:
                    break
                # All write ends are closed. Stop polling the dead fd and
                # wait out the one-second judgement via /proc instead of
                # spinning; the original timeout still bounds this phase.
                sel.unregister(read_fd)
                while True:
                    remaining_s = (line_timeout_ms / 1000.0
                                   - (time.monotonic() - phase_start))
                    if remaining_s <= 0:
                        break
                    mutual_wait, mutual_detail = watcher.check(bytes(line_buf))
                    if mutual_wait:
                        break
                    time.sleep(min(MUTUAL_WAIT_POLL_S, remaining_s))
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
            # A sample may have forked a helper (e.g. scale_helper_sample);
            # in pipe mode it shares the session group and must be taken down
            # together so an orphaned helper cannot outlive the round.
            group_kill = mode == "pipe" and _has_live_children(proc.pid)
            if group_kill:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except OSError:
                        pass
            else:
                try:
                    proc.kill()
                except OSError:
                    pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass
        # Best-effort reaping of any helper (other member of the group).
        if mode == "pipe":
            for _ in range(50):
                try:
                    done, _ = os.waitpid(-proc.pid, os.WNOHANG)
                except ChildProcessError:
                    break
                if done == 0:
                    break
                time.sleep(0.02)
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
    if mutual_wait:
        report["outcome"] = "mutual_wait"
        report["timed_out"] = False
        if mutual_detail is not None:
            report["mutual_wait"] = {
                "main_pid": mutual_detail["main_pid"],
                "helper_pid": mutual_detail["helper_pid"],
                "main_holds_readiness_end":
                    mutual_detail["main_holds_readiness_end"],
                "helper_holds_readiness_end":
                    mutual_detail["helper_holds_readiness_end"],
                "received_prefix_hex": mutual_detail["received_prefix_hex"],
                "received_prefix_length": mutual_detail["received_prefix_length"],
                "readiness_pipe_inode": mutual_detail["readiness_pipe_inode"],
                "confirmation_pipe_inode":
                    mutual_detail["confirmation_pipe_inode"],
                "condition_held_ms": mutual_detail["condition_held_ms"],
                "grace_ms": mutual_detail["grace_ms"],
            }
    elif not got_line:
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


def _mutual_wait_enabled(query: dict) -> bool:
    for name in ("mutual_wait_detect", "deadlock_detect"):
        try:
            if query[name][0].strip().lower() in TRUTHY:
                return True
        except (KeyError, IndexError):
            continue
    return False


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
                        "/diagnose/pipe": "raw-pipe run (expected: timeout; "
                                          "mutual_wait_detect=1 for early "
                                          "mutual-wait judgement)",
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
                query = parse_qs(parsed.query)
                line_ms, receipt_ms = _clamp_timeouts(query)
                detect = _mutual_wait_enabled(query)
                pipe = run_session("pipe", line_ms, receipt_ms, detect)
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
        parsed_query = parse_qs(query)
        line_ms, receipt_ms = _clamp_timeouts(parsed_query)
        detect = _mutual_wait_enabled(parsed_query)
        self._send_json(
            200, run_session(mode, line_ms, receipt_ms, detect))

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
