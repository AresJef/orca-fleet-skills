# <<<ORCA_FLEET_MANAGED:ORCA_CLI_MIN_START>>>
import json
import os
import shutil
import subprocess
import sys

INHERITED_ROUTING_ENV_VARS = ("ORCA_ENVIRONMENT", "ORCA_PAIRING_CODE", "ORCA_REMOTE_PAIRING")

def sanitized_orca_env(env=None):
    source = os.environ if env is None else env
    return {k: v for k, v in source.items() if k.upper() not in INHERITED_ROUTING_ENV_VARS}

def resolve_orca_bin(env=None):
    env = os.environ if env is None else env
    name = "orca"
    if "ORCA_CLI_COMMAND" in env:
        name = env["ORCA_CLI_COMMAND"]
    elif env.get("ORCA_DEV_REPO_ROOT"):
        name = "orca-dev"
    elif sys.platform.startswith("linux") and not env.get("ORCA_TERMINAL_HANDLE"):
        name = "orca-ide"
    executable = shutil.which(name, path=env.get("PATH"))
    if not executable or (sys.platform.startswith("linux") and os.path.realpath(executable) == "/usr/bin/orca"):
        raise FileNotFoundError(f"Orca CLI unavailable: {name}")
    return executable

def run_orca_cli_minimal(args, *, timeout=30.0, env=None):
    clean = sanitized_orca_env(env)
    proc = subprocess.run([resolve_orca_bin(clean), *args], env=clean, timeout=timeout,
                          capture_output=True, encoding="utf-8", stdin=subprocess.DEVNULL)
    data = json.loads(proc.stdout)
    if proc.returncode or data.get("ok") is not True:
        raise RuntimeError(f"Orca request failed: {args[0]}")
    return data["result"]
# <<<ORCA_FLEET_MANAGED:ORCA_CLI_MIN_END>>>

import base64
import hashlib
import re
import shlex
import threading
import time
import uuid
import zlib


def discover_hosts(timeout=15.0):
    rows = run_orca_cli_minimal(["host", "list", "--json"], timeout=timeout)["hosts"]
    hosts = {}
    for row in rows:
        if row["kind"] not in ("local", "environment"):
            continue
        key = row["id"]
        if not isinstance(key, str) or not key:
            raise ValueError("Missing host id")
        if key in hosts:
            continue
        host = dict(row)
        if host.get("platform", "unknown") == "unknown":
            try:
                info = run_orca_cli_minimal(["host", "name", "--environment", key, "--json"],
                                            timeout=timeout)
                host["platform"] = info.get("platform", "unknown")
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                host["platform"] = "unknown"
        host["needs_verification"] = host["platform"] not in ("linux", "darwin", "win32", "windows")
        hosts[key] = host
    return list(hosts.values())


def run_orca_routed(args, *, environment="local", timeout=30.0):
    if not environment or not args or args[0] not in ("bot", "automations", "terminal", "worktree", "agent"):
        raise ValueError("Unsupported route")
    if any(arg.split("=")[0] in ("--environment", "--pairing-code") for arg in args):
        raise ValueError("Conflicting route")
    command = [*args, "--environment", environment]
    if "--json" not in args:
        command.append("--json")
    return run_orca_cli_minimal(command, timeout=timeout)


def list_host_bots(environment="local"):
    rows = run_orca_routed(["bot", "list"], environment=environment)["bots"]
    return [row for row in rows if row.get("id") and "client" not in row
            and "server" not in row and row.get("hostId", "local") == "local"]


def _remaining(deadline, timeout):
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if not remaining > 0:
        raise TimeoutError("Remote deadline reached")
    return min(timeout, remaining)


def select_host_worktree(environment, *, deadline=None):
    rows = run_orca_routed(["worktree", "list"], environment=environment,
                           timeout=_remaining(deadline, 30.0))["worktrees"]
    for row in rows:
        if (row.get("hostId") == "local" and row.get("id") and not row.get("isArchived")
                and not row.get("isBare") and row.get("available", True)):
            return "id:" + row["id"]
    raise RuntimeError("NO_LOCAL_WORKTREE_AVAILABLE")


class RemoteSessionTracker:
    def __init__(self):
        self.session_id = uuid.uuid4().hex
        self._lock = threading.Lock()
        self._handles = set()
        self._closed = False
        self._verified = set()
        self._errors = {}
        self._creating = 0
        self._unconfirmed_creates = []
        self._interpreters = set()
        self._changed = threading.Condition(self._lock)

    def register(self, host_id, handle):
        if not all(isinstance(value, str) and value.strip() for value in (host_id, handle)):
            raise ValueError("Missing host or terminal handle")
        with self._lock:
            key = host_id, handle
            self._verified.discard(key)
            self._handles.add(key)

    def mark_closed(self, host_id, handle):
        with self._lock:
            key = host_id, handle
            if key in self._handles:
                self._handles.remove(key)
                self._verified.add(key)

    def unverified(self):
        with self._lock:
            return sorted(self._handles)

    def expect_interpreter_cleanup(self, host_id, handle):
        """Register before launch so a concurrent sweep cannot miss the server."""
        with self._lock:
            if self._closed or (host_id, handle) not in self._handles:
                raise RuntimeError("Terminal no longer available")
            self._interpreters.add((host_id, handle))

    def mark_interpreter_clean(self, host_id, handle):
        with self._lock:
            self._interpreters.discard((host_id, handle))

    def create(self, host_id, *, shell=None, deadline=None):
        worktree = select_host_worktree(host_id, deadline=deadline)
        args = ["terminal", "create", "--worktree", worktree]
        if shell:
            args.extend(["--shell", shell])
        request_id = uuid.uuid4().hex
        with self._lock:
            if self._closed:
                raise RuntimeError("Session closed")
            self._creating += 1
        try:
            timeout = _remaining(deadline, 30.0)
            try:
                result = run_orca_routed(args, environment=host_id, timeout=timeout)
                handle = result["terminal"]["handle"]
                self.register(host_id, handle)
                return handle
            except FileNotFoundError:
                # Local executable resolution failed before dispatch.
                raise
            except BaseException as exc:
                # Losing a reply cannot prove that the host rolled back create.
                with self._lock:
                    self._unconfirmed_creates.append(dict(
                        host_id=host_id, request_id=request_id, error=type(exc).__name__))
                raise
        finally:
            with self._changed:
                self._creating -= 1
                self._changed.notify_all()

    def close(self, host_id, handle, *, deadline=None):
        key = host_id, handle
        with self._lock:
            if key not in self._handles:
                return key in self._verified
        if deadline is None:
            deadline = time.monotonic() + 5.0
        errors = []
        try:
            run_orca_routed(["terminal", "close", "--terminal", handle], environment=host_id,
                            timeout=_remaining(deadline, 30.0) / 2)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
            errors.append(f"close: {exc}")
        try:
            result = run_orca_routed(["terminal", "list"], environment=host_id,
                                     timeout=_remaining(deadline, 30.0))
            _remaining(deadline, 30.0)
            if (not isinstance(result, dict) or result.get("truncated") or result.get("limited")
                    or not isinstance(result["terminals"], list)
                    or any(not isinstance(t, dict) or not isinstance(t.get("handle"), str)
                           or not t["handle"] or t["handle"] == handle for t in result["terminals"])):
                errors.append("Terminal absence unverified")
            else:
                self.mark_closed(host_id, handle)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
            errors.append(f"list: {exc}")
        with self._lock:
            if errors:
                self._errors.setdefault(key, []).extend(errors)
            return key in self._verified

    def close_all(self, *, deadline=None):
        attempted = set()
        while True:
            with self._changed:
                self._closed = True
                pending = sorted(self._handles - attempted)
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    break
                if not pending:
                    if not self._creating:
                        break
                    self._changed.wait(remaining)
                    continue
            for index, (host_id, handle) in enumerate(pending):
                attempted.add((host_id, handle))
                if deadline is None:
                    self.close(host_id, handle)
                else:
                    now = time.monotonic()
                    if now >= deadline:
                        break
                    # Reserve a share of the cleanup window for every remaining host.
                    cutoff = now + (deadline - now) / (len(pending) - index)
                    self.close(host_id, handle, deadline=cutoff)
        with self._lock:
            errors = [dict(host_id=host, handle=handle, errors=list(messages))
                      for (host, handle), messages in sorted(self._errors.items())]
            clean = not (self._handles or self._creating or self._unconfirmed_creates
                         or self._interpreters)
            return dict(verified_clean=clean,
                        create_unverified=[dict(row) for row in self._unconfirmed_creates],
                        interpreter_unverified=sorted(self._interpreters),
                        remaining=sorted(self._handles), closed=sorted(self._verified),
                        creating=self._creating, errors=errors)


_ESCAPE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")


def strip_ansi_conpty(text):
    return _ESCAPE.sub("", text).replace("\r", "")


def read_terminal_strict(environment, handle, cursor, *, timeout=30.0, until=None,
                         max_chars=1024 * 1024, deadline=None):
    """Return (text, next cursor). A limited slice must lead to another cursor."""
    if type(cursor) is not int or cursor < 0:
        raise ValueError("Invalid starting cursor")
    cutoff = time.monotonic() + timeout
    deadline = cutoff if deadline is None else min(deadline, cutoff)
    text = ""
    while time.monotonic() < deadline:
        result = run_orca_routed(["terminal", "read", "--terminal", handle,
                                  "--cursor", str(cursor), "--limit", "1000"],
                                 environment=environment, timeout=_remaining(deadline, timeout))
        _remaining(deadline, timeout)
        term = result["terminal"]
        if (term.get("truncated") or term.get("source", "stream") != "stream"
                or term.get("handle", handle) != handle or term.get("oldestCursor", cursor) > cursor):
            raise RuntimeError("Terminal history unavailable")
        next_cursor = term["nextCursor"]
        latest = term.get("latestCursor", next_cursor)
        if type(latest) is not int or not isinstance(term.get("tail"), list):
            raise RuntimeError("Malformed terminal response")
        if (type(next_cursor) is not int or not cursor <= next_cursor <= latest
                or (term.get("limited") and next_cursor >= latest)
                or (cursor == next_cursor and (term["tail"] or latest > cursor))):
            raise RuntimeError("Non-progressing cursor")
        cursor = next_cursor
        text += "".join(term["tail"])
        if len(text) > max_chars:
            raise ValueError("Terminal response too large")
        if cursor < latest:
            continue
        plain = strip_ansi_conpty(text)
        if until is None or until(plain):
            return plain, cursor
        if term.get("status") == "exited":
            raise RuntimeError("Terminal exited without frame")
        time.sleep(_remaining(deadline, .1))
    raise TimeoutError("No complete terminal frame")


def _b64(data):
    return base64.b64encode(data).decode("ascii")


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _powershell(code):
    return "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + _b64(code.encode("utf-16le"))


def _probe_command(platform, nonce):
    # The frame tag never appears unencoded in the command echoed by the PTY.
    code = (
        "import sys,os,base64,hashlib;"
        "p=os.path.realpath(sys.executable).encode();"
        "sys.exit(1) if sys.version_info<(3,9) or b'windowsapps' in p.lower() else None;"
        f"print('{nonce}OK'+base64.b64encode(p).decode()+'.'+hashlib.sha256(p).hexdigest())"
    )
    probe = "exec(__import__('base64').b64decode('" + _b64(code.encode()) + "'))"
    if platform in ("windows", "win32"):
        return _powershell(r"""
foreach ($name in 'py','python','python3') {
  foreach ($candidate in Get-Command $name -All -CommandType Application -ErrorAction SilentlyContinue) {
    if ($candidate.Path -match '\\WindowsApps\\') { continue }
    $opts = @()
    if ($name -eq 'py') { $opts = @('-3') }
    & $candidate.Path @opts -I -B -S -c "PROBE"
    if ($LASTEXITCODE -eq 0) { exit 0 }
  }
}
Write-Output 'MISSING'
""".replace("PROBE", probe).replace("MISSING", nonce + "MISS"))
    # A single quoted sh invocation also works from fish.
    script = """
for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3)" "$(command -v python)"
do
  case "$candidate" in /*) ;; *) continue ;; esac
  [ -x "$candidate" ] || continue
  if [ "$(uname -s)" = Darwin ] && [ "$candidate" -ef /usr/bin/python3 ]; then
    xcode-select -p >/dev/null 2>&1 || continue
  fi
  "$candidate" -I -B -S -c "$1" && exit 0
done
printf '%s%s\\n' "$2" MISS
"""
    return "sh -c " + shlex.quote(script) + " _ " + shlex.quote(probe) + " " + nonce


# This program runs in one isolated interpreter. Binary response data never goes
# directly to the terminal. Each requested page fits within bounded scrollback.
_SERVER = r'''
import base64, contextlib, hashlib, io, json, os, subprocess, sys, tempfile

nonce = sys.argv[1]
limit = 16 * 1024 * 1024
page_size = 57 * 100  # 7,600 base64 characters

def digest(value):
    return hashlib.sha256(value).hexdigest()

def frame(value):
    line = nonce + value + nonce
    for offset in range(0, len(line), 76):
        print(line[offset:offset+76], flush=True)

class Buffer(io.BytesIO):
    def write(self, value):
        if self.tell() + len(value) > limit:
            raise ValueError("Output exceeds 16 MiB")
        return super().write(value)

def execute(script, request, path):
    if path and path.endswith(".zip"):
        return subprocess.run([sys.executable, "-I", "-B", path, *request["args"]],
                              input=base64.b64decode(request["stdin"]), stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, check=True).stdout
    saved = sys.argv, sys.stdin, sys.modules["__main__"]
    output = Buffer()
    module = type(sys)("__main__")
    module.__file__ = path or "<stdin>"
    try:
        sys.modules["__main__"] = module
        sys.argv = [module.__file__, *request["args"]]
        sys.stdin = io.TextIOWrapper(io.BytesIO(base64.b64decode(request["stdin"])), encoding="utf-8")
        stream = io.TextIOWrapper(output, encoding="utf-8", write_through=True)
        with contextlib.redirect_stdout(stream):
            try:
                exec(compile(script, module.__file__, "exec"), vars(module))
            except SystemExit as exc:
                if exc.code not in (0, None):
                    raise
        return output.getvalue()
    finally:
        sys.argv, sys.stdin, sys.modules["__main__"] = saved

def serve():
    directory = None
    script = path = response = None
    try:
        frame("READY")
        while True:
            command = input()
            if command == "Q":
                break
            if command.startswith("P "):
                index = int(command[2:])
                block = response[index*page_size:(index+1)*page_size]
                page = base64.b64encode(block).decode()
                print(nonce + "PAGE" + str(index))
                for start in range(0, len(page), 76):
                    print(page[start:start+76])
                frame("END")
                continue
            kind, count, expected = command.split()
            raw = base64.b64decode("".join(input() for _ in range(int(count))), validate=True)
            if digest(raw) != expected:
                raise ValueError("Input integrity failure")
            if kind == "CALL":
                response = None
                try:
                    response = execute(script, json.loads(raw), path)
                    if len(response) > limit:
                        raise ValueError("Response too large")
                    size = 4 * ((len(response) + 2) // 3)
                    frame("SIZE" + str(size) + "." + digest(response))
                except (Exception, SystemExit):
                    response = None
                    frame("ERROR")
            elif script is None and kind in ("MEM", "ZIP", "GOV", "FILE"):
                script = raw
                if kind != "MEM":
                    directory = tempfile.TemporaryDirectory(prefix="orca-" + nonce + "-")
                    filename = {"ZIP":"pkg.zip", "GOV":"_target_ops.py", "FILE":"probe.py"}[kind]
                    path = os.path.join(directory.name, filename)
                    with open(path, "xb") as file:
                        file.write(raw)
                frame("ACK" + digest(raw))
            else:
                raise ValueError("Invalid command")
    finally:
        if directory is not None:
            directory.cleanup()
    frame("BYE")

serve()
'''


class RemoteHostSession:
    """One terminal per host and phase. Calls accept bytes and return stdout bytes."""
    def __init__(self, environment, platform, target_ops=None, *, tracker=None,
                 timeout=60.0, shell=None, deadline=None):
        self.environment = environment
        self.platform = platform
        self.target_ops = target_ops
        self.tracker = tracker or RemoteSessionTracker()
        self.timeout = timeout
        self.deadline = deadline
        self.shell = shell
        self.nonce = uuid.uuid4().hex
        self.handle = None
        self.cursor = 0
        self.ready = False
        self.uploaded = False
        self.cleanup = None

    def _send(self, line):
        run_orca_routed(["terminal", "send", "--terminal", self.handle, "--text", line, "--enter"],
                        environment=self.environment, timeout=_remaining(self.deadline, self.timeout))
        _remaining(self.deadline, self.timeout)

    def _read(self, until=None):
        options = {} if self.deadline is None else {"deadline": self.deadline}
        text, self.cursor = read_terminal_strict(
            self.environment, self.handle, self.cursor,
            timeout=_remaining(self.deadline, self.timeout), until=until, **options)
        _remaining(self.deadline, self.timeout)
        return text

    def _wait(self, pattern):
        regex = re.compile(self.nonce + pattern)
        def match(text):
            return regex.search(re.sub(r"\s+", "", text))
        return match(self._read(match))

    def open(self):
        if self.handle or self.cleanup or self.platform not in ("darwin", "linux", "windows", "win32"):
            raise ValueError("Invalid session or unknown platform")
        windows = self.platform in ("windows", "win32")
        shell = self.shell or ("powershell.exe" if windows else None)
        options = {} if self.deadline is None else {"deadline": self.deadline}
        self.handle = self.tracker.create(self.environment, shell=shell, **options)
        try:
            self._read()
            self._send(_probe_command(self.platform, self.nonce))
            found = self._wait(r"(?:MISS|OK([A-Za-z0-9+/=]+)\.([0-9a-f]{64}))")
            if not found[1]:
                raise RuntimeError("REMOTE_PYTHON_UNAVAILABLE")
            path = base64.b64decode(found[1], validate=True)
            if _hash(path) != found[2]:
                raise ValueError("Interpreter frame damaged")
            self.python_exe = path.decode()
            code = _b64(zlib.compress(_SERVER.encode()))
            bootstrap = "import zlib,base64;exec(zlib.decompress(base64.b64decode('" + code + "')))"
            if windows:
                # Resolve the path once. cmd and PowerShell both accept this launcher.
                launch = ("$py=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('"
                          + found[1] + "')); & $py -I -B -S -u -c \"" + bootstrap + "\" " + self.nonce)
                command = _powershell(launch)
            else:
                command = " ".join(map(shlex.quote, [self.python_exe, "-I", "-B", "-S", "-u",
                                                     "-c", bootstrap, self.nonce]))
            self.tracker.expect_interpreter_cleanup(self.environment, self.handle)
            self._send(command)
            self._wait("READY" + self.nonce)
            self.ready = True
            if self.target_ops is not None:
                self.upload("GOV", self.target_ops)
            return self
        except BaseException:
            self.close()
            raise

    def _transfer(self, kind, data):
        _remaining(self.deadline, self.timeout)
        encoded = _b64(data)
        chunks = [encoded[i:i+76] for i in range(0, len(encoded), 76)]
        self._send(f"{kind} {len(chunks)} {_hash(data)}")
        for start in range(0, len(chunks), 6):
            self._send("\n".join(chunks[start:start+6]))
            # Drain input echo during long uploads, before the last batch can produce a reply.
            if start and start % 120 == 0 and start + 6 < len(chunks):
                self._read()

    def upload(self, kind, data):
        if kind not in ("MEM", "FILE", "ZIP", "GOV") or not self.ready or self.uploaded:
            raise ValueError("Invalid upload")
        self.uploaded = True
        self._transfer(kind, data)
        self._wait("ACK" + _hash(data) + self.nonce)

    def call(self, stdin=b"", *, args=()):
        if not self.ready or not self.uploaded:
            raise RuntimeError("No live interpreter")
        payload = json.dumps(dict(args=list(args), stdin=_b64(stdin))).encode()
        self._transfer("CALL", payload)
        result = self._wait(r"(?:ERROR|SIZE(\d+)\.([a-f0-9]{64}))" + self.nonce)
        if not result[1]:
            raise RuntimeError("Remote operation failed; check transaction status before retry")
        size = int(result[1])
        if size > 4 * ((16 * 1024 * 1024 + 2) // 3):
            raise ValueError("Excessive result length")
        pages = []
        for index in range((size + 7599) // 7600):
            self._send(f"P {index}")
            page = self._wait(f"PAGE{index}([A-Za-z0-9+/=]*?)" + self.nonce + "END" + self.nonce)
            pages.append(page[1])
        encoded = "".join(pages)
        value = base64.b64decode(encoded, validate=True)
        if len(encoded) != size or _hash(value) != result[2]:
            raise ValueError("Response integrity failure")
        return value

    def request(self, op, **fields):
        return json.loads(self.call(json.dumps(dict(fields, op=op)).encode()))

    def tx_status(self, tx_id):
        return self.request("tx_status", tx_id=tx_id)

    def close(self):
        if not self.handle:
            return self.cleanup
        acknowledged = False
        error = None
        # Give the interpreter a separate grace period. Terminal close and
        # verification then have their own five-second budget in tracker.close.
        work_deadline, work_timeout = self.deadline, self.timeout
        self.deadline = time.monotonic() + 2.0
        try:
            if self.ready:
                self._send("Q")
                self.timeout = _remaining(self.deadline, self.timeout)
                self.deadline = None
                self._wait("BYE" + self.nonce)
                self.tracker.mark_interpreter_clean(self.environment, self.handle)
                acknowledged = True
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
            error = str(exc)
        finally:
            self.deadline, self.timeout = work_deadline, work_timeout
            closed = self.tracker.close(self.environment, self.handle)
            self.cleanup = dict(verified_clean=closed and acknowledged, terminal_closed=closed,
                                interpreter_clean=acknowledged, interpreter_error=error)
            self.handle = None
            self.ready = False
        return self.cleanup

    __enter__ = open

    def __exit__(self, exc_type, exc, traceback):
        cleanup = self.close()
        if exc_type is None and not cleanup["verified_clean"]:
            raise RuntimeError("Remote cleanup unverified")


def run_memory_zip_dispatch(environment, platform, zip_bytes, *, args=(), stdin=b"",
                            deadline=None, tracker=None, **options):
    with RemoteHostSession(environment, platform, deadline=deadline, tracker=tracker, **options) as session:
        session.upload("ZIP", zip_bytes)
        return session.call(stdin, args=args)


def run_diskless_stdin_paged(environment, platform, script, *, stdin=b"", args=(),
                              use_temp_script=False, **options):
    """The caller must explicitly select the fallback before dispatch. Never replay writes."""
    with RemoteHostSession(environment, platform, **options) as session:
        session.upload("FILE" if use_temp_script is True else "MEM", script)
        return session.call(stdin, args=args)
