# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""The Load button: put a benchmark's settings back in the AI settings and the AI page (#130)."""

import pytest
from test_ai_session import gguf_on_disk, model_on_disk  # noqa: F401 - fixtures
from test_autotune_ops import finished_run, two_quants  # noqa: F401 - fixtures

from orbitalwindow.aisession import SessionState
from orbitalwindow.ui.ai import loaded_text
from orbitalwindow.ui.benchmarks import load_text, settings_text
from orbitalwindow.users import ValidationError

COMMIT = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def bench_id(service, two_quants, monkeypatch):  # noqa: F811 - fixtures
    """A Q8_0 Vulkan benchmark of autotune with an older engine image; the AI engine is vLLM."""
    monkeypatch.setattr(service.gpus, "amd_render_node", lambda index: "/dev/dri/renderD128")
    run_id, _ = finished_run(service)
    return service.db.scalar("SELECT benchmark_id FROM autotune_steps WHERE run_id = ?", [run_id])


def ai_settings(service):
    """The AI settings that a benchmark can change."""
    return service.ai_engine(), service.amd_backend(), service.ai_users()


def test_load_saves_the_ai_settings_only(service, bench_id, monkeypatch):
    """The settings become the AI settings; a running model keeps running and nothing starts."""
    stopped = []
    monkeypatch.setattr(service.ai, "state", lambda: SessionState("running", repo="a/b"))
    monkeypatch.setattr(service.ai, "stop", lambda: stopped.append(True))
    starts = len(service.ai._client.runs)
    wanted = service.load_benchmark_settings("boss", bench_id)
    assert wanted.on_server and not wanted.missing and wanted.quant == "Q8_0"
    assert ai_settings(service) == ("llamacpp", "vulkan", 2)
    assert not stopped and len(service.ai._client.runs) == starts
    text = load_text(wanted)
    assert "A running model keeps running" in text[1]
    assert text[-1].endswith("The benchmark used llama:old.")
    assert loaded_text(wanted, bench_id).startswith(f"The settings of benchmark {bench_id} are")


def start_loaded(service, bench_id):
    """Load a benchmark, then start the model as the form of the AI page does."""
    wanted = service.load_benchmark_settings("boss", bench_id)
    service.start_ai_session(
        "boss", wanted.repo, wanted.gpu_index, wanted.context, wanted.gpu_share
    )


def test_a_start_after_load_uses_the_engine_of_now(service, bench_id):
    """The quant, tokens and sessions are those of the benchmark, but not the engine image."""
    start_loaded(service, bench_id)
    image, kwargs = service.ai._client.runs[-1]
    command = kwargs["command"]
    assert image != "llama:old"
    assert command[1].endswith("/Qwen3-8B-Q8_0.gguf")
    assert command[command.index("--parallel") + 1] == "2"
    assert command[command.index("--ctx-size") + 1] == str(2 * 16384)


def test_a_session_keeps_its_settings_for_the_benchmark(service, bench_id, two_quants):  # noqa: F811
    """What a benchmark copies from a normal session is complete."""
    meta = two_quants / ".cache" / "huggingface" / "download"
    (meta / "Qwen3-8B-Q8_0.gguf.metadata").write_text(f"{COMMIT}\netag\n1.0\n")
    start_loaded(service, bench_id)
    state = service.ai._state(
        "running", service.db.one("SELECT * FROM ai_sessions ORDER BY id DESC LIMIT 1")
    )
    assert (state.engine, state.backend, state.model_file) == (
        "llamacpp",
        "vulkan",
        "Qwen3-8B-Q8_0.gguf",
    )
    assert state.image and (state.revision, state.sessions) == (COMMIT, 2)


def test_deleted_quant_changes_nothing(service, bench_id, two_quants):  # noqa: F811
    """The files are gone: the AI settings stay, and the pages say to download them."""
    before = ai_settings(service)
    (two_quants / "Qwen3-8B-Q8_0.gguf").unlink()
    wanted = service.load_benchmark_settings("boss", bench_id)
    assert not wanted.on_server and wanted.revision == "def456"
    assert ai_settings(service) == before
    assert "load this benchmark again" in load_text(wanted)[1]
    assert "Download it below (Q8_0)" in loaded_text(wanted, bench_id)


def test_refusals_change_nothing(service, bench_id):
    """A missing GPU, another GPU vendor and active work are refused, and the settings stay."""
    before = ai_settings(service)
    service.db.execute("UPDATE benchmarks SET gpu_index = 7")
    with pytest.raises(ValidationError, match="GPU 7"):
        service.load_benchmark_settings("boss", bench_id)
    service.db.execute("UPDATE benchmarks SET gpu_index = 0, backend = 'cuda'")
    with pytest.raises(ValidationError, match="llama.cpp CUDA, which does not work"):
        service.load_benchmark_settings("boss", bench_id)
    service.db.execute("UPDATE benchmarks SET status = 'generating'")
    with pytest.raises(ValidationError, match="A benchmark is waiting or running"):
        service.load_benchmark_settings("boss", bench_id)
    service.db.execute("UPDATE benchmarks SET status = 'done', backend = 'vulkan'")
    service.db.execute("UPDATE autotune_runs SET status = 'running'")
    with pytest.raises(ValidationError, match="[Aa]utotune"):
        service.load_benchmark_settings("boss", bench_id)
    assert ai_settings(service) == before


def test_no_download_for_a_gpu_that_is_not_there(service, bench_id, two_quants):  # noqa: F811
    """The refusal comes before the download of a model that this server cannot load."""
    (two_quants / "Qwen3-8B-Q8_0.gguf").unlink()
    service.db.execute("UPDATE benchmarks SET gpu_index = 7")
    with pytest.raises(ValidationError, match="GPU 7"):
        service.load_benchmark_settings("boss", bench_id)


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
    assert "did not keep its engine" in load_text(wanted)[1]
    assert settings_text(service.get_benchmark(bench_id)) == (
        "GPU 0 · 16,384 tokens · drafting (MTP) off"
    )


def test_load_puts_drafting_back(service, bench_id):
    """A benchmark keeps whether the model drafted; one from before #141 did not."""
    service.set_ai_mtp("boss", True)
    assert "drafting (MTP) off" in load_text(service.benchmark_settings(bench_id))[0]
    assert "drafting (MTP) off" in settings_text(service.get_benchmark(bench_id))
    service.load_benchmark_settings("boss", bench_id)
    assert not service.ai_mtp()
    service.db.execute("UPDATE benchmarks SET mtp = TRUE WHERE id = ?", [bench_id])
    assert "drafting (MTP) on" in settings_text(service.get_benchmark(bench_id))
    assert "drafting (MTP) on" in load_text(service.load_benchmark_settings("boss", bench_id))[0]
    assert service.ai_mtp()
