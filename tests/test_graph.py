from pathlib import Path

from platform_agent import graph

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT / "examples" / "platform.yaml"


class FakeLLM:
    """Stands in for ResilientLLM: returns queued responses per role and records payloads."""
    name = "fake"

    def __init__(self, responses):
        self.responses, self.calls = responses, []

    def generate(self, role, payload, on_call=None):
        self.calls.append((role, payload))
        return dict(self.responses[role].pop(0))


def run(tmp_path, **kw):
    events = []
    o = graph.Options(run_id="t", run_dir=tmp_path / "run", platform_file=PLATFORM, out_dir=tmp_path / "ws",
                      on_event=lambda k, d: events.append((k, d)), **kw)
    state = graph.build(o).invoke({"status": "running"})
    return state, events, o


def test_offline_run_generates_platform_and_service(tmp_path):
    state, events, o = run(tmp_path, service_file=ROOT / "examples" / "services" / "url-shortener.yaml")
    assert state["status"] == "generated", state.get("stop_reason")
    assert state["include_platform"] is True
    assert (tmp_path / "ws" / "charts" / "url-shortener" / "Chart.yaml").exists()
    assert [d["node"] for k, d in events if k == "node_started"] == graph.NODES
    body = graph.pr_body(state, o)
    assert "Validation" in body and "url-shortener" in body


def test_second_service_reuses_existing_platform(tmp_path):
    run(tmp_path, service_file=ROOT / "examples" / "services" / "url-shortener.yaml")
    (tmp_path / "svc.yaml").write_text("name: worker\nimage: worker\nport: 9000\n")
    state, _, _ = run(tmp_path, service_file=tmp_path / "svc.yaml")
    assert state["status"] == "generated"
    assert state["include_platform"] is False
    assert all(not p.startswith("terraform/platform/") for p in state["changes"])


def test_description_needs_a_model(tmp_path):
    state, _, _ = run(tmp_path, description="a python api")
    assert state["status"] == "invalid_spec" and "needs a model" in state["stop_reason"]


def test_model_spec_is_validated_and_repaired_once(tmp_path):
    llm = FakeLLM({
        "spec": [{"name": "Orders API", "image": "orders", "port": 80},                       # invalid twice
                 {"name": "orders-api", "image": "orders", "port": 8080, "assumptions": ["port 8080"]}],
        "review": [{"summary": "ok", "findings": [{"severity": "low", "file": "x", "issue": "i",
                                                   "recommendation": "r"}]}],
    })
    state, events, o = run(tmp_path, description="orders API", llm=llm, llm_kind="fake")
    assert state["status"] == "generated", state.get("stop_reason")
    assert state["service"]["name"] == "orders-api" and state["assumptions"] == ["port 8080"]
    assert "previous_errors" in llm.calls[1][1]                       # the model was told what was wrong
    assert any(k == "spec_rejected" for k, _ in events)
    assert "Model review" in graph.pr_body(state, o)


def test_model_cannot_smuggle_a_secret_into_the_spec(tmp_path):
    bad = {"name": "api", "image": "api", "port": 8080, "env": {"DB": "Server=x;Password=hunter2;"}}
    llm = FakeLLM({"spec": [bad, bad]})
    state, _, _ = run(tmp_path, description="api", llm=llm, llm_kind="fake")
    assert state["status"] == "invalid_spec"
    assert not (tmp_path / "ws" / "charts").exists()                  # nothing was generated
