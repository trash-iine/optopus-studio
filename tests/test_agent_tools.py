"""The agent's tools, called directly: no model is involved."""

import asyncio
import base64
import json

import pytest

from optopus_studio import docs
from optopus_studio.agent import (
    DOC_PAGES,
    HISTORY_LIMIT,
    Tools,
    api_help,
    describe,
    read_doc_page,
    with_history,
)
from optopus_studio.projects import Project, ProjectError
from optopus_studio.protocol import (
    BenchChanged,
    BenchProgress,
    ChatEntry,
    FilesChanged,
    RunSummary,
    SolveProgress,
    SolveStarted,
    ToolActivity,
    ViewUpdated,
)
from tests.conftest import example_project


class Recorder:
    def __init__(self):
        self.events = []

    async def __call__(self, event):
        self.events.append(event)


def call(fn, **args):
    return asyncio.run(fn(args))


def text(result):
    return result["content"][0]["text"]


def test_write_file_tells_the_gui(home):
    recorder = Recorder()
    tools = Tools(Project.create(home), recorder)
    result = call(tools.write_file, name="instance.json", content="{}")
    assert not result["is_error"]
    assert recorder.events == [FilesChanged(files={"instance.json": "{}"})]


def test_check_model_runs_briefly_without_a_revision(home):
    project = example_project("tsp", home)
    result = call(Tools(project, Recorder()).check_model)
    assert not result["is_error"], text(result)
    assert "view.py ok: kpi, route_map, table" in text(result)
    assert project.revisions() == []


def test_check_model_reports_a_broken_view(home):
    project = example_project("tsp", home)
    project.write_file("view.py", "def to_view(i, r):\n    return {}\n")
    result = call(Tools(project, Recorder()).check_model)
    assert result["is_error"]
    assert "invalid ViewSpec" in text(result)


def test_run_solver_makes_a_revision_and_updates_the_canvas(home):
    project = example_project("job_shop", home)
    recorder = Recorder()
    result = call(Tools(project, recorder).run_solver, runs=2, seed=4)
    assert not result["is_error"], text(result)
    assert text(result).startswith("revision 1\n")
    assert project.revisions() == [1]
    kinds = [type(e) for e in recorder.events]
    assert kinds[0] is SolveStarted
    assert kinds[-1] is ViewUpdated
    assert SolveProgress in kinds
    assert recorder.events[-1].view.views[1].type == "gantt"
    _, summary, view, error = project.load_revision(1)
    assert len(summary.runs) == 2
    assert summary.runs[0].seed == 4
    assert view == recorder.events[-1].view
    assert error is None


def test_max_duration_overrides_the_stop_of_solve_json(home):
    tools = Tools(example_project("tsp", home), Recorder())
    request = tools.solve_request({"max_duration_secs": 0.5})
    stop = request.variants[0].heuristic["stop"]
    assert stop == {"max_iteration": 20000, "max_duration_secs": 0.5}


def test_a_result_keeps_the_heuristics_as_solved(home):
    project = example_project("knapsack", home)
    asyncio.run(Tools(project, Recorder()).run_solver({"max_duration_secs": 0.2, "seed": 5}))
    summary = project.load_revision(1)[1]
    assert summary.heuristics[0].heuristic["stop"]["max_duration_secs"] == 0.2
    assert summary.seed == 5


def test_a_solve_starts_from_a_solution_an_earlier_revision_found(home):
    project = example_project("tsp", home)
    tools = Tools(project, Recorder())
    call(tools.run_solver, runs=1)
    best = project.load_revision(1)[1].runs[0]
    result = call(tools.import_solution, rev=1, key="tour")
    assert not result["is_error"], text(result)
    assert json.loads(project.read_file("instance.json"))["tour"] == best.solution
    solve = json.loads(project.read_file("solve.json"))
    project.write_file("solve.json", json.dumps({**solve, "initial_solution": "tour"}))
    result = call(tools.run_solver, runs=1)
    assert 'every run started from instance["tour"]' in text(result)
    summary = project.load_revision(2)[1]
    assert summary.initial_solution == "tour"
    assert summary.runs[0].initial_objective == pytest.approx(best.best_objective)


def test_a_start_that_instance_json_lacks_is_explained(home):
    project = example_project("tsp", home)
    solve = json.loads(project.read_file("solve.json"))
    project.write_file("solve.json", json.dumps({**solve, "initial_solution": "tour"}))
    with pytest.raises(ProjectError, match=r'instance\["tour"\]'):
        call(Tools(project, Recorder()).run_solver)
    assert project.revisions() == []
    with pytest.raises(ProjectError, match="no revision 1"):
        call(Tools(project, Recorder()).import_solution, rev=1, key="tour")


def test_a_failed_solve_is_an_error_result_with_the_traceback(home):
    project = example_project("tsp", home)
    project.write_file("model.py", "def build(instance):\n    return 1 / 0\n")
    result = call(Tools(project, Recorder()).run_solver)
    assert result["is_error"]
    assert "ZeroDivisionError" in text(result)
    assert "stage 'build'" in text(result)


def test_describe_truncates_a_long_solution():
    summary = RunSummary.model_validate(
        {
            "rev": 1,
            "problem": "Tsp",
            "higher_is_better": False,
            "best_run": 0,
            "runs": [
                {
                    "run": 0,
                    "variant": 0,
                    "seed": 0,
                    "best_objective": 1.0,
                    "initial_objective": 2.0,
                    "solution": list(range(5000)),
                    "trajectory": [],
                    "iterations": 1,
                    "best_iteration": 0,
                    "time_to_best_secs": 0.0,
                    "total_time_secs": 0.0,
                }
            ],
        }
    )
    assert "characters)" in describe(summary, solution_preview=100)


@pytest.mark.parametrize(
    ("proven", "bound", "said"),
    [
        (None, None, None),
        (True, 1.0, ", proven optimal"),
        (False, 0.5, ", not proven optimal: no solution beats 0.5"),
        (False, None, ", not proven optimal, no bound yet"),
    ],
)
def test_describe_says_what_a_branch_and_bound_run_proved(proven, bound, said):
    run = {
        "run": 0,
        "variant": 0,
        "seed": 0,
        "best_objective": 1.0,
        "initial_objective": 2.0,
        "solution": [],
        "trajectory": [],
        "iterations": 1,
        "best_iteration": 0,
        "time_to_best_secs": 0.0,
        "total_time_secs": 0.0,
        "proven_optimal": proven,
        "dual_bound": bound,
    }
    summary = RunSummary.model_validate({"rev": 1, "best_run": 0, "runs": [run]})
    line = describe(summary).splitlines()[0]
    if said is None:
        assert "proven" not in line
    else:
        assert line.endswith(said)


def test_api_help_shows_constructors():
    assert "from_coordinates" in api_help("Tsp")
    with pytest.raises(ProjectError):
        api_help("Nonsense")


@pytest.mark.network
def test_every_doc_page_is_in_the_installed_optopus_docs():
    for page in DOC_PAGES:
        assert read_doc_page(page).startswith("#")


def test_a_doc_page_is_fetched_once_at_the_installed_commit(home, monkeypatch):
    fetched = []
    monkeypatch.setattr(docs, "installed_commit", lambda: "abc123")
    monkeypatch.setattr(docs, "fetch", lambda url: fetched.append(url) or "# Problems\n")
    assert read_doc_page("problems") == "# Problems\n"
    assert read_doc_page("problems") == "# Problems\n"
    assert fetched == [f"{docs.RAW}/abc123/docs/source/problems.md"]
    assert (home / "docs" / "abc123" / "problems.md").is_file()
    with pytest.raises(ProjectError, match="unknown page"):
        read_doc_page("../README")


def test_docs_that_cannot_be_found_point_to_api_help(home, monkeypatch):
    def offline(url):
        raise OSError("no network")

    monkeypatch.setattr(docs, "installed_commit", lambda: "abc123")
    monkeypatch.setattr(docs, "fetch", offline)
    with pytest.raises(ProjectError, match=r"no network.*api_help"):
        read_doc_page("problems")
    monkeypatch.setattr(docs, "installed_commit", lambda: None)
    with pytest.raises(ProjectError, match="OPTOPUS_STUDIO_DOCS"):
        read_doc_page("problems")


def test_docs_are_read_from_a_checkout_when_configured(tmp_path, monkeypatch):
    (tmp_path / "running.md").write_text("# Running\n")
    monkeypatch.setenv("OPTOPUS_STUDIO_DOCS", str(tmp_path))
    assert read_doc_page("running") == "# Running\n"
    with pytest.raises(ProjectError, match="does not exist"):
        read_doc_page("problems")


def test_the_installed_optopus_records_its_commit():
    assert len(docs.installed_commit() or "") == 40


def test_an_upload_is_imported_into_instance_json_under_a_key(home):
    project = Project.create(home)
    project.write_file("instance.json", '{"capacity": 30}')
    project.save_upload("stores.csv", b"name,demand\nA,3\nB,5\n")
    recorder = Recorder()
    tools = Tools(project, recorder)
    assert "2 rows, columns: ['name', 'demand']" in text(
        call(tools.preview_upload, name="stores.csv")
    )
    result = call(tools.import_upload, name="stores.csv", key="stores")
    assert "2 records with keys ['name', 'demand']" in text(result)
    assert "['capacity']" in text(result)
    assert json.loads(project.read_file("instance.json")) == {
        "capacity": 30,
        "stores": [{"name": "A", "demand": 3}, {"name": "B", "demand": 5}],
    }
    assert isinstance(recorder.events[-1], FilesChanged)
    with pytest.raises(ProjectError, match="no upload"):
        call(tools.import_upload, name="missing.csv", key="x")


def test_an_attached_image_is_shown_again_and_not_imported(home):
    project = Project.create(home)
    data = b"\x89PNG\r\n\x1a\n"
    project.save_upload("plan.png", data)
    tools = Tools(project, Recorder())
    shown = call(tools.preview_upload, name="plan.png")
    assert shown["content"] == [
        {"type": "text", "text": "plan.png"},
        {"type": "image", "data": base64.b64encode(data).decode(), "mimeType": "image/png"},
    ]
    result = call(tools.import_upload, name="plan.png", key="plan")
    assert result["is_error"]
    assert "preview_upload" in text(result)


def test_read_file_cuts_a_large_file(home):
    project = Project.create(home)
    project.write_file("instance.json", json.dumps({"rows": list(range(20000))}))
    result = text(call(Tools(project, Recorder()).read_file, name="instance.json"))
    assert "characters in all" in result


@pytest.mark.parametrize(
    "solve",
    [{"runs": 1}, {"heuristics": {"kind": "LocalSearch"}}, {"heuristics": [{"label": ""}]}],
)
def test_a_solve_json_without_valid_heuristics_is_explained(home, solve):
    project = example_project("tsp", home)
    project.write_file("solve.json", json.dumps(solve))
    with pytest.raises(ProjectError, match="heuristic"):
        call(Tools(project, Recorder()).run_solver)
    assert project.revisions() == []


def test_check_model_runs_every_variant_briefly(home):
    result = call(Tools(example_project("workload", home), Recorder()).check_model)
    assert not result["is_error"], text(result)
    assert "SA:" in text(result)
    assert "LAHC:" in text(result)


def test_an_agent_joining_a_conversation_reads_it_first():
    chat = [
        ChatEntry(role="user", text="visit every city"),
        ChatEntry(role="tool", text="write_file model.py"),
        ChatEntry(role="assistant", text="The tour is 412 long."),
    ]
    prompt = with_history(chat, "now from the depot")
    assert prompt.index("visit every city") < prompt.index("[tool] write_file model.py")
    assert prompt.index("412") < prompt.index("now from the depot")
    long = with_history([ChatEntry(role="user", text="x" * (2 * HISTORY_LIMIT))], "next")
    assert "[earlier messages left out]" in long
    assert len(long) < HISTORY_LIMIT + 1000


def test_the_agent_on_claude_sees_only_the_studios_tools(home):
    from optopus_studio.agent_claude import SERVER, options

    project = Project.create(home)
    specs = Tools(project, Recorder()).specs()
    claude = options(specs, project.work, None)
    assert claude.tools == []
    assert claude.setting_sources == []
    assert list(claude.mcp_servers) == [SERVER]
    assert claude.allowed_tools == [f"mcp__{SERVER}__{spec.name}" for spec in specs]
    # Not the MCP servers of the Claude account it signs in with, such as claude.ai connectors.
    assert claude.strict_mcp_config


def test_the_agent_on_claude_searches_the_web_only_where_the_project_lets_it(home):
    from claude_agent_sdk import AssistantMessage, ToolUseBlock

    from optopus_studio.agent_claude import SERVER, events, options

    project = Project.create(home)
    specs = Tools(project, Recorder()).specs()
    claude = options(specs, project.work, None, web=True)
    assert claude.tools == ["WebSearch", "WebFetch"]
    assert claude.allowed_tools[-2:] == ["WebSearch", "WebFetch"]
    assert claude.strict_mcp_config
    assert claude.setting_sources == []
    message = AssistantMessage(
        content=[
            ToolUseBlock(id="1", name="WebSearch", input={"query": "gap tabu search"}),
            ToolUseBlock(
                id="2", name="WebFetch", input={"url": "https://example.org", "prompt": "x"}
            ),
            ToolUseBlock(id="3", name=f"mcp__{SERVER}__profile", input={}),
        ],
        model="m",
    )
    assert events(message) == [
        ToolActivity(name="web_search", summary="gap tabu search"),
        ToolActivity(name="web_fetch", summary="https://example.org"),
        ToolActivity(name="profile", summary=""),
    ]


def test_the_agent_on_claude_runs_on_the_model_and_effort_chosen(home, monkeypatch):
    from optopus_studio.agent_claude import options

    project = Project.create(home)
    specs = Tools(project, lambda event: asyncio.sleep(0)).specs()
    monkeypatch.delenv("OPTOPUS_STUDIO_CLAUDE_MODEL", raising=False)
    monkeypatch.setenv("OPTOPUS_STUDIO_MODEL", "sonnet")
    default = options(specs, project.work, None)
    assert (default.model, default.effort) == ("sonnet", None)
    chosen = options(specs, project.work, None, model="opus", effort="high")
    assert (chosen.model, chosen.effort) == ("opus", "high")


def test_claudes_models_are_the_ones_its_cli_lists(monkeypatch):
    from optopus_studio.agent_claude import model_choice

    entry = {
        "value": "opus",
        "displayName": "Opus",
        "description": "For complex work",
        "supportsEffort": True,
        "supportedEffortLevels": ["low", "high"],
    }
    opus = model_choice(entry, "default")
    assert (opus.id, opus.name, opus.efforts, opus.is_default) == (
        "opus",
        "Opus",
        ["low", "high"],
        False,
    )
    assert model_choice(entry, "opus").is_default
    # A model without effort levels offers none, whatever else the entry says.
    plain = model_choice({"value": "old", "supportedEffortLevels": ["low"]}, "default")
    assert (plain.name, plain.efforts) == ("old", [])


@pytest.mark.parametrize(
    ("model", "effort", "problem"),
    [
        (None, None, None),
        ("small", "low", None),
        (None, "max", None),
        ("small", None, None),
        ("gone", None, "no model 'gone'"),
        ("small", "max", "takes no effort 'max'"),
        ("old", "low", "it takes: none"),
    ],
)
def test_a_model_and_effort_are_checked_against_the_agents_list(model, effort, problem):
    from optopus_studio.agent import check_model_choice
    from optopus_studio.protocol import ModelChoice

    models = [
        ModelChoice(id="big", name="Big", efforts=["low", "max"], is_default=True),
        ModelChoice(id="small", name="Small", efforts=["low"]),
        ModelChoice(id="old", name="Old", efforts=[]),
    ]
    said = check_model_choice(models, model, effort)
    assert said == problem if problem is None else problem in said
    no_default = [ModelChoice(id="a", name="A", efforts=["low"])]
    assert "choose a model" in check_model_choice(no_default, None, "low")


def test_the_web_search_setting_is_kept_per_project_and_not_changed_mid_turn(home):
    from optopus_studio.agent import AgentSession

    project = Project.create(home)
    session = AgentSession(project, Recorder())
    assert not session.web_search
    asyncio.run(session.set_web_search(True))
    assert project.meta()["web_search"] is True
    assert AgentSession(project, Recorder()).web_search
    session.busy = True
    with pytest.raises(ProjectError, match="still working"):
        asyncio.run(session.set_web_search(False))


def test_a_new_project_starts_on_the_agent_named_or_the_first_that_can_run(home, monkeypatch):
    from optopus_studio.agent import AgentSession

    def agent(**meta):
        project = Project.create(home)
        project.set_meta(**meta)
        return AgentSession(project, Recorder()).agent

    assert agent() == "claude"
    monkeypatch.setenv("OPTOPUS_STUDIO_AGENT", "codex")
    assert agent() == "codex"
    # A project from before the choice has a Claude session.
    assert agent(session_id="a-claude-session") == "claude"
    assert agent(agent="claude") == "claude"


TSP_GENERATOR = """\
import random


def generate(seed, n=30):
    rng = random.Random(seed)
    return {"cities": [{"name": f"C{i}", "x": rng.uniform(0, 100), "y": rng.uniform(0, 100)}
                       for i in range(n)]}
"""


def test_the_benchmark_is_built_and_a_change_evaluated_through_the_tools(home):
    project = example_project("tsp", home)
    tools = Tools(project, Recorder())
    assert "train: none" in text(call(tools.bench_list))
    project.write_file("generate.py", TSP_GENERATOR)
    for seed, split in ((1, "train"), (2, "train"), (3, "validation")):
        result = call(
            tools.bench_add,
            name=f"g{seed}",
            split=split,
            source="generate",
            seed=seed,
            params={"n": 25},
        )
        assert not result["is_error"], text(result)
    assert text(result) == "validation instance 'g3' from generate.py seed 3, n=25 (cities: 25)"
    listed = text(call(tools.bench_settings, runs=3, max_duration_secs=0, max_iteration=2000))
    assert "budget per run {'max_iteration': 2000}" in listed
    assert "validation: g3 (generate.py seed 3, n=25)" in listed

    assert not call(tools.run_solver)["is_error"]
    solve = json.loads(project.read_file("solve.json"))
    walk = {"kind": "RandomWalk", "neighbor": "TwoOpt", "stop": {}}
    project.write_file("solve.json", json.dumps({**solve, "heuristic": walk}))
    tools.broadcast.events.clear()
    result = call(tools.evaluate, baseline_rev=1, note="a random walk")
    assert not result["is_error"], text(result)
    assert text(result).endswith("verdict: WORSE")
    # Two sides of the two train instances, then the evaluation to show.
    progress = [(e.done, e.total) for e in tools.broadcast.events if isinstance(e, BenchProgress)]
    assert progress == [(1, 4), (2, 4), (3, 4), (4, 4)]
    assert isinstance(tools.broadcast.events[-1], BenchChanged)
    assert project.revisions() == [1]
    result = call(tools.restore_revision, rev=1)
    assert json.loads(project.read_file("solve.json")) == solve
    assert "- a random walk" in text(call(tools.bench_list))
    assert text(call(tools.evaluate, baseline_rev=1, split="validation")).endswith("SAME")

    hot = [{"name": "initial_temperature", "low": 1e4, "high": 1e6, "log": True}]
    result = call(tools.tune, rev=1, space=hot, budget=40)
    assert not result["is_error"], text(result)
    assert "solve.json is unchanged" in text(result)
    assert "tunings:\n  1: SimulatedAnnealing of revision 1" in text(call(tools.bench_list))
    tools.broadcast.events.clear()
    space = [{"name": "initial_temperature", "low": 0.1, "high": 1e5, "log": True}]
    result = call(tools.tune, rev=1, space=space, budget=80)
    assert "on validation" in text(result), text(result)
    tasks = {e.task for e in tools.broadcast.events if isinstance(e, BenchProgress)}
    assert tasks == {"tuning", "evaluation"}
    assert any(isinstance(e, FilesChanged) for e in tools.broadcast.events)
    with pytest.raises(ProjectError, match="nothing at 'search'"):
        call(tools.tune, rev=1, space=[{"name": "search.x", "low": 0, "high": 1}], budget=40)
    with pytest.raises(ProjectError, match="either 'space'"):
        call(tools.tune, rev=1, budget=40)
    result = call(tools.tune, rev=1, spaces={"SimulatedAnnealing": hot}, budget=40)
    assert "variant SimulatedAnnealing of revision 1" in text(result), text(result)

    with pytest.raises(ProjectError, match="has one heuristic"):
        call(tools.profile, rev=1)
    heuristics = [
        {"label": "SA", "heuristic": solve["heuristic"]},
        {"label": "RW", "heuristic": walk},
    ]
    project.write_file("solve.json", json.dumps({"heuristics": heuristics, "runs": 1, "seed": 0}))
    tools.broadcast.events.clear()
    result = call(tools.profile)
    assert text(result).startswith("profile 1: 2 heuristics of the work files"), text(result)
    assert "  RW: rank 2.00" in text(result)
    tasks = {e.task for e in tools.broadcast.events if isinstance(e, BenchProgress)}
    assert tasks == {"profile"}
    assert isinstance(tools.broadcast.events[-1], BenchChanged)
    assert "profiles:\n  1: the work files on train, best first: SA, RW" in text(
        call(tools.bench_list)
    )


def test_bench_add_takes_a_revision_the_instance_or_an_upload(home):
    project = example_project("knapsack", home)
    tools = Tools(project, Recorder())
    project.snapshot()
    assert text(call(tools.bench_add, name="r1", split="train", source="rev:1")).startswith(
        "train instance 'r1' from revision 1"
    )
    assert "from instance.json" in text(
        call(tools.bench_add, name="now", split="validation", source="instance")
    )
    project.save_upload("items.csv", b"name,value,weight\na,3,2\nb,4,3\n")
    with pytest.raises(ProjectError, match='"key" names the key'):
        call(tools.bench_add, name="up", split="train", source="upload:items.csv")
    result = call(tools.bench_add, name="up", split="train", source="upload:items.csv", key="items")
    assert text(result).startswith("train instance 'up' from items.csv as instance[\"items\"]")
    from optopus_studio import bench

    entry = next(i for i in bench.load_spec(project).instances if i.name == "up")
    instance = bench.read_instance(project, entry)
    assert instance["items"] == [
        {"name": "a", "value": 3, "weight": 2},
        {"name": "b", "value": 4, "weight": 3},
    ]
    assert instance["capacity"] == json.loads(project.read_file("instance.json"))["capacity"]
    for source, says in (
        ("generate", "write generate.py first"),
        ("case:0123456789ab", "no case"),
        ("elsewhere", "unknown source"),
    ):
        with pytest.raises(ProjectError, match=says):
            call(tools.bench_add, name="x", split="train", source=source)


def test_a_generator_that_fails_is_reported(home):
    project = example_project("tsp", home)
    tools = Tools(project, Recorder())
    project.write_file("generate.py", "def generate(seed):\n    return [seed]\n")
    with pytest.raises(ProjectError, match="not a dict"):
        call(tools.bench_add, name="x", split="train", source="generate")
