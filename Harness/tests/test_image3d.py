"""Offline candidate evidence checks; synthetic files are not geometry/appearance acceptance."""
import base64
import io
import json
import subprocess

import httpx
from PIL import Image
import pytest
import trimesh

from printlab import core, image3d


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "ROOT", tmp_path)
    core.new_project("Synthetic Image3D")
    pp = core.project_path("P001")
    source = pp / "Sources/reference.png"
    source.write_bytes(b"synthetic reference")
    folder = pp / "Design/Candidates/synthetic"
    folder.mkdir(parents=True)
    artifacts = {}
    for name in ("raw-normalized.glb", "shape-mm.ply", "shape-mm.stl", "candidate-geometry-only.3mf", "conditioning.png"):
        (folder / name).write_bytes(b"synthetic artifact " + name.encode())
        artifacts[name] = core.digest(folder / name)
    views = {}
    for name in ("front", "right", "back", "quarter", "top"):
        f = folder / f"gray-{name}.png"
        f.write_bytes(b"synthetic render " + name.encode())
        views[name] = {"sha256": core.digest(f)}
    core.write_json(folder / "manifest.json", {
        "status": "generated_unreviewed", "reference": {"path": str(source), "sha256": core.digest(source)},
        "conditioning": {"path": "conditioning.png", "sha256": artifacts.pop("conditioning.png")},
        "artifacts": artifacts,
    })
    core.write_json(folder / "render-record.json", {"mesh_sha256": artifacts["shape-mm.ply"], "views": views})
    return pp, folder


def test_integrity_is_not_appearance_or_print_acceptance(candidate):
    result = image3d.inspect("P001", "synthetic")
    assert result["integrity"] == "passed"
    assert result["functional_scope"] == "untested"
    assert result["print_ready"] is False
    assert result["print_authorized"] is False


@pytest.mark.parametrize("name", ["shape-mm.ply", "gray-front.png", "conditioning.png", "candidate-geometry-only.3mf"])
def test_replaced_mesh_preview_or_conditioning_invalidates_evidence(candidate, name):
    _, folder = candidate
    (folder / name).write_bytes(b"changed after generation")
    assert image3d.inspect("P001", "synthetic")["integrity"] == "failed"


def test_different_source_or_rendered_mesh_invalidates_evidence(candidate):
    pp, folder = candidate
    (pp / "Sources/reference.png").write_bytes(b"another concept")
    r = json.loads((folder / "render-record.json").read_text())
    r["mesh_sha256"] = "other mesh"
    core.write_json(folder / "render-record.json", r)
    result = image3d.inspect("P001", "synthetic")
    assert result["integrity"] == "failed"
    assert any("Rendered mesh" in issue for issue in result["issues"])


def test_failed_generation_is_never_completed(candidate):
    _, folder = candidate
    m = core.read_json(folder / "manifest.json")
    m["status"] = "failed"
    core.write_json(folder / "manifest.json", m)
    assert image3d.inspect("P001", "synthetic")["integrity"] == "failed"


def test_candidate_path_cannot_escape_project(candidate):
    with pytest.raises(core.WorkflowError):
        image3d.inspect("P001", "../../other")


def fake_runtime(folder, monkeypatch):
    runtime = folder / "fake-runtime"
    runtime.write_bytes(b"offline test only")
    monkeypatch.setattr(image3d, "toolchain", lambda: {"python": runtime, "worker": runtime})


def test_existing_candidate_cannot_overwrite_prior_log(candidate, monkeypatch):
    _, folder = candidate
    fake_runtime(folder, monkeypatch)
    log = folder / "inference.log"
    log.write_text("original evidence")
    with pytest.raises(core.WorkflowError, match="already exists"):
        image3d.generate("P001", "Sources/reference.png", "synthetic", None, 60, 30, 256, 42, 8)
    assert log.read_text() == "original evidence"


def test_generation_timeout_preserves_log_and_explicit_failure(candidate, monkeypatch):
    pp, folder = candidate
    fake_runtime(folder, monkeypatch)
    out = pp / "Design/Candidates/timeout"
    def timed_out(command, **kwargs):
        out.mkdir()
        core.write_json(out / "manifest.json", {"status": "generating"})
        raise subprocess.TimeoutExpired(command, 900, output=b"partial progress", stderr=b"diagnostic")
    monkeypatch.setattr(image3d.subprocess, "run", timed_out)
    with pytest.raises(core.WorkflowError, match="timed out"):
        image3d.generate("P001", "Sources/reference.png", "timeout", None, 60, 30, 256, 42, 8)
    assert core.read_json(out / "manifest.json")["status"] == "generation_timed_out"
    assert "partial progress" in (out / "inference.log").read_text()
    assert image3d.inspect("P001", "timeout")["integrity"] == "failed"


def test_failed_inspection_has_failure_exit_status(candidate, monkeypatch, capsys):
    from printlab import cli
    _, folder = candidate
    (folder / "gray-front.png").write_bytes(b"stale")
    assert cli.main(["image3d", "inspect", "P001", "--candidate", "synthetic"]) == 2
    assert json.loads(capsys.readouterr().out)["integrity"] == "failed"


def test_eight_view_renderer_cannot_pass_with_missing_new_angles(candidate):
    _, folder = candidate
    record = core.read_json(folder / "render-record.json")
    record["view_schema"] = "eight-view-v2"
    core.write_json(folder / "render-record.json", record)
    assert image3d.inspect("P001", "synthetic")["integrity"] == "failed"
    for view in ("left", "bottom", "back_quarter"):
        f = folder / f"gray-{view}.png"
        f.write_bytes(b"synthetic new view " + view.encode())
        record["views"][view] = {"sha256": core.digest(f)}
    core.write_json(folder / "render-record.json", record)
    assert image3d.inspect("P001", "synthetic")["integrity"] == "passed"


@pytest.fixture
def meshy_candidate(candidate, monkeypatch):
    pp, _ = candidate
    Image.new("RGBA", (48, 60), (40, 70, 90, 255)).save(pp / "Sources/reference.png")
    monkeypatch.setenv("MESHY_API_KEY", "dummy-meshy-key")
    return pp / "Design/Candidates/cloud"


def generate_meshy(crop=None, name="cloud"):
    return image3d.generate("P001", "Sources/reference.png", name, crop, 60, 30, 256, 42, 8,
                            provider="meshy")


def mock_meshy_http(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setattr(image3d.time, "sleep", lambda _: None)


def test_meshy_doctor_checks_key_without_exposing_it(monkeypatch):
    monkeypatch.delenv("MESHY_API_KEY", raising=False)
    assert image3d.doctor(provider="meshy") == {
        "status": "incomplete", "provider": "meshy", "api_key_configured": False, "model": "latest",
        "capability": "appearance mesh candidate only", "print_authorized": False,
    }
    monkeypatch.setenv("MESHY_API_KEY", "dummy-meshy-key")
    result = image3d.doctor(provider="meshy")
    assert result["status"] == "available"
    assert result["api_key_configured"] is True
    assert "dummy-meshy-key" not in json.dumps(result)


def test_meshy_doctor_reports_missing_dependency(monkeypatch):
    monkeypatch.setenv("MESHY_API_KEY", "dummy-meshy-key")
    monkeypatch.setattr(image3d, "find_spec", lambda name: None if name == "trimesh" else object())
    assert image3d.doctor(provider="meshy")["status"] == "incomplete"


def test_meshy_missing_key_does_not_create_candidate(meshy_candidate, monkeypatch):
    monkeypatch.delenv("MESHY_API_KEY")
    with pytest.raises(core.WorkflowError, match="Set MESHY_API_KEY"):
        generate_meshy()
    assert not meshy_candidate.exists()


@pytest.mark.parametrize("nested_output", [True, False])
def test_meshy_v2_creates_a_scaled_inspectable_candidate(meshy_candidate, monkeypatch, nested_output):
    output = meshy_candidate
    pp = output.parents[2]
    glb = trimesh.creation.box(extents=[2, 3, 4]).export(file_type="glb")
    calls = []
    asset_url = "https://assets.example.test/mesh.glb"

    def request(req):
        url = str(req.url)
        calls.append((req.method, url))
        assert req.headers["User-Agent"] == "PrintLab/1.0.0"
        if url == asset_url:
            assert "Authorization" not in req.headers
            return httpx.Response(200, content=glb)
        assert req.headers["Authorization"] == "Bearer dummy-meshy-key"
        if req.method == "POST":
            params = json.loads(req.content)
            assert params == {"ai_model": "latest", "should_texture": False, "image_url": params["image_url"]}
            prefix, encoded = params["image_url"].split(",", 1)
            assert prefix == "data:image/png;base64"
            assert base64.b64decode(encoded) == (output / "conditioning.png").read_bytes()
            with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
                assert image.size == (32, 40)
                assert image.getpixel((0, 0)) == (40, 70, 90, 255)
            return httpx.Response(200, json={"id": "task-123", "status": "PENDING"})
        urls = {"model_urls": {"glb": asset_url}}
        return httpx.Response(200, json={"status": "SUCCEEDED", "consumed_credits": 20,
                                        **({"output": urls} if nested_output else urls)})

    def render(command, **kwargs):
        assert command[-1] == str(output)
        views = {}
        for name in ("front", "right", "back", "quarter", "top"):
            view = output / f"gray-{name}.png"
            Image.new("RGBA", (10, 10), (0, 0, 0, 255)).save(view)
            views[name] = {"sha256": core.digest(view)}
        core.write_json(output / "render-record.json", {
            "mesh_sha256": core.digest(output / "shape-mm.ply"), "views": views,
        })
        return subprocess.CompletedProcess(command, 0)

    mock_meshy_http(monkeypatch, request)
    monkeypatch.setattr(core, "config", lambda: {"blender_path": str(pp / "Sources/reference.png")})
    monkeypatch.setattr(image3d.subprocess, "run", render)
    result = generate_meshy(crop=[1, 2, 33, 42])
    assert calls == [("POST", "https://api.meshy.ai/openapi/v2/image-to-3d"),
                     ("GET", "https://api.meshy.ai/openapi/v2/tasks/task-123"), ("GET", asset_url)]
    assert result["integrity"] == "passed"
    assert result["print_ready"] is False
    assert result["print_authorized"] is False
    assert (output / "comparison.jpg").is_file()
    manifest = core.read_json(output / "manifest.json")
    assert manifest["status"] == "generated_unreviewed"
    assert manifest["task_id"] == "task-123"
    assert manifest["consumed_credits"] == 20
    assert manifest["conditioning"]["crop_ltrb"] == [1, 2, 33, 42]
    assert manifest["geometry"]["extents_mm"] == pytest.approx([40, 80, 60])
    assert manifest["geometry"]["bounds_mm"][0][2] == pytest.approx(0)
    assert set(manifest["artifacts"]) == {"raw-normalized.glb", "shape-mm.ply", "shape-mm.stl",
                                          "candidate-geometry-only.3mf"}
    assert "dummy-meshy-key" not in (output / "manifest.json").read_text()
    assert "dummy-meshy-key" not in (output / "inference.log").read_text()


@pytest.mark.parametrize(("state", "message", "manifest_status"), [
    ("FAILED", "Meshy task failed", "failed"),
    ("CANCELED", "Meshy task canceled", "failed"),
    ("http", "Meshy returned HTTP 429", "failed"),
    ("empty", "Meshy did not return an HTTPS GLB download URL", "failed"),
    ("timeout", "Meshy generation timed out", "generation_timed_out"),
])
def test_meshy_records_failures_without_response_body(meshy_candidate, monkeypatch, state, message, manifest_status):
    def request(req):
        if req.method == "POST":
            return httpx.Response(200, json={"id": "task-123", "status": "PENDING"})
        if state == "http":
            return httpx.Response(429, text="dummy-meshy-key")
        status = "SUCCEEDED" if state == "empty" else state
        return httpx.Response(200, json={"status": status, "task_error": {"message": "dummy-meshy-key"}})

    mock_meshy_http(monkeypatch, request)
    if state == "timeout":
        monkeypatch.setattr(image3d, "MESHY_TIMEOUT", 0)
    with pytest.raises(core.WorkflowError, match=message):
        generate_meshy()
    manifest = core.read_json(meshy_candidate / "manifest.json")
    assert manifest["status"] == manifest_status
    assert manifest["task_id"] == "task-123"
    assert manifest["error"] == message
    assert image3d.inspect("P001", "cloud")["integrity"] == "failed"
    log = (meshy_candidate / "inference.log").read_text()
    assert message in log
    assert "dummy-meshy-key" not in log + json.dumps(manifest)


def test_meshy_rejects_out_of_bounds_crop_before_http(meshy_candidate, monkeypatch):
    mock_meshy_http(monkeypatch, lambda _: pytest.fail("Invalid crops must not be uploaded"))
    with pytest.raises(core.WorkflowError, match="Crop must be left,top,right,bottom"):
        generate_meshy(crop=[0, 0, 49, 60])
    assert core.read_json(meshy_candidate / "manifest.json")["status"] == "failed"


def test_meshy_cannot_overwrite_existing_candidate(meshy_candidate, monkeypatch):
    mock_meshy_http(monkeypatch, lambda _: pytest.fail("Existing candidate must not incur credits"))
    meshy_candidate.mkdir()
    log = meshy_candidate / "inference.log"
    log.write_text("original evidence")
    with pytest.raises(core.WorkflowError, match="already exists"):
        generate_meshy()
    assert log.read_text() == "original evidence"


def test_meshy_cli_selects_provider_and_model(monkeypatch):
    from printlab import cli

    monkeypatch.setenv("MESHY_API_KEY", "dummy-meshy-key")
    assert cli.main(["image3d", "doctor", "--provider", "meshy"]) == 0
    calls = []

    def generate(*args, **kwargs):
        calls.append(kwargs)
        return {}

    monkeypatch.setattr(image3d, "generate", generate)
    args = ["image3d", "generate", "P001", "--reference", "Sources/reference.png",
            "--candidate", "cloud", "--height-mm", "60"]
    assert cli.main(args) == 0
    assert cli.main(args + ["--provider", "meshy", "--model", "meshy-7.1"]) == 0
    assert calls == [{"provider": "local", "model": "latest"}, {"provider": "meshy", "model": "meshy-7.1"}]
