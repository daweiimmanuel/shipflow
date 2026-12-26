"""The two Skills are part of the product, so their examples are executed, not just read."""

import json

import pytest
import yaml
from mcp import Client

from shipflow import proposals as p
from shipflow.evals import cases
from shipflow.mcp_server import FREIGHT_TOOLS, INTAKE_TOOLS, build_server
from shipflow.seed import ROOT

SKILLS = {"read-po-email": INTAKE_TOOLS, "select-freight": FREIGHT_TOOLS}
EXAMPLES = [f for name in SKILLS for f in sorted((ROOT / ".claude/skills" / name / "examples").glob("*-input.yaml"))]
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def output_for(path):
    return json.loads(path.with_name(path.name.replace("-input.yaml", "-output.json")).read_text())


@pytest.mark.parametrize("name", SKILLS)
def test_frontmatter(name):
    _, head, body = (ROOT / ".claude/skills" / name / "SKILL.md").read_text().split("---\n", 2)
    meta = yaml.safe_load(head)
    assert meta["name"] == name and meta["description"].strip() and body.strip()


@pytest.mark.parametrize("name", SKILLS)
def test_enough_examples_and_one_that_warns_or_asks(name):
    outputs = [output_for(f) for f in EXAMPLES if f.parts[-3] == name]
    assert len(outputs) >= 3
    assert any(o["tool"] == "flag_needs_info" or "message" in o["arguments"] for o in outputs)


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda f: f"{f.parts[-3]}/{f.name[:2]}")
async def test_example_output_is_accepted_and_follows_policy(erp, erp_path, path):
    raw = {"id": "EX", "tags": [], "expected": {}, "why": ""} | yaml.safe_load(path.read_text())
    case = cases.from_raw(raw, "freight", "example")
    output, args = output_for(path), output_for(path)["arguments"]
    assert output["tool"] in SKILLS[path.parts[-3]]
    exception_id = cases.prepare(erp, case)
    if case.setup:
        cases.create_expected_order(erp, case)
    async with Client(build_server(erp_path, "r1")) as client:
        result = await client.call_tool(output["tool"], args)
    assert not result.is_error, result.content[0].text

    needs = [args.get(k) for k in ("needs_liftgate", "excluded_carriers", "closed_weekdays")]
    if output["tool"] == "propose_freight":
        assert args["rate_id"] == cases.policy_choice(p.quote_for(erp, args["proposal_id"], *needs))
    if output["tool"] == "propose_fulfilment":
        quotes = p.quote_fulfilment(erp, exception_id, *needs)
        assert (args["plan"], args["rate_ids"]) == cases.policy_plan(quotes, args["complete_only"])


def test_v1_and_v2_differ_only_in_skills():
    v1, v2 = ROOT / "prompts/v1", ROOT / "prompts/v2"
    names = {"orchestrator.md", "intake.md", "freight.md"}
    assert {f.name for f in v1.glob("*.md")} == {f.name for f in v2.glob("*.md")} == names
    assert all((v1 / n).read_text() == (v2 / n).read_text() for n in names)
    assert yaml.safe_load((v1 / "config.yaml").read_text()) == {"intake_skills": [], "freight_skills": []}
    assert yaml.safe_load((v2 / "config.yaml").read_text()) == {
        "intake_skills": ["read-po-email"], "freight_skills": ["select-freight"],
    }
