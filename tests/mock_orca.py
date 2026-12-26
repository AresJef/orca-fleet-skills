"""Offline Orca shim. Configure state and one-based call faults in a JSON file.

Each fault may specify fail/delay before dispatch, lost/delay_after after dispatch,
a replacement result, a shallow result patch, or persistent automation changes
(row) and omissions (drop). Calls include failed requests. Use one file per test.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import time


@contextmanager
def exclusive_handle(path):
    import ctypes

    kernel = ctypes.windll.kernel32
    create = kernel.CreateFileW
    create.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                       ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    create.restype = ctypes.c_void_p
    handle = create(str(path), 0x80000000, 0, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError()
    try:
        yield
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def scenario():
    return dict(
        calls=[], faults={}, automations={}, terminals={}, runs=[], trigger_options={},
        hosts=[dict(kind="local", id="local", machineName="fixture", platform="darwin"),
               dict(kind="environment", id="remote", platform="unknown"),
               dict(kind="environment", id="remote", platform="linux"),
               dict(kind="ssh", id="ssh"), dict(kind="wsl", id="wsl")],
        names={"remote": dict(name="remote", platform="windows")},
        bots=[dict(id="bot", hostId="local"), dict(id="proxy", client={}),
              dict(id="other", server={}), dict(id="away", hostId="remote")],
        worktrees=[dict(id=name, identity=dict(key=name), hostId=host, projectId="project" if host == "local" else "away",
                        projectHostSetupId="target", repoId="repo", path="/work/" + name, branch="main")
                   for name, host in (("away", "remote"), ("here", "local"))],
        bot_ids={"fixture-bot": "bot"}, targets={}, orphanCount=0, truncated=False)


def install(path, state=None):
    """Return environment overrides for an isolated subprocess or patch.dict."""
    path = Path(path).absolute()
    path.write_text(json.dumps(state if state is not None else scenario()), encoding="utf-8")
    shim = path.with_suffix(".cmd" if os.name == "nt" else ".py")
    script = Path(__file__).absolute()
    if os.name == "nt":
        body = f'@"{sys.executable}" -I -B "{script}" %*\n'
    else:
        command = shlex.join([sys.executable, "-I", "-B", str(script)])
        body = f'#!/bin/sh\nexec {command} "$@"\n'
    shim.write_bytes(body.encode())
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    return {"ORCA_CLI_COMMAND": str(shim), "MOCK_ORCA_STATE": str(path)}


def automation(state, action, args, option, fault):
    rows = state["automations"]
    if action == "create" and state.pop("lose_create", False):
        fault["lost"] = True
    if action == "show" and rows[args[2]].get("enabled"):
        fault.update(state.pop("on_enabled_show", {}))
        if state.get("fault_after_enable") == "lost":
            raise SystemExit(1)
        if state.get("fault_after_enable"):
            rows[args[2]]["agentId"] = "third"
    if action == "list":
        summaries = [{key: value for key, value in row.items()
                      if key not in ("executionTargetId", "executionTargetType")} for row in rows.values()]
        return dict(automations=summaries, truncated=state["truncated"],
                    orphanCount=state["orphanCount"])
    if action == "runs":
        if args[2:3] != ["--id"] or option("--id") not in rows:
            raise ValueError("Unknown command")
        start = int(option("--cursor", "0"))
        end = start + int(option("--limit", "20"))
        runs = state["runs"]
        return dict(runs=runs[start:end], nextCursor=str(end) if end < len(runs) else None)
    if action == "trigger-options":
        return state["trigger_options"]
    if action == "create":
        identifier = f'auto-{len(state["calls"])}'
        row = dict(id=identifier, enabled="--disabled" not in args)
        if "--bot" in args:
            row["bot"] = dict(botId=state["bot_ids"][option("--bot")],
                              runsIn=option("--runs-in"), resultsTo=option("--results-to"))
        else:
            row.update(agentId=option("--provider"), workspaceMode="new_per_run")
            if "--workspace" in args:
                row.update(workspaceMode="existing", workspaceId=option("--workspace").removeprefix("id:"))
            row.update(state["targets"])
        rows[identifier] = row
    else:
        identifier = args[2]
        row = rows[identifier]
    if action in ("create", "edit"):
        for field, flag in (("name", "--name"), ("prompt", "--prompt"),
                            ("rrule", "--trigger"), ("timezone", "--timezone")):
            if flag in args:
                row[field] = option(flag)
        if "--precheck" in args:
            row["precheck"] = dict(command=option("--precheck"),
                                   timeoutSeconds=int(option("--precheck-timeout")))
        if "--enabled" in args or "--disabled" in args:
            row["enabled"] = "--enabled" in args
    elif action == "remove":
        del rows[identifier]
    elif action != "show":
        raise ValueError(action)
    row.update(fault.get("row", {}))
    for key in fault.get("drop", []):
        row.pop(key, None)
    if action not in ("create", "show"):
        row = {key: value for key, value in row.items()
               if key not in ("executionTargetId", "executionTargetType")}
    return {"automation": row}


def terminal(state, action, option, host):
    terms = state["terminals"]
    if action == "list":
        return dict(terminals=[t for t in terms.values() if t["hostId"] == host])
    if action == "create":
        handle = f'term-{len(state["calls"])}'
        terms[handle] = dict(handle=handle, hostId=host, text=state.get("banner", ""))
        return {"terminal": terms[handle]}
    handle = option("--terminal")
    term = terms[handle]
    if term["hostId"] != host:
        raise ValueError(host)
    if action == "close":
        del terms[handle]
    elif action == "send":
        text = option("--text")
        if state.get("wrap"):
            text = "\r\n".join(text[i:i+80] for i in range(0, len(text), 80))
        if state.get("ansi"):
            text = "\x1b[32m" + text + "\x1b[0m"
        term["text"] += text
    elif action == "read":
        start = int(option("--cursor"))
        text = term["text"]
        end = min(len(text), start + int(option("--limit", "1000")))
        return dict(terminal=dict(handle=handle, nextCursor=end, latestCursor=len(text),
                                  limited=end < len(text), tail=[text[start:end]] if start < end else []))
    else:
        raise ValueError(action)
    return {}


def dispatch(state, args, fault):
    def option(key, default=None):
        return args[args.index(key) + 1] if key in args else default

    host = option("--environment", "local")
    group, action = args[:2]
    if group == "agent" and action == "installed":
        return dict(agents=[dict(id="fixture", name="Fixture", default=True)])
    if group == "agent" and action == "list":
        return dict(agents=[dict(sessionId="session", name="Fixture")])
    if group == "bot" and action == "tools":
        if args[2:3] != ["--bot"] or option("--bot") not in state["bot_ids"]:
            raise ValueError("Unknown command")
        schema = dict(properties=dict(max_tokens=dict(type="integer")))
        return dict(tools=[dict(name="summarize", parameters=schema)])
    if group == "plugin" and action == "update":
        if args[2] == "b":
            raise SystemExit(state.get("plugin_exit", 3))
        return dict(updated=True)
    if group == "plugin" and action == "list":
        return dict(plugins=[dict(pluginKey=k, version="1") for k in ("a", "b")])
    if group == "skills" and action == "installed":
        return dict(skills=[dict(id="demo", name="demo", description="", providers=["codex"],
                                 sourceKind="home", sourceLabel="home")])
    if group == "skills" and action == "update":
        flags = iter(args[2:])
        names = []
        for flag in flags:
            if flag == "--skill":
                name = next(flags, "")
                if not name or name.startswith("-"):
                    raise ValueError("Unknown command")
                names.append(name)
            elif flag not in ("--all", "--dry-run", "--json"):
                raise ValueError("Unknown command")
        if bool(names) == ("--all" in args):
            raise ValueError("Unknown command")
        digest = hashlib.sha256(b"Y").hexdigest()
        path = Path(os.environ["MOCK_ORCA_STATE"]).parent / ".agents/skills/demo"
        operation = dict(path=str(path), role="shared", kind="keep" if state.get("updated") else "update")
        item = dict(name="demo", digest=digest, ops=[operation])
        selected = not names or "demo" in names
        executed = "--dry-run" not in args
        if executed and selected:
            path.mkdir(parents=True, exist_ok=True)
            (path / "SKILL.md").write_bytes(b"Y")
            state["updated"] = True
        return dict(executed=executed, scope="global", planDigest=digest,
                    plan=dict(skills=[item] if selected else []),
                    notInstalled=[name for name in names if name != "demo"])
    if group == "host" and action == "name":
        return state["names"][host]
    if group in ("host", "bot", "worktree") and action == "list":
        key = group + "s"
        return {key: state.get("by_host", {}).get(host, {}).get(key, state[key])}
    if group == "automations":
        return automation(state, action, args, option, fault)
    if group == "terminal":
        return terminal(state, action, option, host)
    raise ValueError(args)


def main():
    path = Path(os.environ["MOCK_ORCA_STATE"])
    # Concurrent discovery calls share the call journal. Keep read-modify-write
    # together so a peer cannot observe truncated JSON or lose a recorded call.
    with path.with_suffix(".lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        return run_call(path)


def run_call(path):
    state = json.loads(path.read_text(encoding="utf-8"))
    args = sys.argv[1:]
    keys = ("ORCA_ENVIRONMENT", "ORCA_PAIRING_CODE", "ORCA_REMOTE_PAIRING", "ORCA_CLI_COMMAND")
    state["calls"].append(dict(args=args, env={k: os.environ[k] for k in keys if k in os.environ}))
    fault = state["faults"].get(str(len(state["calls"])), {})
    path.write_text(json.dumps(state), encoding="utf-8")
    time.sleep(fault.get("delay", 0))
    if fault.get("fail"):
        print(json.dumps({"ok": False}))
        return 1
    try:
        result = dispatch(state, args, fault)
    except (ValueError, IndexError) as error:
        print("Unknown command", error, file=sys.stderr)
        return 1
    path.write_text(json.dumps(state), encoding="utf-8")
    time.sleep(fault.get("delay_after", 0))
    result = fault.get("result", result)
    result.update(fault.get("patch", {}))
    if args[:2] == ["skills", "update"]:
        print(json.dumps(result))
    else:
        print(json.dumps(dict(ok=not fault.get("lost"), result=result)))
    return int(bool(fault.get("lost")))


if __name__ == "__main__":
    raise SystemExit(main())
