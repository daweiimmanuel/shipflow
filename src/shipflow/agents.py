"""One orchestrator and two agents, built with the Claude Agent SDK.

The orchestrator can only delegate. Each agent gets its own MCP tools and nothing else:
no shell, no files, no web, and no tool that changes an order.
"""

import json
import os
import sqlite3
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import yaml
from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKError,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    query,
)

from shipflow import db
from shipflow.mcp_server import FREIGHT_TOOLS, INTAKE_TOOLS
from shipflow.seed import ROOT

DEFAULT_MODEL = os.environ.get("SHIPFLOW_MODEL", "claude-sonnet-5-6")
EFFORT = "medium"
MAX_COST_PER_RUN_USD = 1.0
PREFIX = "mcp__erp__"


class MissingKey(RuntimeError):
    pass


@dataclass(frozen=True)
class Event:
    seq: int
    agent: str
    type: str  # text, tool_call or tool_result
    tool: str | None = None
    input: dict | None = None
    output: str | None = None
    is_error: bool = False


@dataclass
class RunResult:
    run_id: str
    status: str  # completed or failed
    error: str | None
    technical: bool  # failed because of the API or a limit, not because of the agents' answer
    proposal_ids: list[int]
    cost_usd: float
    usage: dict
    model: str


OnEvent = Callable[[Event], None]


def require_key() -> None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise MissingKey("Set ANTHROPIC_API_KEY to run the agents live. `shipflow demo` works without a key.")


def build_options(db_path: Path, run_id: str, prompt_version: str, model: str) -> ClaudeAgentOptions:
    prompts = ROOT / "prompts" / prompt_version
    config = yaml.safe_load((prompts / "config.yaml").read_text())
    def agent(name: str, description: str, tools: list[str]) -> AgentDefinition:
        # `tools` alone does not hide the other tools of an MCP server, so the server is started per role.
        server = {
            "type": "stdio",
            "command": sys.executable,
            "args": ["-m", "shipflow.mcp_server"],
            "env": {"SHIPFLOW_DB": str(db_path), "SHIPFLOW_RUN_ID": run_id, "SHIPFLOW_ROLE": name},
        }
        return AgentDefinition(
            description=description,
            prompt=(prompts / f"{name}.md").read_text(),
            tools=[PREFIX + tool for tool in tools],
            skills=config[f"{name}_skills"],
            mcpServers=[{"erp": server}],
            model=model,
            effort=EFFORT,
            maxTurns=15,
        )

    return ClaudeAgentOptions(
        model=model,
        effort=EFFORT,
        system_prompt=(prompts / "orchestrator.md").read_text(),
        tools=["Agent"],
        allowed_tools=["Agent"] + sorted({PREFIX + tool for tool in INTAKE_TOOLS + FREIGHT_TOOLS}),
        agents={
            "intake": agent("intake", "Reads one customer email and records one outcome.", INTAKE_TOOLS),
            "freight": agent(
                "freight", "Chooses freight for an order proposal, or resolves a delivery exception.", FREIGHT_TOOLS
            ),
        },
        permission_mode="dontAsk",
        strict_mcp_config=True,
        setting_sources=["project"],  # where the Skills are found
        skills=[],
        cwd=ROOT,
        max_turns=12,
        max_budget_usd=MAX_COST_PER_RUN_USD,
        env={
            "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH": "1",
            "CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS": "1",
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",  # freight must wait for intake
        },
    )


async def run_email(db_path: Path, email_id: str, prompt_version: str, *, model: str = DEFAULT_MODEL,
                    on_event: OnEvent | None = None) -> RunResult:
    return await _run(db_path, f"Process email {email_id}.", prompt_version, model, on_event, email_id=email_id)


async def run_freight(db_path: Path, proposal_id: int, prompt_version: str, *, model: str = DEFAULT_MODEL,
                      on_event: OnEvent | None = None) -> RunResult:
    return await _run(db_path, f"Order proposal {proposal_id} needs freight.", prompt_version, model, on_event)


async def run_exception(db_path: Path, exception_id: int, prompt_version: str, *, model: str = DEFAULT_MODEL,
                        on_event: OnEvent | None = None) -> RunResult:
    return await _run(db_path, f"Resolve delivery exception {exception_id}.", prompt_version, model, on_event,
                      exception_id=exception_id)


def store_event(conn: sqlite3.Connection, run_id: str, event: Event) -> None:
    with conn:
        conn.execute(
            """INSERT INTO run_events (run_id, seq, agent, type, tool, input, output, is_error)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, event.seq, event.agent, event.type, event.tool,
             None if event.input is None else json.dumps(event.input), event.output, event.is_error),
        )


async def _run(db_path, prompt, prompt_version, model, on_event, email_id=None, exception_id=None) -> RunResult:
    require_key()
    run_id = uuid.uuid4().hex[:12]
    options = build_options(db_path, run_id, prompt_version, model)
    conn = db.connect(db_path)
    try:
        with conn:
            conn.execute(
                """INSERT INTO runs (id, email_id, exception_id, mode, prompt_version, model, status, started_at)
                   VALUES (?, ?, ?, 'live', ?, ?, 'running', ?)""",
                (run_id, email_id, exception_id, prompt_version, model, datetime.now(UTC).isoformat(timespec="seconds")),
            )

        def keep(event: Event) -> None:
            store_event(conn, run_id, event)
            if on_event:
                on_event(event)

        stream = _Stream(keep)
        try:
            async for message in query(prompt=prompt, options=options):
                stream.read(message)
            error = stream.problem(model)
        except ClaudeSDKError as failure:
            error = str(failure)

        ids = [row["id"] for row in conn.execute("SELECT id FROM proposals WHERE run_id = ? ORDER BY id", (run_id,))]
        technical = error is not None
        if error is None and not ids:
            error = "The agents finished with no proposal."
        status = "failed" if error else "completed"
        with conn:
            conn.execute(
                "UPDATE runs SET status = ?, error = ?, cost_usd = ? WHERE id = ?", (status, error, stream.cost, run_id)
            )
        return RunResult(run_id, status, error, technical, ids, stream.cost, stream.usage, model)
    finally:
        conn.close()


@dataclass
class _Stream:
    """Turns SDK messages into a flat list of steps."""

    on_event: OnEvent
    seq: int = 0
    cost: float = 0.0
    usage: dict = field(default_factory=dict)
    result: ResultMessage | None = None
    models: set[str] = field(default_factory=set)
    agents: dict[str, str] = field(default_factory=dict)  # id of the Agent call -> agent name
    tools: dict[str, str] = field(default_factory=dict)  # id of a tool call -> tool name

    def emit(self, agent: str, type: str, **fields) -> None:
        self.seq += 1
        self.on_event(Event(self.seq, agent, type, **fields))

    def read(self, message) -> None:
        if isinstance(message, ResultMessage):
            self.result = message
            self.cost = message.total_cost_usd or 0.0
            self.usage = message.usage or {}
            return
        if not isinstance(message, (AssistantMessage, UserMessage)):
            return
        agent = self.agents.get(message.parent_tool_use_id, "orchestrator")
        if isinstance(message, AssistantMessage):
            self.models.add(message.model)
        for block in message.content if isinstance(message.content, list) else []:
            if isinstance(block, TextBlock) and isinstance(message, AssistantMessage) and block.text.strip():
                self.emit(agent, "text", output=block.text)
            elif isinstance(block, ToolUseBlock):
                name = self.tools[block.id] = block.name.removeprefix(PREFIX)
                if name == "Agent":
                    self.agents[block.id] = block.input.get("subagent_type", "unknown")
                self.emit(agent, "tool_call", tool=name, input=block.input)
            elif isinstance(block, ToolResultBlock):
                self.emit(agent, "tool_result", tool=self.tools.get(block.tool_use_id), output=_text(block.content),
                          is_error=bool(block.is_error))

    def problem(self, model: str) -> str | None:
        if self.result is None:
            return "Claude stopped without a result."
        if self.result.is_error or self.result.subtype != "success":
            details = "; ".join(self.result.errors or []) or self.result.result or ""
            return f"{self.result.subtype}: {details}".rstrip(": ")
        # A silent switch to another model would make evaluation scores meaningless.
        others = {m for m in self.models if m != "<synthetic>" and not m.startswith(model)}
        return f"Answered by {', '.join(sorted(others))} instead of {model}." if others else None


def _text(content) -> str:
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
    return content or ""
