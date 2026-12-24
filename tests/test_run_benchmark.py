# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""The Run button: start a benchmark's model again as it ran for the benchmark (#130)."""

import pytest
from test_ai_models import gguf_info
from test_ai_session import gguf_on_disk, model_on_disk  # noqa: F401 - fixtures
from test_autotune_ops import finished_run, two_quants  # noqa: F401 - fixtures

from orbitalwindow.aisession import SessionState
from orbitalwindow.ui.benchmarks import run_text, settings_text
from orbitalwindow.users import ValidationError

COMMIT = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def bench_id(service, two_quants, monkeypatch):  # noqa: F811 - fixtures
    """A Q8_0 Vulkan benchmark of autotune with an older engine image; the AI engine is vLLM."""
    monkeypatch.setattr(service.gpus, "amd_render_node", lambda index: "/dev/dri/renderD128")
    run_id, _ = finished_run(service)
    return service.db.scalar("SELECT benchmark_id FROM autotune_steps WHERE run_id = ?", [run_id])


def test_run_recreates_the_session(service, bench_id):
    """Every recorded setting is used, also the engine image, and becomes the AI settings."""
    wanted = service.benchmark_settings(bench_id)
    assert wanted.on_server and not wanted.missing and wanted.quant == "Q8_0"
    assert run_text(wanted)[-1] == "This stops the running model for all users."
    assert service.run_benchmark_settings("boss", bench_id) is None
    image, kwargs = service.ai._client.runs[-1]
    command = kwargs["command"]
    assert image == "llama:old"
    assert command[1].endswith("/Qwen3-8B-Q8_0.gguf")
    assert command[command.index("--parallel") + 1] == "2"
    assert command[command.index("--ctx-size") + 1] == str(2 * 16384)
    assert (service.ai_engine(), service.amd_backend(), service.ai_users()) == (
        "llamacpp",
        "vulkan",
        2,
    )


def test_a_session_keeps_its_settings_for_the_benchmark(service, bench_id, two_quants):  # noqa: F811
    """What a benchmark copies from a normal session is complete."""
    meta = two_quants / ".cache" / "huggingface" / "download"
    (meta / "Qwen3-8B-Q8_0.gguf.metadata").write_text(f"{COMMIT}\netag\n1.0\n")
    service.run_benchmark_settings("boss", bench_id)
    state = service.ai._state(
        "running", service.db.one("SELECT * FROM ai_sessions ORDER BY id DESC LIMIT 1")
    )
    assert (state.engine, state.backend, state.model_file) == (
        "llamacpp",
        "vulkan",
        "Qwen3-8B-Q8_0.gguf",
    )
    assert (state.image, state.revision, state.sessions) == ("llama:old", COMMIT, 2)


def test_deleted_quant_makes_a_plan(service, bench_id, two_quants, monkeypatch):  # noqa: F811
    """The files are gone: a plan downloads them at the benchmark's commit; nothing starts yet."""
    asked = []

    def inspect(repo, revision, token):
        """Record the commit that is asked for."""
        asked.append(revision)
        return gguf_info(repo)

    monkeypatch.setattr(service.hub, "inspect", inspect)
    (two_quants / "Qwen3-8B-Q8_0.gguf").unlink()
    starts = len(service.ai._client.runs)
    run_id = service.run_benchmark_settings("boss", bench_id)
    plan = service.get_autotune(run_id)
    assert asked == ["def456"] and len(service.ai._client.runs) == starts
    assert [s["kind"] for s in plan["steps"]] == ["download", "run", "finish"]
    assert plan["status"] == "planned" and plan["benchmark_id"] == bench_id
    assert plan["steps"][0]["text"].startswith("Download Qwen/Qwen3-8B-GGUF Q8_0: 9 GB download")
    assert "downloads them first" in run_text(service.benchmark_settings(bench_id))[-1]
    assert len(service.list_benchmarks()) == 1  # the copied step gives no second row
    service.approve_autotune("boss", run_id)
    with pytest.raises(ValidationError, match="waiting or running"):
        service.run_benchmark_settings("boss", bench_id)


def test_refusals_leave_the_running_model(service, bench_id, monkeypatch):
    """A missing GPU, another GPU vendor and a running benchmark are refused before the stop."""
    stopped = []
    monkeypatch.setattr(service.ai, "state", lambda: SessionState("running", repo="a/b"))
    monkeypatch.setattr(service.ai, "stop", lambda: stopped.append(True))
    service.db.execute("UPDATE benchmarks SET gpu_index = 7")
    with pytest.raises(ValidationError, match="GPU 7"):
        service.run_benchmark_settings("boss", bench_id)
    service.db.execute("UPDATE benchmarks SET gpu_index = 0, backend = 'cuda'")
    with pytest.raises(ValidationError, match="llama.cpp CUDA, which does not work"):
        service.run_benchmark_settings("boss", bench_id)
    service.db.execute("UPDATE benchmarks SET status = 'generating'")
    with pytest.raises(ValidationError, match="A benchmark is waiting or running"):
        service.run_benchmark_settings("boss", bench_id)
    assert not stopped


def test_older_benchmark_uses_the_ai_settings(service, bench_id):
    """Settings that an older benchmark did not keep come from the AI settings, and it says so."""
    service.update_settings("boss", {"ai_engine": "llamacpp"})
    service.db.execute(
        "UPDATE benchmarks SET engine = NULL, backend = NULL, model_file = NULL, image = NULL, "
        "revision = NULL, sessions = NULL"
    )
    wanted = service.benchmark_settings(bench_id)
    assert wanted.missing == ("engine", "model file", "sessions at the same time")
    assert wanted.choice.model_file == "Qwen3-8B-Q4_K_M.gguf" and wanted.context == 16384
    assert "did not keep its engine" in run_text(wanted)[1]
    assert settings_text(service.get_benchmark(bench_id)) == "GPU 0 · 16,384 tokens"
