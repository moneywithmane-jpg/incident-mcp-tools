"""
demo.py - a practice run that uses our tools the way an AI would, but with the
steps written out in advance (a "script"). No AI model is needed.

WHAT THIS SHOWS
  It connects to server.py the same way Claude Desktop, Cursor or Claude Code do:
    1. Start server.py as a separate program and connect to it (called "stdio").
    2. Ask it: "what tools do you have?"   <- an AI reads these descriptions
    3. Use the tools by name, giving them inputs   <- an AI chooses and fills these in

HOW A REAL AI IS DIFFERENT
  Here I decide in advance which tools to call and in what order.
  With a real AI, it reads the question and the tool descriptions, then picks the
  tools itself. Everything else is exactly the same.

HOW TO RUN IT:   PAGERDUTY_API_TOKEN=<token> python demo.py
"""

import asyncio
import json
import os
import sys

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


def show(title: str, data) -> None:
    """Print a heading, then the answer as neat, indented text (cut at 1500 characters)."""
    print(f"\n=== {title} ===")
    print(json.dumps(data, indent=2)[:1500])


def as_dict(result) -> dict:
    """A tool's answer comes wrapped in an envelope. This opens it and gives us the data inside."""
    if getattr(result, "structured_content", None):
        return result.structured_content
    return json.loads(result.content[0].text)


async def main() -> None:
    # Tell the demo how to start our server: "run python, with server.py".
    # We also pass along the computer's settings so the server can find the password (token).
    params = StdioServerParameters(command=sys.executable, args=["server.py"], env=dict(os.environ))

    # "async with" opens the connection and closes it neatly at the end.
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()  # say hello to the server

            # STEP A - The first thing an AI sees: the names and descriptions of the tools.
            tools = await session.list_tools()
            print("TOOLS THE MODEL CAN SEE:")
            for t in tools.tools:
                print(f"  - {t.name}: {(t.description or '').strip().splitlines()[0]}")

            # STEP B - Question: "Are there any open high-urgency incidents? Has anyone acknowledged them?"
            opened = as_dict(await session.call_tool("list_open_incidents", {"urgency": "high"}))
            show("Q: Any open high-urgency incidents? -> list_open_incidents", opened)

            # STEP C - Question: "Who is on call for the service that incident belongs to?"
            # (If there are no open incidents, we use a service name we know exists.)
            service = opened["incidents"][0]["service"] if opened.get("incidents") else "Widget Pro Beta"
            show(f"Q: Who is on call for {service}? -> get_oncall", as_dict(await session.call_tool("get_oncall", {"service": service})))

            # STEP D - Question: "Give me what I need to start looking into that incident."
            incident_id = opened["incidents"][0]["id"] if opened.get("incidents") else "PMN3VMG"
            show(f"Q: Context for {incident_id}? -> get_incident_context",
                 as_dict(await session.call_tool("get_incident_context", {"incident_id": incident_id})))

            # STEP E - What happens when we ask for something that does not exist?
            # The AI gets a clear message instead of the program crashing.
            show("Q: What is Kyle Martinez's phone number? -> find_person",
                 as_dict(await session.call_tool("find_person", {"name": "Kyle Martinez"})))

            show(f"Q: Who gets paged, and in what order, for {service}? -> get_escalation_policy",
                 as_dict(await session.call_tool("get_escalation_policy", {"service": service})))

            show(f"Q: Who is on call for {service} on Christmas morning? -> get_oncall with at_time",
                 as_dict(await session.call_tool("get_oncall", {"service": service, "at_time": "2026-12-25T10:00:00Z"})))

            show("Q: Who is on call for 'Nonsense'? -> get_oncall",
                 as_dict(await session.call_tool("get_oncall", {"service": "Nonsense"})))


# Only run main() when this file is started directly (python demo.py).
if __name__ == "__main__":
    asyncio.run(main())
