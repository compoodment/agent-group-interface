"""One local provider process per operation, with bounded JSON lines and a shared deadline."""

from contextlib import contextmanager, suppress
import json
import os
import selectors
import signal
import subprocess
import time


MAX_LINE = 4 * 1024 * 1024


# What each classification means, in the words people read (T24270, T24478). Only these reach the chat: provider
# output can contain secrets.
PLAIN = {
    "timeout": "its turn ran out of time",
    "exit": "its program stopped unexpectedly",
    "busy": "other work on this computer is using the slot",
    "signed_out": "it is signed out",
    "quota": "it reached a usage limit",
    "missing_session": "its saved session is missing",
    "unsupported": "its program doesn't support that request",
    "unavailable": "its program couldn't start",
    "disconnected": "the connection to its program closed",
    "invalid_response": "its program sent a reply AGI couldn't read",
    "too_large": "its program sent more than AGI accepts at once",
    "wrong_request": "its program answered a different request",
    "wrong_session": "its program answered for a different session",
    "invalid_request": "AGI sent its program a request it couldn't use",
    "incomplete": "its program stopped before finishing the turn",
    "model_unavailable": "its chosen model isn't available",
    "effort_unavailable": "its chosen reasoning effort isn't available",
    "failed": "its program reported a failure",
}


class ProviderError(OSError):
    """Only locally defined classifications reach the chat. Provider output can contain secrets."""

    def __init__(self, kind, *, operation="launch", elapsed=None):
        self.kind = kind
        self.operation = operation
        self.elapsed = elapsed
        self.exit_status = None
        message = PLAIN.get(kind, "its program failed")
        if kind == "timeout":
            stage = {"conversations/list": "listing saved conversations", "models": "listing models",
                     "session/lock": "waiting for the session", "turn": "waiting for a turn receipt"}.get(operation)
            if stage:
                message = f"timed out while {stage}"
        super().__init__(message)   # never an internal name (Codex, #24491)


class Channel:
    def __init__(self, process, deadline):
        self.process = process
        self.deadline = deadline
        self.operation = "transport"
        self.buffer = bytearray()
        for pipe in (process.stdin, process.stdout):
            os.set_blocking(pipe.fileno(), False)

    def _wait(self, pipe, event):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ProviderError("timeout")
        with selectors.DefaultSelector() as selector:
            selector.register(pipe, event)
            if not selector.select(remaining):
                raise ProviderError("timeout")

    def send(self, value):
        data = memoryview((json.dumps(value, ensure_ascii=False) + "\n").encode())
        if len(data) > MAX_LINE:
            raise ProviderError("too_large")
        while data:
            self._wait(self.process.stdin, selectors.EVENT_WRITE)
            data = data[os.write(self.process.stdin.fileno(), data):]

    def receive(self):
        while b"\n" not in self.buffer:
            if len(self.buffer) >= MAX_LINE:
                raise ProviderError("too_large")
            self._wait(self.process.stdout, selectors.EVENT_READ)
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise ProviderError("disconnected")
            self.buffer.extend(chunk)
        line, _, self.buffer = self.buffer.partition(b"\n")
        if len(line) >= MAX_LINE:
            raise ProviderError("too_large")
        try:
            result = json.loads(line.decode())
        except (ValueError, RecursionError):
            raise ProviderError("invalid_response") from None
        if not isinstance(result, dict):
            raise ProviderError("invalid_response")
        return result


@contextmanager
def channel(argv, workspace, timeout, *, env=None):
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise ValueError("Agent timeout must be between 1 and 3600 seconds")
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(argv, cwd=workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, start_new_session=True, bufsize=0)
    except OSError:
        raise ProviderError("unavailable") from None
    with process:
        failure = None
        try:
            io = Channel(process, deadline)
            try:
                yield io
            except ProviderError:
                raise
            except OSError:
                raise ProviderError("disconnected") from None
        except ProviderError as error:
            failure = error
            failure.operation = io.operation
            if failure.kind == "timeout":
                failure.elapsed = time.monotonic() - (deadline - timeout)
            raise
        finally:
            process.stdin.close()
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=max(0, min(1, deadline - time.monotonic())))
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            if failure is not None:
                failure.exit_status = process.wait()
