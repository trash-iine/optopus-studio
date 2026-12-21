"""The server, without the agent: projects, the snapshot, revision selection."""

import asyncio

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from optopus_studio import agent, bench
from optopus_studio import app as app_module
from optopus_studio.agent import Tools
from optopus_studio.projects import Project
from optopus_studio.protocol import ChatEntry, ModelChoice
from tests.conftest import example_project


@pytest.fixture
def client():
    app_module.hubs.clear()
    with TestClient(app_module.app) as client:
        yield client
    app_module.hubs.clear()


def test_a_new_project_starts_empty(client):
    project_id = client.post("/api/projects").json()["id"]
    assert client.get("/api/projects").json() == [
        {"id": project_id, "title": None, "imported_from": None}
    ]
    with client.websocket_connect(f"/api/projects/{project_id}/ws") as ws:
        snapshot = ws.receive_json()
    assert snapshot["type"] == "snapshot"
    assert snapshot["revisions"] == []
    assert snapshot["busy"] is False
    assert snapshot["agent"] == "claude"
    assert [a["name"] for a in snapshot["agents"]] == ["claude", "codex"]


def test_a_project_switches_to_an_agent_that_can_run(client, home, monkeypatch, tmp_path):
    project_id = client.post("/api/projects").json()["id"]
    with client.websocket_connect(f"/api/projects/{project_id}/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "select_agent", "agent": "codex"})
        refused = ws.receive_json()
        assert refused["type"] == "turn_end"
        assert "codex cannot run here" in refused["error"]

        codex = tmp_path / "codex"
        codex.write_text("#!/bin/sh\necho codex-cli 0.153.4\n")
        codex.chmod(0o755)
        monkeypatch.setenv("OPTOPUS_STUDIO_CODEX", str(codex))
        ws.send_json({"type": "select_agent", "agent": "codex"})
        assert ws.receive_json() == {
            "type": "agent_selected",
            "agent": "codex",
            "model": None,
            "effort": None,
        }
    assert Project.open(project_id, home).meta()["agent"] == "codex"
    with client.websocket_connect(f"/api/projects/{project_id}/ws") as ws:
        assert ws.receive_json()["agent"] == "codex"


def test_the_agent_is_let_search_the_web_per_project(client, home):
    project_id = client.post("/api/projects").json()["id"]
    with client.websocket_connect(f"/api/projects/{project_id}/ws") as ws:
        assert ws.receive_json()["web_search"] is False
        ws.send_json({"type": "set_web_search", "enabled": True})
        assert ws.receive_json() == {"type": "web_search_changed", "enabled": True}
    assert Project.open(project_id, home).meta()["web_search"] is True
    with client.websocket_connect(f"/api/projects/{project_id}/ws") as ws:
        assert ws.receive_json()["web_search"] is True


MODELS = [
    ModelChoice(id="big", name="Big", efforts=["low", "high"], is_default=True),
    ModelChoice(id="small", name="Small", efforts=[]),
]


def test_an_agents_models_are_served_as_it_lists_them(client, monkeypatch):
    monkeypatch.setitem(agent._model_lists, "claude", MODELS)
    listed = client.get("/api/agents/claude/models").json()
    assert [m["id"] for m in listed["models"]] == ["big", "small"]
    assert listed["error"] is None
    assert client.get("/api/agents/nobody/models").status_code == 422


def test_an_agent_that_cannot_list_its_models_says_why(client, monkeypatch):
    monkeypatch.setenv("OPTOPUS_STUDIO_CODEX", "/nonexistent/codex")
    listed = client.get("/api/agents/codex/models").json()
    assert listed["models"] == []
    assert "codex cannot run here" in listed["error"]


def test_the_model_and_effort_are_chosen_per_project_and_agent(client, home, monkeypatch):
    monkeypatch.setitem(agent._model_lists, "claude", MODELS)
    project_id = client.post("/api/projects").json()["id"]
    with client.websocket_connect(f"/api/projects/{project_id}/ws") as ws:
        snapshot = ws.receive_json()
        assert (snapshot["model"], snapshot["effort"]) == (None, None)
        ws.send_json({"type": "select_model", "model": "big", "effort": "high"})
        assert ws.receive_json() == {"type": "model_selected", "model": "big", "effort": "high"}
        ws.send_json({"type": "select_model", "model": "small", "effort": "high"})
        refused = ws.receive_json()
        assert refused["type"] == "turn_end"
        assert "takes no effort 'high'" in refused["error"]
    assert Project.open(project_id, home).meta()["models"] == {
        "claude": {"model": "big", "effort": "high"}
    }
    with client.websocket_connect(f"/api/projects/{project_id}/ws") as ws:
        snapshot = ws.receive_json()
        assert (snapshot["model"], snapshot["effort"]) == ("big", "high")


def test_an_unknown_project_closes_the_socket(client):
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        client.websocket_connect("/api/projects/0123456789ab/ws") as ws,
    ):
        ws.receive_json()
    assert closed.value.code == 4404


def test_an_earlier_revision_can_be_selected(client, home):
    project = example_project("knapsack", home)
    tools = Tools(project, lambda event: asyncio.sleep(0))
    asyncio.run(tools.run_solver({"runs": 1}))
    project.write_file(
        "solve.json",
        '{"heuristic": {"kind": "LocalSearch", "neighbor": "Flip", '
        '"stop": {"max_iteration": 10}}, "runs": 1, "seed": 0}',
    )
    asyncio.run(tools.run_solver({}))

    with client.websocket_connect(f"/api/projects/{project.id}/ws") as ws:
        latest = ws.receive_json()
        assert latest["rev"] == 2
        assert latest["revisions"] == [1, 2]
        ws.send_json({"type": "select_revision", "rev": 1})
        first = ws.receive_json()
        assert first["rev"] == 1
        assert "SimulatedAnnealing" in first["files"]["solve.json"]
        assert first["view"]["views"][0]["type"] == "kpi"
        ws.send_json({"type": "select_revision", "rev": 7})
        assert "no revision 7" in ws.receive_json()["error"]
        ws.send_json({"type": "nonsense"})
        assert "bad message" in ws.receive_json()["error"]
    assert Project.open(project.id).revisions() == [1, 2]


def test_a_revision_is_served_for_comparison(client, home):
    project = example_project("tsp", home)
    asyncio.run(Tools(project, lambda event: asyncio.sleep(0)).run_solver({"runs": 1}))
    detail = client.get(f"/api/projects/{project.id}/revisions/1").json()
    assert detail["rev"] == 1
    assert detail["summary"]["variants"] == ["SimulatedAnnealing"]
    assert detail["summary"]["heuristics"][0]["heuristic"]["kind"] == "SimulatedAnnealing"
    assert detail["summary"]["seed"] == 0
    assert detail["baseline"] is None
    assert set(detail["files"]) == {
        "instance.json",
        "model.py",
        "view.py",
        "solve.json",
        "rust/main.rs",
    }
    assert client.get(f"/api/projects/{project.id}/revisions/2").status_code == 404
    assert client.get("/api/projects/0123456789ab/revisions/1").status_code == 404


def test_a_file_is_attached_by_posting_its_content(client, home):
    project_id = client.post("/api/projects").json()["id"]
    response = client.post(
        f"/api/projects/{project_id}/uploads", params={"name": "stores.csv"}, content=b"a,b\n1,2\n"
    )
    assert response.json() == {"name": "stores.csv"}
    assert Project.open(project_id).uploads() == ["stores.csv"]
    bad = client.post(f"/api/projects/{project_id}/uploads", params={"name": "x.exe"}, content=b"")
    assert bad.status_code == 400


def test_a_project_is_handed_over_as_a_zip(client, home):
    project = example_project("tsp", home)
    project.append_chat(ChatEntry(role="user", text="visit every city"))
    asyncio.run(Tools(project, lambda event: asyncio.sleep(0)).run_solver({"runs": 1}))
    exported = client.get(f"/api/projects/{project.id}/export")
    assert exported.headers["content-type"] == "application/zip"
    assert f"optopus-studio-{project.id}.zip" in exported.headers["content-disposition"]

    copy_id = client.post("/api/projects/import", content=exported.content).json()["id"]
    assert client.get("/api/projects").json()[0] == {
        "id": copy_id,
        "title": "visit every city",
        "imported_from": project.id,
    }
    assert client.get(f"/api/projects/{copy_id}/revisions/1").json()["summary"]["runs"]
    assert client.post("/api/projects/import", content=b"hello").status_code == 400
    assert client.get("/api/projects/0123456789ab/export").status_code == 404


def test_the_benchmark_is_served_for_the_improve_tab(client, home):
    project = example_project("tsp", home)
    bench.add_instance(project, "given", "train", "instance.json", {"cities": []})
    state = client.get(f"/api/projects/{project.id}/bench").json()
    assert [i["name"] for i in state["spec"]["instances"]] == ["given"]
    assert state["evaluations"] == []
    assert state["tunings"] == []
    assert client.get("/api/projects/0123456789ab/bench").status_code == 404


PNG = b"\x89PNG\r\n\x1a\n"


def test_an_attached_image_is_served_and_no_other_upload(client, home):
    project_id = client.post("/api/projects").json()["id"]
    url = f"/api/projects/{project_id}/uploads"
    # As a browser names a pasted image, with a name that has to be escaped in the address.
    kept = client.post(url, params={"name": "\u56f3 1.png"}, content=PNG).json()["name"]
    client.post(url, params={"name": "a.csv"}, content=b"a\n1\n")

    image = client.get(f"{url}/{kept}")
    assert (image.content, image.headers["content-type"]) == (PNG, "image/png")
    assert image.headers["x-content-type-options"] == "nosniff"
    for name in ("a.csv", "gone.png", "..%2Fmeta.json"):
        assert client.get(f"{url}/{name}").status_code == 404


def test_a_message_names_only_attached_images(client, home):
    project_id = client.post("/api/projects").json()["id"]
    with client.websocket_connect(f"/api/projects/{project_id}/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "user_message", "text": "look", "images": ["gone.png"]})
        assert "no upload" in ws.receive_json()["error"]
        ws.send_json({"type": "user_message", "text": "look", "images": ["a.png"] * 21})
        assert "up to 20 images" in ws.receive_json()["error"]
    assert Project.open(project_id).chat() == []
