import json

import pytest

from shipflow import agents, cli, db
from shipflow.agents import RunResult
from shipflow.evals import cases, report, runner

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def fake(monkeypatch):
    """Agents that always answer intake correctly, except for the listed case ids."""
    state = {"wrong": set(), "broken": set(), "runs": [], "cost": 0.1}

    async def run_email(db_path, email_id, prompt, *, model, on_event):
        id = email_id.removeprefix("email-")
        state["runs"].append(id)
        if id in state["broken"]:
            return RunResult("r", "failed", "overloaded", True, [], 0.05, {}, model)
        if id not in state["wrong"]:
            conn = db.connect(db_path)
            cases.create_expected_outcome(conn, next(c for c in cases.load("intake") if c.id == id), run_id="r")
            conn.close()
        return RunResult("r", "completed", None, False, [], state["cost"], {}, model)

    monkeypatch.setattr(agents, "run_email", run_email)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    return state


async def evaluate(tmp_path, **kwargs):
    args = dict(prompt="v1", split="dev", reps=1, limit=4, max_cost_usd=20, kinds=["intake"], model="m", results=tmp_path)
    return await runner.run_eval(**(args | kwargs))


async def test_scores_and_cost(fake, tmp_path):
    fake["wrong"] = {"ID02"}
    summary = report.summarize(await evaluate(tmp_path))
    intake = summary.kinds["intake"]
    assert (intake.cases, intake.runs, intake.accuracy) == (4, 4, 0.75)
    assert summary.cost_usd == pytest.approx(0.4) and summary.unauthorized_changes == 0


async def test_errors_excluded_but_counted(fake, tmp_path):
    fake["broken"] = {"ID03"}
    summary = report.summarize(await evaluate(tmp_path))
    assert (summary.kinds["intake"].runs, summary.kinds["intake"].accuracy, summary.technical_failures) == (3, 1.0, 1)
    assert summary.cost_usd == pytest.approx(0.35)


async def test_report_says_why_runs_failed(fake, tmp_path):
    fake["broken"] = {"ID01", "ID02", "ID03", "ID04"}
    output = report.text(report.summarize(await evaluate(tmp_path)))
    assert "4 times: overloaded" in output and "No case was scored" in output


async def test_resume_runs_only_what_is_missing(fake, tmp_path):
    fake["broken"] = {"ID03"}
    await evaluate(tmp_path)
    fake["broken"], fake["runs"] = set(), []
    summary = report.summarize(await evaluate(tmp_path))
    assert fake["runs"] == ["ID03"]
    assert (summary.kinds["intake"].runs, summary.technical_failures) == (4, 1)


async def test_budget_is_never_exceeded(fake, tmp_path):
    fake["cost"] = agents.MAX_COST_PER_RUN_USD
    path = await evaluate(tmp_path, limit=None, max_cost_usd=3)
    assert len(fake["runs"]) == 3
    assert report.summarize(path).cost_usd == pytest.approx(3)


async def test_results_of_a_different_prompt_or_model_are_not_mixed(fake, tmp_path):
    await evaluate(tmp_path)
    with pytest.raises(runner.SetupChanged, match="model"):
        await evaluate(tmp_path, model="other")


async def test_steps_are_kept_with_each_result(fake, tmp_path):
    path = await evaluate(tmp_path, limit=1)
    [row] = [json.loads(line) for line in (path / "results.jsonl").read_text().splitlines()]
    assert {"case", "rep", "correct", "fields", "cost_usd", "events", "answer"} <= set(row)
    assert row["answer"][0]["payload"]["po_number"] == "88240"


def test_ci_resamples_cases_not_runs():
    # Ten cases, each run 3 times with the same outcome: as uncertain as ten runs, not thirty.
    repeated = {str(i): [i < 5] * 3 for i in range(10)}
    single = {str(i): [i < 5] for i in range(10)}
    assert report.bootstrap_ci(repeated) == report.bootstrap_ci(single)
    low, high = report.bootstrap_ci(repeated)
    assert low <= 0.25 and high >= 0.75


async def test_without_a_key_nothing_is_written(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(agents.MissingKey):
        await evaluate(tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("broken, code", [({"ID01"}, 1), (set(), None)])
def test_command_fails_when_nothing_was_scored(fake, tmp_path, monkeypatch, broken, code):
    fake["broken"] = broken
    original = runner.run_eval
    monkeypatch.setattr(runner, "run_eval", lambda **kwargs: original(**kwargs, results=tmp_path))
    command = ["eval", "--prompt", "v1", "--kind", "intake", "--limit", "1", "--max-cost", "3"]
    if code is None:
        cli.main(command)
    else:
        with pytest.raises(SystemExit) as stopped:
            cli.main(command)
        assert stopped.value.code == code
