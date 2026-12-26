"""Offline Orca shim. Configure state and one-based call faults in a JSON file.

Each fault may specify fail/delay before dispatch, lost/delay_after after dispatch,
a replacement result, a shallow result patch, or persistent automation changes
(row) and omissions (drop). Calls include failed requests. Use one file per test.
"""
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import time


def scenario():
    return dict(
        calls=[], faults={}, automations={}, terminals={}, runs=[], trigger_options={},
        hosts=[dict(kind="local", id="local", platform="darwin"),
               dict(kind="environment", id="remote", platform="unknown"),
               dict(kind="environment", id="remote", platform="linux"),
               dict(kind="ssh", id="ssh"), dict(kind="wsl", id="wsl")],
        names={"remote": dict(name="remote", platform="windows")},
        bots=[dict(id="bot", hostId="local"), dict(id="proxy", client={}),
              dict(id="other", server={}), dict(id="away", hostId="remote")],
        worktrees=[dict(id="away", hostId="remote"), dict(id="here", hostId="local")],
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
    if action == "list":
        return dict(automations=list(rows.values()), truncated=state["truncated"],
                    orphanCount=state["orphanCount"])
    if action == "runs":
        return {"runs": state["runs"]}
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
    result = dispatch(state, args, fault)
    path.write_text(json.dumps(state), encoding="utf-8")
    time.sleep(fault.get("delay_after", 0))
    result = fault.get("result", result)
    result.update(fault.get("patch", {}))
    print(json.dumps(dict(ok=not fault.get("lost"), result=result)))
    return int(bool(fault.get("lost")))


if __name__ == "__main__":
    raise SystemExit(main())
