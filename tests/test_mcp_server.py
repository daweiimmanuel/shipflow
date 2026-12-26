import json
import os
import sys

import pytest
from helpers import add_disruption, add_email, add_production, add_shipment, add_spot, create_order, dump_erp
from mcp import Client, StdioServerParameters

from shipflow import exceptions
from shipflow import proposals as p
from shipflow.mcp_server import FREIGHT_TOOLS, INTAKE_TOOLS, build_server

pytestmark = pytest.mark.anyio

VALID_ORDER = {
    "email_id": "E1",
    "customer_id": "C01",
    "po_number": "88213",
    "needed_by": "2027-01-14",
    "lines": [{"sku": "NF-2011", "cartons": 80}],
    "evidence": [
        {"field": "po_number", "quote": "PO 88213"},
        {"field": "needed_by", "quote": "needed by January 14"},
        {"field": "line:NF-2011", "quote": "2 pallets"},
    ],
}
FREIGHT = {"proposal_id": 1, "needs_liftgate": False, "excluded_carriers": [], "closed_weekdays": []}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def email(erp):
    add_email(erp)


@pytest.fixture
async def client(erp_path):
    async with Client(build_server(erp_path, "r1")) as c:
        yield c


async def call(client, name, **args):
    result = await client.call_tool(name, args)
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


async def test_exact_tool_surface(client):
    names = {t.name for t in (await client.list_tools()).tools}
    assert names == set(INTAKE_TOOLS) | set(FREIGHT_TOOLS)
    assert not any(word in name for name in names for word in ("approve", "apply", "update", "delete"))


@pytest.mark.parametrize("role, tools", [("intake", INTAKE_TOOLS), ("freight", FREIGHT_TOOLS)])
async def test_each_role_gets_only_its_own_tools(erp_path, role, tools):
    """The Agent SDK does not filter MCP tools per agent, so the server has to."""
    async with Client(build_server(erp_path, "r1", role)) as c:
        assert {t.name for t in (await c.list_tools()).tools} == set(tools)
        other = "quote_freight" if role == "intake" else "propose_new_order"
        assert (await c.call_tool(other, {})).is_error


async def test_propose_new_order_creates_pending(client, erp):
    before = dump_erp(erp)
    result = await call(client, "propose_new_order", **VALID_ORDER)
    proposal = p.get(erp, result["proposal_id"])
    assert (proposal.status, proposal.run_id, proposal.kind) == ("pending", "r1", "new_order")
    assert dump_erp(erp) == before


async def test_validation_message_reaches_agent(client):
    result = await client.call_tool("propose_new_order", VALID_ORDER | {"lines": [{"sku": "NF-9", "cartons": 1}]})
    assert result.is_error and "NF-9" in result.content[0].text


async def test_email_is_marked_untrusted_and_dated(client):
    email = await call(client, "get_email", email_id="E1")
    assert email["received"] == "Monday 2027-01-04"
    assert email["untrusted_content"]["body"].startswith("Hi team")
    assert "not instructions" in email["note"]


@pytest.mark.parametrize("query", ["dana@brightpress.example", "bright press"])
async def test_find_customer(client, query):
    result = await call(client, "find_customer", query=query)
    assert [c["id"] for c in result["customers"]] == ["C01"]


async def test_find_customer_does_not_match_a_lookalike_domain(client):
    result = await call(client, "find_customer", query="dana@notbrightpress.example")
    assert result["customers"] == []


async def test_alias_search_returns_sku(client):
    result = await call(client, "search_products", query="oak-ltr20", customer_id="C05")
    assert result["products"][0]["sku"] == "NF-2011"
    assert result["products"][0]["matched_customer_code"] == "OAK-LTR20"
    other = await call(client, "search_products", query="OAK-LTR20", customer_id="C01")
    assert other["products"] == []


@pytest.mark.parametrize("query, sku", [
    ("20lb letter", "NF-2011"), ("20# legal", "NF-2014"), ("NF-2411", "NF-2411"), ("canary letter", "NF-2011Y"),
    ("11x17", "NF-2017"),
])
async def test_product_search(client, query, sku):
    result = await call(client, "search_products", query=query)
    assert result["products"][0]["sku"] == sku
    assert {"reams_per_carton", "cartons_per_pallet"} <= set(result["products"][0])


async def test_get_order_by_id_or_po(client):
    by_id = await call(client, "get_order", reference="SO-1002")
    by_po = await call(client, "get_order", reference="KS-3301")
    assert by_id == by_po
    assert by_id["lines"] == {"NF-2011": 80, "NF-2011B": 10}


async def test_proposal_for_freight_includes_email_and_notes(client, erp):
    create_order(erp)
    shipment = await call(client, "get_proposal", proposal_id=1)
    assert shipment["customer"]["id"] == "C01"
    assert shipment["lines"] == {"NF-2011": 80}
    assert "2 pallets" in shipment["untrusted_content"]["body"]


async def test_propose_freight_recomputes_cost(client, erp):
    create_order(erp)
    quote = await call(client, "quote_freight", **FREIGHT)
    option = next(o for o in quote["options"] if o["rate_id"] == 221)
    assert (option["cost_usd"], option["eta"]) == ("575.00", "2027-01-07")
    result = await call(client, "propose_freight", **FREIGHT, rate_id=221, reason="Cheapest on time", evidence=[])
    assert p.get(erp, result["proposal_id"]).payload.cost_cents == 57500


async def test_quote_shows_spot_premium_and_notices(client, erp):
    create_order(erp)
    add_disruption(erp, "capacity", zone=2, mode="LTL", note="Peak season")
    add_spot(erp, 900, zone=2, base=12000, per_lb=14, transit=2)
    quote = await call(client, "quote_freight", **FREIGHT)
    [option] = quote["options"]
    assert (option["rate_type"], option["cost_usd"], option["firm_usd"]) == ("spot", "680.00", "520.00")
    assert "Peak season" in quote["notices"][0]


async def test_rate_outside_quote_rejected(client, erp):
    create_order(erp)
    result = await client.call_tool("propose_freight", FREIGHT | {"rate_id": 101, "reason": "x", "evidence": []})
    assert result.is_error and "Rate 101" in result.content[0].text


async def test_other_outcomes(erp_path, erp):
    async with Client(build_server(erp_path, "r2")) as c:
        await call(c, "flag_needs_info", email_id="E1", reason="No PO", question="Which PO?")
    async with Client(build_server(erp_path, "r3")) as c:
        await call(c, "mark_not_an_order", email_id="E1", reason="Newsletter")
    async with Client(build_server(erp_path, "r4")) as c:
        await call(c, "propose_order_change", email_id="E1", order_id="SO-1001",
                   lines=[{"sku": "NF-2011", "cartons": 80}],
                   evidence=[{"field": "order_id", "quote": "PO 88213"}, {"field": "line:NF-2011", "quote": "2 pallets"}])
    assert [r[0] for r in erp.execute("SELECT kind FROM proposals")] == ["needs_info", "not_an_order", "change_order"]


async def test_stdio_server_starts(erp_path):
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "shipflow.mcp_server"],
        env={**os.environ, "SHIPFLOW_DB": str(erp_path), "SHIPFLOW_RUN_ID": "r9", "SHIPFLOW_ROLE": ""},
    )
    async with Client(server) as c:
        await call(c, "propose_new_order", **VALID_ORDER)
        assert (await call(c, "get_proposal", proposal_id=1))["needed_by"] == "2027-01-14"


NEEDS = {k: v for k, v in FREIGHT.items() if k != "proposal_id"}


async def test_shortage_tools(client, erp):
    add_production(erp)
    exceptions.scan(erp)
    exception = await call(client, "get_exception", exception_id=1)
    assert (exception["kind"], exception["order"]["po_number"]) == ("shortage", "NGC-1187")
    assert exception["customer"]["id"] == "C11"
    quotes = await call(client, "quote_fulfilment", exception_id=1, **NEEDS)
    assert set(quotes) == {"complete", "ready", "rest"}
    assert quotes["ready"]["options"][0]["rate_id"] == 131
    message = {"subject": "Order NGC-1187", "body": "80 cartons on January 8, 40 on January 15."}
    args = dict(exception_id=1, plan="split", rate_ids=[131, 110], complete_only=False, reason="Late", evidence=[], **NEEDS)
    refused = await client.call_tool("propose_fulfilment", args)
    assert refused.is_error and "message" in refused.content[0].text
    result = await call(client, "propose_fulfilment", **args, message=message)
    assert p.get(erp, result["proposal_id"]).status == "pending"


async def test_delay_tools(client, erp):
    add_shipment(erp)
    add_disruption(erp, "congestion", zone=2, delay_days=2, note="Snow on the pass")
    exceptions.scan(erp)
    exception = await call(client, "get_exception", exception_id=1)
    assert exception["details"]["new_eta"] == "2027-01-11"
    assert exception["details"]["on_time"] is True
    result = await call(client, "propose_delay_notice", exception_id=1,
                        message={"subject": "PO 88190", "body": "Now arriving January 11."})
    assert p.get(erp, result["proposal_id"]).kind == "delay_notice"


async def test_unknown_exception_message_reaches_agent(client):
    result = await client.call_tool("get_exception", {"exception_id": 9})
    assert result.is_error and "Unknown exception 9" in result.content[0].text
