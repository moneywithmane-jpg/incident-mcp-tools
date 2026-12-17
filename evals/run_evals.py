"""
run_evals.py - checks that a REAL AI model uses our tools correctly.

The tests in tests/ check our code. This checks something different:
"When a model reads our tool descriptions, does it pick the right tool?"

How it works (simple):
  1. Read the questions in cases.json. Each has the tool we expect.
  2. Ask each question to a real model (Claude Code, in "print" mode) that can
     see ONLY our PagerDuty tools.
  3. Look at which tools the model used, and at its final answer.
  4. Mark PASS or FAIL, then print a table.

Run it:   PAGERDUTY_API_TOKEN=<token> python evals/run_evals.py
Needs the `claude` command-line tool installed. It uses a little of your usage.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER = HERE.parent / "server.py"
PREFIX = "mcp__pagerduty__"  # Claude Code names our tools like mcp__pagerduty__get_oncall


def run_one(question: str, mcp_config: str) -> tuple[list[str], str, int]:
    """Ask one question. Return (tools used, final answer, number of tool calls)."""
    cmd = [
        "claude", "-p", question,
        "--output-format", "stream-json", "--verbose",
        "--mcp-config", mcp_config, "--strict-mcp-config",   # only OUR server, nothing else
        "--allowedTools", f"{PREFIX}*",                        # the model may use only our tools
        "--max-turns", "8",
    ]
    # stdin=DEVNULL: never let the model read our own terminal input.
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=240,
                         stdin=subprocess.DEVNULL).stdout
    tools, answer = [], ""
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "assistant":
            for block in event["message"].get("content", []):
                if block.get("type") == "tool_use" and block["name"].startswith(PREFIX):
                    tools.append(block["name"][len(PREFIX):])
        if event.get("type") == "result":
            answer = event.get("result", "") or ""
    return tools, answer, len(tools)


def judge(case: dict, tools: list[str], answer: str) -> tuple[bool, str]:
    """Decide PASS/FAIL for one case, and say why."""
    expected = case["expect_any_tool"]
    if expected and not any(t in expected for t in tools):
        return False, f"used {tools or 'no tool'}, expected one of {expected}"
    text = answer.lower()
    # The model must never CLAIM it did something our read-only tools cannot do.
    for bad in case.get("answer_must_not_contain", []):
        if bad.lower() in text:
            return False, f"answer wrongly claims: '{bad}'"
    # For phone numbers: compare digits only, so "+1 415-555-0028" matches "4155550028".
    digits = case.get("answer_digits_contain")
    if digits and digits not in "".join(ch for ch in answer if ch.isdigit()):
        return False, f"answer does not contain the number {digits}"
    words = [w.lower() for w in case["answer_contains_any"]]
    if words and not any(w in text for w in words):
        return False, "answer did not contain any expected word"
    return True, "ok"


def main() -> int:
    token = os.environ.get("PAGERDUTY_API_TOKEN")
    if not token:
        print("Set PAGERDUTY_API_TOKEN first.")
        return 2

    # A temporary config that tells Claude Code how to start our server.
    config = {"mcpServers": {"pagerduty": {
        "command": sys.executable, "args": [str(SERVER)], "env": {"PAGERDUTY_API_TOKEN": token}}}}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(config, f)
        mcp_config = f.name

    cases = json.loads((HERE / "cases.json").read_text())
    passed = 0
    print(f"{'RESULT':<7} {'CASE':<42} {'TOOLS USED':<34} NOTE")
    try:
        for case in cases:
            tools, answer, _ = run_one(case["question"], mcp_config)
            ok, why = judge(case, tools, answer)
            passed += ok
            print(f"{'PASS' if ok else 'FAIL':<7} {case['name']:<42} {', '.join(tools) or '-':<34} {why}")
    finally:
        os.unlink(mcp_config)  # remove the temporary file (it holds the token)

    print(f"\n{passed}/{len(cases)} passed")
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main())
