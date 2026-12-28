"""``schemacast serve``: POST /cast against a scripted model."""

import copy
import subprocess
import sys

import pytest
import yaml
from conftest import DATA
from fastapi.testclient import TestClient
from test_cast import ANN, ANN_REPLY, NOTE, NOTE_REPLY

from schemacast.config import CacheSettings, SchemaCastSettings, ServeSettings
from schemacast.serve import create_app

KEY = "s3cret"
AUTH = {"Authorization": f"Bearer {KEY}"}
SCHEMA = yaml.safe_load((DATA / "plant.yaml").read_text())


def _body(*episodes, **options):
    return {
        "schema": SCHEMA,
        "episodes": [e.model_dump(mode="json") for e in episodes],
        "options": options,
    }


@pytest.fixture
def make_service(make_client):
    def _build(routes=None, serve=None, **client):
        llm, endpoint = make_client(routes=routes or {}, **client)
        app = create_app(
            SchemaCastSettings(),
            serve or ServeSettings(api_key=KEY),
            client=llm,
        )
        return TestClient(app), endpoint

    return _build


def test_health_needs_no_key(make_service):
    service, _ = make_service()
    body = service.get("/health").json()
    assert body["status"] == "ok" and body["auth_configured"] is True


def test_a_cast_returns_what_the_cli_writes(make_service):
    service, endpoint = make_service({"m1": [ANN_REPLY], "m2": [NOTE_REPLY]})
    response = service.post("/cast", json=_body(ANN, NOTE), headers=AUTH)

    assert response.status_code == 200, response.text
    body = response.json()
    assert [e["status"] for e in body["episodes"]] == ["ok", "ok"]
    assert body["graph"]["data"]["vertices"]["Machine"] == [
        {"serial": "S-7", "power": 200.0}
    ]
    assert body["graph"]["schema"]["metadata"]["name"] == "plant"
    assert {g["kind"] for g in body["groundings"]} == {"vertex", "edge", "property"}
    assert [r["record"] for r in body["quarantine"]] == ["unmapped"]
    assert body["manifest"]["episodes"] == 2
    assert body["manifest"]["output_format_version"] == 7
    assert len(endpoint.requests) == 2


def test_cast_mentions_are_record_graphs_with_text_evidence(make_service):
    service, _ = make_service({"m1": [ANN_REPLY], "m2": [NOTE_REPLY]})
    body = service.post("/cast", json=_body(ANN, NOTE), headers=AUTH).json()

    machine = body["mentions"][0]["records"][1]
    assert (machine["type"], machine["may_create"]) == ("Machine", True)
    assert set(machine["evidence"]) == {"quote", "span"}
    assert machine["evidence"]["quote"] == "press S-7"
    assert set(machine["evidence"]["span"]) == {"start", "end"}
    assert machine["props"]["serial"]["evidence"]["quote"] == "S-7"
    assert body["mentions"][0]["relations"][0]["evidence"]["quote"] == (
        "operates press S-7"
    )
    assert "unmapped" not in body["mentions"][1]
    (item,) = body["unmapped"]["m2"]
    assert (item["quote"], item["note"]) == (
        "Opened a work order",
        "work orders not modelled here",
    )
    assert set(body["unmapped"]) == {"m2"}
    assert body["staged"] == {"records": [], "relations": []}


def test_a_schema_with_derived_and_member_types_casts(make_service):
    schema = copy.deepcopy(SCHEMA)
    types = {v["name"]: v for v in schema["core_schema"]["vertex_config"]["vertices"]}
    types["Person"]["derived"] = True
    types["Sensor"]["member_of"] = {
        "type": "Machine",
        "via": {"source": "Sensor", "target": "Machine", "relation": "MOUNTED_ON"},
    }
    service, _ = make_service({"m1": [ANN_REPLY]})
    body = {**_body(ANN), "schema": schema}
    response = service.post("/cast", json=body, headers=AUTH)

    assert response.status_code == 200, response.text
    vertices = response.json()["graph"]["data"]["vertices"]
    assert vertices["Person"] == [{"email": "ann@x.com"}]


def test_a_wrong_or_missing_key_is_refused(make_service):
    service, endpoint = make_service()
    assert service.post("/cast", json=_body(ANN)).status_code == 401
    wrong = {"Authorization": "Bearer nope"}
    assert service.post("/cast", json=_body(ANN), headers=wrong).status_code == 401
    assert endpoint.requests == []


def test_no_configured_key_fails_closed(make_service):
    service, endpoint = make_service(serve=ServeSettings())
    response = service.post("/cast", json=_body(ANN), headers=AUTH)
    assert response.status_code == 503
    assert "SCHEMACAST_SERVE_API_KEY" in response.json()["detail"]
    assert endpoint.requests == []


def test_anonymous_serving_is_explicit(make_service):
    service, _ = make_service(
        {"m1": [ANN_REPLY]}, serve=ServeSettings(allow_anonymous=True)
    )
    assert service.post("/cast", json=_body(ANN)).status_code == 200


def test_the_batch_is_capped(make_service):
    service, endpoint = make_service(serve=ServeSettings(api_key=KEY, max_episodes=1))
    response = service.post("/cast", json=_body(ANN, NOTE), headers=AUTH)
    assert response.status_code == 413
    assert endpoint.requests == []


def test_a_strict_miss_is_a_409_that_says_what_changed(make_service):
    service, _ = make_service({"m1": [ANN_REPLY]})
    assert service.post("/cast", json=_body(ANN), headers=AUTH).status_code == 200

    replay, endpoint = make_service(cache=CacheSettings(require_hit=True))
    changed = ANN.model_copy(update={"text": ANN.text + " Twice."})
    response = replay.post("/cast", json=_body(changed), headers=AUTH)

    assert response.status_code == 409
    assert endpoint.requests == []
    body = response.json()
    assert "require hits" in body["detail"]
    miss = body["miss"]
    assert (miss["stage"], miss["source_id"]) == ("cast", ANN.source_id)
    assert miss["nearest"] is not None and "+" in miss["diff"]


def test_a_mapping_that_is_no_schema_is_refused(make_service):
    service, _ = make_service()
    body = {**_body(ANN), "schema": {"vertices": []}}
    assert service.post("/cast", json=body, headers=AUTH).status_code == 422


def test_options_reach_the_cast(make_service):
    service, endpoint = make_service({"m1": [ANN_REPLY]})
    body = _body(ANN, user_instruction="Prefer serial numbers.", slice_max_tokens=None)
    assert service.post("/cast", json=body, headers=AUTH).status_code == 200
    assert "Prefer serial numbers." in endpoint.requests[0]["messages"][1]["content"]


def test_a_model_fault_fails_the_episode_not_the_request(make_service):
    from conftest import error

    service, _ = make_service({"m1": [error(429, "Rate limit")], "m2": [NOTE_REPLY]})
    body = service.post("/cast", json=_body(ANN, NOTE), headers=AUTH).json()
    assert [e["failure"] for e in body["episodes"]] == ["provider_error", None]


def test_a_misconfigured_model_is_a_service_error(make_service):
    service, _ = make_service({"m1": [ANN_REPLY]}, api_key=None)
    response = service.post("/cast", json=_body(ANN), headers=AUTH)
    assert response.status_code == 503


def test_importing_the_service_loads_nothing_heavy():
    probe = (
        "import sys, schemacast.serve\n"
        "print(','.join(m for m in ('numpy', 'pandas', 'rdflib', 'torch') "
        "if m in sys.modules))"
    )
    loaded = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert loaded == ""


def test_a_compact_schema_is_served_like_a_graflo_one(make_service):
    import json
    from pathlib import Path

    from graflo.architecture.evolution.layout import layout_payload
    from graflo.interop.compact import to_compact

    from schemacast.episode import read_episodes
    from schemacast.schema_io import load_schema, schema_from_mapping

    tickets = Path(__file__).parents[1] / "examples" / "tickets"
    replies = json.loads((DATA / "tickets_replies.json").read_text(encoding="utf-8"))
    (episode, *_) = read_episodes(tickets / "episodes.jsonl")
    episodes = [episode.model_dump(mode="json")]

    graphs = []
    for schema in (
        yaml.safe_load((tickets / "schema.yaml").read_text()),
        to_compact(load_schema(tickets / "schema.yaml")),
    ):
        service, _ = make_service({"mail-1041": [json.dumps(replies["mail-1041"][0])]})
        body = {"schema": schema, "episodes": episodes, "options": {}}
        response = service.post("/cast", json=body, headers=AUTH)
        assert response.status_code == 200, response.text
        graphs.append(response.json()["graph"])

    def written(graph: dict) -> tuple[dict, dict]:
        """The graph, and its schema in written order: the notation sorts."""
        schema = schema_from_mapping(graph.pop("schema"))
        return graph, layout_payload(schema, schema.to_minimal_canonical_dict())

    assert written(graphs[0]) == written(graphs[1])


def test_the_model_route_needs_the_key_and_names_what_a_cast_reports(make_service):
    service, _ = make_service({"m1": [ANN_REPLY]})
    assert service.get("/model").status_code == 401

    info = service.get("/model", headers=AUTH).json()
    cast = service.post("/cast", json=_body(ANN), headers=AUTH).json()
    assert info["model"] == cast["manifest"]["model"]
    assert info["output_format_version"] == cast["manifest"]["output_format_version"]
    assert "model" not in service.get("/health").json()
