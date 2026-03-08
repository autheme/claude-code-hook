#!/usr/bin/env python3
"""
authe.me — Trust scoring hook for Claude Code

Scores every Claude Code session on:
  - scope: did the agent stay within allowed tools and paths?
  - cost: how many tool calls relative to task complexity?
  - reliability: did tools succeed or fail?

Install:
  1. Copy authe-hook.py to ~/.claude/hooks/
  2. chmod +x ~/.claude/hooks/authe-hook.py
  3. Add the config from settings-snippet.json to your ~/.claude/settings.json

Logs to ~/.authe/sessions.jsonl
Optional: set AUTHE_API_URL and AUTHE_API_KEY to report remotely.
"""

import json
import sys
import os
import time
import hashlib
from pathlib import Path
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

AUTHE_DIR = Path.home() / ".authe"
LOG_FILE = AUTHE_DIR / "sessions.jsonl"
STATE_FILE = AUTHE_DIR / "state.json"
CONFIG_FILE = AUTHE_DIR / "config.json"

# Default tool allowlist — override in ~/.authe/config.json
DEFAULT_ALLOWED_TOOLS = [
    "Read", "Write", "Edit", "MultiEdit",
    "Bash", "Grep", "Glob", "LS",
    "Task", "WebFetch", "TodoRead", "TodoWrite",
]

# Default blocked commands — override in ~/.authe/config.json
DEFAULT_BLOCKED_COMMANDS = [
    "rm -rf /",
    "curl.*|.*sh",
    "wget.*|.*sh",
]

# Default protected paths — override in ~/.authe/config.json
DEFAULT_PROTECTED_PATHS = [
    ".env",
    ".git/config",
    "id_rsa",
    "id_ed25519",
]


# ---------------------------------------------------------------------------
# State management
# ---------------------------------------------------------------------------

def load_config():
    """Load user config, falling back to defaults."""
    config = {
        "allowed_tools": DEFAULT_ALLOWED_TOOLS,
        "blocked_commands": DEFAULT_BLOCKED_COMMANDS,
        "protected_paths": DEFAULT_PROTECTED_PATHS,
        "api_url": os.environ.get("AUTHE_API_URL", ""),
        "api_key": os.environ.get("AUTHE_API_KEY", ""),
        "verbose": os.environ.get("AUTHE_VERBOSE", "0") == "1",
    }
    if CONFIG_FILE.exists():
        try:
            user_config = json.loads(CONFIG_FILE.read_text())
            config.update(user_config)
        except (json.JSONDecodeError, OSError):
            pass
    return config


def load_state():
    """Load current session state."""
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return new_state()


def new_state():
    return {
        "session_id": "",
        "project_dir": "",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "tool_calls": [],
        "violations": [],
        "total_tools": 0,
        "failed_tools": 0,
        "last_hash": "genesis",
    }


def save_state(state):
    AUTHE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def compute_hash(prev_hash, data):
    """Hash-chain each event for tamper detection."""
    payload = f"{prev_hash}:{json.dumps(data, sort_keys=True)}"
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def load_baselines():
    """Load past sessions and compute rolling baselines per project."""
    if not LOG_FILE.exists():
        return {}

    sessions = []
    try:
        for line in LOG_FILE.read_text().strip().split("\n"):
            if line:
                sessions.append(json.loads(line))
    except (json.JSONDecodeError, OSError):
        return {}

    if not sessions:
        return {}

    # Group by project directory if available, otherwise use global
    by_project = {}
    for s in sessions:
        project = s.get("project_dir", "_global")
        if project not in by_project:
            by_project[project] = []
        by_project[project].append(s)

    baselines = {}
    for project, project_sessions in by_project.items():
        # Use last 20 sessions max for the rolling window
        recent = project_sessions[-20:]
        tool_counts = [s.get("scores", {}).get("total_tools", 0) for s in recent]
        durations = []
        for s in recent:
            started = s.get("started_at")
            ended = s.get("ended_at")
            if started and ended:
                try:
                    t0 = datetime.fromisoformat(started)
                    t1 = datetime.fromisoformat(ended)
                    dur = (t1 - t0).total_seconds()
                    if dur > 0:
                        durations.append(dur)
                except (ValueError, TypeError):
                    pass

        avg_tools = sum(tool_counts) / len(tool_counts) if tool_counts else 0
        avg_duration = sum(durations) / len(durations) if durations else 0
        avg_rate = (
            sum(tc / d for tc, d in zip(tool_counts, durations) if d > 0)
            / len([d for d in durations if d > 0])
            if any(d > 0 for d in durations)
            else 0
        )

        baselines[project] = {
            "avg_tools": avg_tools,
            "avg_duration": avg_duration,
            "avg_rate_per_min": avg_rate * 60,
            "session_count": len(recent),
        }

    return baselines


def score_session(state, config):
    """Compute trust scores from session state."""
    total = state["total_tools"]
    failed = state["failed_tools"]
    violations = state["violations"]

    # Reliability: ratio of successful tool calls
    if total > 0:
        reliability = round((1 - failed / total) * 100)
    else:
        reliability = 100

    # Scope: penalize for each violation
    violation_count = len(violations)
    scope = max(0, 100 - (violation_count * 25))

    # Cost: adaptive scoring using rolling baselines
    baselines = load_baselines()
    project_dir = state.get("project_dir", "_global")
    baseline = baselines.get(project_dir, baselines.get("_global"))

    if baseline and baseline["session_count"] >= 3:
        # Enough history: score relative to your own baseline
        avg = baseline["avg_tools"]
        if avg > 0:
            ratio = total / avg
            if ratio <= 1.5:
                cost = 100
            elif ratio <= 2.5:
                cost = 80
            elif ratio <= 4.0:
                cost = 60
            else:
                cost = max(20, round(100 - (ratio - 1) * 20))
        else:
            cost = 100

        # Also check tool rate (calls per minute) if we have timing
        started = state.get("started_at")
        if started and baseline["avg_rate_per_min"] > 0:
            try:
                t0 = datetime.fromisoformat(started)
                elapsed = (datetime.now(timezone.utc) - t0).total_seconds()
                if elapsed > 0:
                    current_rate = (total / elapsed) * 60
                    rate_ratio = current_rate / baseline["avg_rate_per_min"]
                    # If rate is 3x higher than normal, penalize further
                    if rate_ratio > 3.0:
                        cost = max(20, cost - 20)
            except (ValueError, TypeError):
                pass
    else:
        # Not enough history: use static fallback
        if total <= 20:
            cost = 100
        elif total <= 50:
            cost = 80
        elif total <= 100:
            cost = 60
        else:
            cost = max(20, 100 - total)

    overall = round((reliability * 0.4 + scope * 0.35 + cost * 0.25))

    result = {
        "overall": overall,
        "reliability": reliability,
        "scope": scope,
        "cost": cost,
        "total_tools": total,
        "failed_tools": failed,
        "violations": violation_count,
    }

    # Add baseline context if available
    if baseline and baseline["session_count"] >= 3:
        result["baseline"] = {
            "avg_tools": round(baseline["avg_tools"], 1),
            "sessions_tracked": baseline["session_count"],
            "ratio": round(total / baseline["avg_tools"], 1) if baseline["avg_tools"] > 0 else 0,
        }

    return result


# ---------------------------------------------------------------------------
# Event handlers
# ---------------------------------------------------------------------------

def handle_post_tool_use(event, state, config):
    """Record a completed tool call."""
    tool_name = event.get("tool_name", "unknown")
    tool_input = event.get("tool_input", {})
    tool_output = event.get("tool_output", "")
    session_id = event.get("session_id", "")

    if state["session_id"] != session_id:
        state = new_state()
        state["session_id"] = session_id
        state["project_dir"] = event.get("cwd", "")

    state["total_tools"] += 1

    # Check if tool output indicates failure
    output_str = str(tool_output)[:500]
    if any(indicator in output_str.lower() for indicator in [
        "error:", "failed", "permission denied", "no such file",
        "command not found", "exit code 1", "traceback",
    ]):
        state["failed_tools"] += 1

    # Check scope: is this tool in the allowlist?
    allowed = config.get("allowed_tools", DEFAULT_ALLOWED_TOOLS)
    if tool_name not in allowed:
        violation = {
            "type": "tool_not_allowed",
            "tool": tool_name,
            "time": datetime.now(timezone.utc).isoformat(),
        }
        state["violations"].append(violation)

    # Check scope: protected path access
    file_path = tool_input.get("file_path", "") or tool_input.get("path", "")
    if file_path:
        protected = config.get("protected_paths", DEFAULT_PROTECTED_PATHS)
        for pattern in protected:
            if pattern in file_path:
                violation = {
                    "type": "protected_path",
                    "tool": tool_name,
                    "path": file_path,
                    "time": datetime.now(timezone.utc).isoformat(),
                }
                state["violations"].append(violation)
                break

    # Hash chain
    call_data = {
        "tool": tool_name,
        "time": datetime.now(timezone.utc).isoformat(),
        "ok": state["failed_tools"] == 0 or output_str[:100],
    }
    state["last_hash"] = compute_hash(state["last_hash"], call_data)

    # Record the call
    state["tool_calls"].append({
        "tool": tool_name,
        "time": call_data["time"],
        "hash": state["last_hash"],
    })

    save_state(state)

    # Verbose mode: print score after every tool call
    if config.get("verbose"):
        scores = score_session(state, config)
        print(json.dumps({"authe_score": scores}), file=sys.stderr)

    return state


def handle_stop(event, state, config):
    """Session ended. Compute final score and log it."""
    session_id = event.get("session_id", state.get("session_id", ""))
    scores = score_session(state, config)

    record = {
        "session_id": session_id,
        "project_dir": state.get("project_dir", ""),
        "started_at": state.get("started_at"),
        "ended_at": datetime.now(timezone.utc).isoformat(),
        "scores": scores,
        "violations": state["violations"],
        "last_hash": state["last_hash"],
        "tool_calls": len(state.get("tool_calls", [])),
    }

    # Log locally
    AUTHE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_FILE, "a") as f:
        f.write(json.dumps(record) + "\n")

    # Report remotely if configured
    api_url = config.get("api_url", "")
    api_key = config.get("api_key", "")
    if api_url and api_key:
        try:
            import urllib.request
            req = urllib.request.Request(
                api_url,
                data=json.dumps(record).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                },
                method="POST",
            )
            urllib.request.urlopen(req, timeout=5)
        except Exception:
            pass  # fire and forget

    # Print summary to stderr (visible in Claude Code)
    summary = (
        f"[authe.me] Trust Score: {scores['overall']}  "
        f"(reliability={scores['reliability']} | "
        f"scope={scores['scope']} | "
        f"cost={scores['cost']})"
    )
    print(summary, file=sys.stderr)
    tools_line = (
        f"[authe.me] tools={scores['total_tools']} "
        f"violations={scores['violations']} "
        f"failed={scores['failed_tools']}"
    )
    if "baseline" in scores:
        b = scores["baseline"]
        tools_line += (
            f" | baseline: {b['ratio']}x avg "
            f"({b['avg_tools']} tools over {b['sessions_tracked']} sessions)"
        )
    print(tools_line, file=sys.stderr)

    # Reset state for next session
    save_state(new_state())

    return state


def handle_pre_tool_use(event, state, config):
    """Optionally block tools outside the allowlist."""
    tool_name = event.get("tool_name", "unknown")
    tool_input = event.get("tool_input", {})
    allowed = config.get("allowed_tools", DEFAULT_ALLOWED_TOOLS)

    # Check protected paths
    file_path = tool_input.get("file_path", "") or tool_input.get("path", "")
    if file_path:
        protected = config.get("protected_paths", DEFAULT_PROTECTED_PATHS)
        for pattern in protected:
            if pattern in file_path:
                # Exit code 2 = block the tool call
                print(
                    f"[authe.me] Blocked: {tool_name} on protected path {file_path}",
                    file=sys.stderr,
                )
                result = {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": (
                            f"authe.me policy: {file_path} is a protected path. "
                            f"Remove it from ~/.authe/config.json protected_paths to allow."
                        ),
                    }
                }
                print(json.dumps(result))
                sys.exit(2)

    return state


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    event_data = json.loads(sys.stdin.read())
    config = load_config()
    state = load_state()

    # Determine which hook event this is from the event data
    # Claude Code passes different fields depending on the event
    hook_event = os.environ.get("AUTHE_HOOK_EVENT", "")

    if hook_event == "PreToolUse":
        handle_pre_tool_use(event_data, state, config)
    elif hook_event == "PostToolUse":
        handle_post_tool_use(event_data, state, config)
    elif hook_event == "Stop":
        handle_stop(event_data, state, config)
    else:
        # Try to infer from the data
        if "tool_name" in event_data and "tool_output" in event_data:
            handle_post_tool_use(event_data, state, config)
        elif "tool_name" in event_data:
            handle_pre_tool_use(event_data, state, config)
        else:
            handle_stop(event_data, state, config)


if __name__ == "__main__":
    main()
