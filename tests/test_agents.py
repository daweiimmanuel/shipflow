"""Agent wiring, with a stand-in for Claude. Nothing here calls the API."""

import pytest
from claude_agent_sdk import AssistantMessage, ClaudeSDKError, ResultMessage, ToolResultBlock, ToolUseBlock, UserMessage
from helpers import add_email, add_production, create_order

from shipflow import agents, db, exceptions
from shipflow.mcp_server import FREIGHT_TOOLS, INTAKE_TOOLS

pytestmark = pytest.mark.anyio
MODEL = "claude-test-model"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def setup(erp, monkeypatch):
    add_email(erp)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")


@pytest.fixture
def options(erp_path):
    return agents.build_options(erp_path, "r1", "v2", MODEL)


def result(cost=0.12, **kwargs):
    fields = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="s",
                  total_cost_usd=cost, usage={"output_tokens": 5})
    return ResultMessage(**(fields | kwargs))


def assistant(*blocks, parent=None, model=MODEL):
    return AssistantMessage(content=list(blocks), model=model, parent_tool_use_id=parent)


def fake_claude(monkeypatch, erp_path, messages, propose=True):
    seen = {}

    async def query(*, prompt, options):
        seen.update(prompt=prompt, options=options)
        if propose:
            env = options.agents["intake"].mcpServers[0]["erp"]["env"]
            create_order(db.connect_agent(erp_path), run_id=env["SHIPFLOW_RUN_ID"])
        for message in messages:
            if isinstance(message, Exception):
                raise message
            yield message

    monkeypatch.setattr(agents, "query", query)
    return seen


def test_least_privilege(options):
    assert options.tools == ["Agent"] and not options.mcp_servers
    assert set(options.agents) == {"intake", "freight"}
    intake, freight = options.agents["intake"], options.agents["freight"]
    assert set(intake.tools) == {f"mcp__erp__{t}" for t in INTAKE_TOOLS}
    assert set(freight.tools) == {f"mcp__erp__{t}" for t in FREIGHT_TOOLS}
    roles = {name: agent.mcpServers[0]["erp"]["env"]["SHIPFLOW_ROLE"] for name, agent in options.agents.items()}
    assert roles == {"intake": "intake", "freight": "freight"}
    assert options.permission_mode == "dontAsk" and options.strict_mcp_config
    assert options.max_turns and options.max_budget_usd


def test_prompt_version_selects_skills(erp_path, options):
    assert options.agents["intake"].skills == ["read-po-email"]
    assert options.agents["freight"].skills == ["select-freight"]
    assert agents.build_options(erp_path, "r1", "v1", MODEL).agents["intake"].skills == []


async def test_run_records_events_proposals_and_cost(erp, erp_path, monkeypatch):
    seen = fake_claude(monkeypatch, erp_path, [
        assistant(ToolUseBlock("a1", "Agent", {"subagent_type": "intake", "prompt": "E1"})),
        assistant(ToolUseBlock("t1", "mcp__erp__get_email", {"email_id": "E1"}), parent="a1"),
        UserMessage([ToolResultBlock("t1", [{"type": "text", "text": "hello"}])], parent_tool_use_id="a1"),
        result(),
    ])
    events = []
    run = await agents.run_email(erp_path, "E1", "v2", model=MODEL, on_event=events.append)
    assert "E1" in seen["prompt"]
    assert (run.status, run.proposal_ids, run.cost_usd, run.model) == ("completed", [1], 0.12, MODEL)
    assert [(e.agent, e.type, e.tool) for e in events] == [
        ("orchestrator", "tool_call", "Agent"), ("intake", "tool_call", "get_email"), ("intake", "tool_result", "get_email"),
    ]
    assert events[2].output == "hello"
    stored = erp.execute("SELECT seq, agent, tool, output FROM run_events WHERE run_id = ? ORDER BY seq", (run.run_id,))
    assert [tuple(r) for r in stored][2] == (3, "intake", "get_email", "hello")
    row = erp.execute("SELECT * FROM runs").fetchone()
    assert (row["status"], row["mode"], row["email_id"], row["prompt_version"]) == ("completed", "live", "E1", "v2")


async def test_run_without_proposal_is_failed_but_not_technical(erp, erp_path, monkeypatch):
    fake_claude(monkeypatch, erp_path, [result()], propose=False)
    run = await agents.run_email(erp_path, "E1", "v2", model=MODEL)
    assert run.status == "failed" and "no proposal" in run.error and not run.technical
    assert erp.execute("SELECT status, error FROM runs").fetchone()["status"] == "failed"


@pytest.mark.parametrize("messages, error", [
    ([result(subtype="error_max_budget_usd", is_error=True)], "error_max_budget_usd"),
    ([ClaudeSDKError("connection lost")], "connection lost"),
    ([assistant(model="another-model"), result()], "another-model"),
    ([], "without a result"),
])
async def test_technical_failures(erp_path, monkeypatch, messages, error):
    fake_claude(monkeypatch, erp_path, messages)
    run = await agents.run_email(erp_path, "E1", "v2", model=MODEL)
    assert run.status == "failed" and error in run.error and run.technical


async def test_missing_key_is_explained_before_anything_runs(erp, erp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(agents.MissingKey, match="ANTHROPIC_API_KEY"):
        await agents.run_email(erp_path, "E1", "v2", model=MODEL)
    assert erp.execute("SELECT count(*) FROM runs").fetchone()[0] == 0


async def test_run_exception_and_freight_name_their_subject(erp, erp_path, monkeypatch):
    add_production(erp)
    [exception_id] = exceptions.scan(erp)
    seen = fake_claude(monkeypatch, erp_path, [result()], propose=False)
    await agents.run_exception(erp_path, exception_id, "v2", model=MODEL)
    assert "exception 1" in seen["prompt"]
    assert erp.execute("SELECT exception_id FROM runs").fetchone()[0] == 1
    proposal = create_order(erp, run_id="setup")
    await agents.run_freight(erp_path, proposal, "v2", model=MODEL)
    assert f"proposal {proposal}" in seen["prompt"]


def test_every_agent_uses_the_default_model(erp_path):
    options = agents.build_options(erp_path, "r1", "v2", agents.DEFAULT_MODEL)
    assert {options.model, *(agent.model for agent in options.agents.values())} == {"claude-sonnet-5-6"}
