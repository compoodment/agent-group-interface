"""Shared newline-delimited MCP transport for AGI's native clients."""

import json
import os
import select
import subprocess
import sys
import threading
import time
from pathlib import Path

SUPPORTED = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
MAX_REQUEST = 8 * 1024 * 1024


def tool(name, description, properties=None, required=()):
    schema = dict(type='object', properties=properties or {}, required=list(required),
                  additionalProperties=False)
    return dict(name=name, description=description, inputSchema=schema)


def code_stamp():
    """AGI's code as it is on disk now: every module, by size and change time."""
    root = Path(__file__).resolve().parent
    stamps = []
    for path in sorted(root.rglob("*.py")):
        try:
            info = path.stat()
        except OSError:                     # renamed away mid-merge: counts as changing
            continue
        stamps.append((str(path), info.st_mtime_ns, info.st_size))
    return tuple(stamps)


def imports_cleanly(module, *, timeout=15):
    """Whether the code on disk now starts: a merge that broke it must not take a running server down with it."""
    return _probe_import(module, timeout=timeout) == "ok"


def _probe_import(module, *, timeout=15):
    """Return 'ok', 'timeout', or 'failed' for importing `module` in a fresh Python process."""
    root = Path(__file__).resolve().parent.parent
    try:
        result = subprocess.run([sys.executable, "-P", "-c", f"import {module}"], cwd=root, timeout=timeout,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        return "ok" if result.returncode == 0 else "failed"
    except subprocess.TimeoutExpired:
        return "timeout"
    except (OSError, subprocess.SubprocessError):
        return "failed"


class StdioServer:
    # Staying current (T25124; the channel's way since #5588): a client keeps this process for days, so between
    # requests a server that names its module checks AGI's code, and once a change has settled and imports, it
    # replaces itself with the new code on the same pipes. Input is read into its own buffer, every complete line
    # is answered first and a reload only happens with nothing buffered, so no request is lost or answered twice.
    RELOAD_MODULE = None                # the module to re-run, e.g. "agi.codex_mcp"; None never reloads
    NOTIFY_LIST_CHANGED = True          # SSH clients omit listChanged so no unsolicited notice hits the pipe
    CODE_CHECK_S = float(os.environ.get("AGI_MCP_CODE_CHECK_S", 5))
    SETTLE_CODE = float(os.environ.get("AGI_MCP_SETTLE_CODE_S", 5))
    IMPORT_TIMEOUT_S = float(os.environ.get("AGI_MCP_IMPORT_TIMEOUT_S", 15))

    def __init__(self, output, tools, *, name, version, instructions, experimental=None,
                 fallback=SUPPORTED[0], require_version=True):
        self.output = sys.stdout if output is None else output
        self._write_lock = threading.Lock()
        # a server that reloaded itself was initialized by the client already; it won't be asked again
        self._resumed = os.environ.pop("AGI_MCP_RESUMED", None) == "1"
        self.initialized = self._resumed
        self.tools = tools
        self._tool_names = {description['name'] for description in tools}
        self._fallback = fallback
        self._require_version = require_version
        # a server that reloads itself may come back with different tools, and says so (Codex, #25132)
        list_changed = self.RELOAD_MODULE is not None and self.NOTIFY_LIST_CHANGED
        capabilities = {'tools': {'listChanged': True} if list_changed else {}}
        if experimental is not None:
            capabilities['experimental'] = experimental
        self._handshake = dict(capabilities=capabilities, serverInfo=dict(name=name, version=version),
                               instructions=instructions)

    def send(self, message):
        data = json.dumps(message, separators=(',', ':'), allow_nan=False) + '\n'
        with self._write_lock:
            self.output.write(data)
            self.output.flush()

    def error(self, ident, code, message):
        self.send(dict(jsonrpc='2.0', id=ident, error=dict(code=code, message=message)))

    def on_initialized(self):
        """Start any provider-specific notifications after the handshake."""

    def handle(self, message):
        if not isinstance(message, dict) or message.get('jsonrpc') != '2.0' or not isinstance(message.get('method'), str):
            return self.error(None, -32600, 'Invalid request')
        method = message['method']
        if 'id' not in message:
            if self.initialized and method == 'notifications/initialized':
                self.on_initialized()
            return
        ident = message['id']
        if type(ident) not in (str, int):
            return self.error(None, -32600, 'Invalid request id')
        if isinstance(ident, str):
            try:
                ident.encode('utf-8')
            except UnicodeEncodeError:
                return self.error(None, -32600, 'Invalid request id')
        params = message.get('params', {})
        if not isinstance(params, dict):
            return self.error(ident, -32602, 'Params must be an object')
        if method == 'initialize':
            asked = params.get('protocolVersion')
            if self._require_version and not isinstance(asked, str):
                return self.error(ident, -32602, 'Missing protocolVersion')
            self.initialized = True
            value = dict(self._handshake, protocolVersion=asked if asked in SUPPORTED else self._fallback)
        elif method == 'ping':
            value = {}
        elif not self.initialized:
            return self.error(ident, -32002, 'Initialize first')
        elif method == 'tools/list':
            if params.get('cursor'):
                return self.error(ident, -32602, 'Invalid tools cursor')
            value = dict(tools=self.tools)
        elif method == 'tools/call':
            name = params.get('name')
            if not isinstance(name, str) or name not in self._tool_names:
                return self.error(ident, -32602, 'Unknown tool')
            arguments = params.get('arguments')
            text, failed = self.call_tool(name, {} if arguments is None else arguments)
            value = dict(content=[dict(type='text', text=text)], isError=failed)
        else:
            return self.error(ident, -32601, 'Method not found')
        self.send(dict(jsonrpc='2.0', id=ident, result=value))

    def serve(self, source=None):
        if source is None and self.RELOAD_MODULE is not None:
            return self._serve_reloading()
        source = sys.stdin.buffer if source is None else source
        while raw := source.readline(MAX_REQUEST + 1):
            if len(raw) > MAX_REQUEST:
                self.error(None, -32700, 'Request too large')
                return
            if not raw.strip():
                continue
            try:
                message = json.loads(raw.decode('utf-8') if isinstance(raw, bytes) else raw)
            except (ValueError, RecursionError):
                self.error(None, -32700, 'Parse error')
                continue
            self.handle(message)

    def can_reload(self):
        """Whether this server may replace itself now. Subclasses may refuse when superseded."""
        return True

    def _serve_reloading(self):
        fd, buffer = sys.stdin.fileno(), b""
        stamp, changed_at = code_stamp(), None
        timeout_retried = None
        next_check = time.monotonic() + self.CODE_CHECK_S
        if self._resumed and self.NOTIFY_LIST_CHANGED:
            self.send(dict(jsonrpc="2.0", method="notifications/tools/list_changed"))

        def check_reload():
            nonlocal stamp, changed_at, timeout_retried, next_check
            now = time.monotonic()
            next_check = now + self.CODE_CHECK_S
            now_stamp = code_stamp()
            if now_stamp != stamp:      # still changing (a merge writes file by file): wait for it to settle
                stamp, changed_at, timeout_retried = now_stamp, now, None
            elif changed_at is not None and now - changed_at >= self.SETTLE_CODE:
                changed_at = None
                if not self.can_reload():
                    return
                outcome = _probe_import(self.RELOAD_MODULE, timeout=self.IMPORT_TIMEOUT_S)
                if outcome == "ok":
                    if not self.can_reload():   # re-check after probe (e.g. superseded during probe)
                        return
                    try:
                        self._restart()
                    except OSError as error:
                        print(f"{type(self).__name__}: failed to reload {self.RELOAD_MODULE}: {error}",
                              file=sys.stderr, flush=True)
                elif outcome == "timeout":
                    if timeout_retried != stamp:
                        timeout_retried = stamp
                        changed_at = now        # retry at most once for this stamp
                        print(f"{type(self).__name__}: import probe for {self.RELOAD_MODULE} timed out; "
                              f"will retry once", file=sys.stderr, flush=True)
                    else:
                        print(f"{type(self).__name__}: import probe for {self.RELOAD_MODULE} timed out again; "
                              f"staying on the running version", file=sys.stderr, flush=True)
                else:
                    # a merge that doesn't start must not strand a server silently (#25189): say so, and stay
                    print(f"{type(self).__name__}: new {self.RELOAD_MODULE} doesn't import; "
                          f"staying on the running version", file=sys.stderr, flush=True)

        while True:
            while b"\n" not in buffer:
                wait = max(0.0, min(self.CODE_CHECK_S, next_check - time.monotonic()))
                ready, _, _ = select.select([fd], [], [], wait)
                if ready:                   # input, or the client closing, always comes before a reload
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        return
                    buffer += chunk
                    # the limit is per request: the unfinished line on its own (Codex, #25132)
                    if len(buffer) - buffer.rfind(b"\n") - 1 > MAX_REQUEST:
                        self.error(None, -32700, 'Request too large')
                        return
                    continue
                if buffer:                  # half a request read: never reload under it
                    next_check = time.monotonic() + self.CODE_CHECK_S
                    continue
                check_reload()
            raw, buffer = buffer.split(b"\n", 1)
            if len(raw) + 1 > MAX_REQUEST:   # each request with its newline, as readline's cap counted it
                self.error(None, -32700, 'Request too large')
                return
            if not raw.strip():
                continue
            try:
                message = json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError):
                self.error(None, -32700, 'Parse error')
                continue
            self.handle(message)             # a call runs to its answer before the loop can reload
            if not buffer and time.monotonic() >= next_check:
                check_reload()

    def _restart_env(self):
        return dict(os.environ, AGI_MCP_RESUMED="1" if self.initialized else "0")

    def _restart(self):
        with self._write_lock:              # never part-way through a write
            sys.stdout.flush()
            os.execve(sys.executable, [sys.executable, *sys.orig_argv[1:]], self._restart_env())
