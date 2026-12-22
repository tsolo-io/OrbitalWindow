# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Autotune's operations on the service: sessions with an option, guards, quants (#122)."""

import pytest
from test_ai_session import gguf_on_disk, model_on_disk  # noqa: F401 - fixtures

from orbitalwindow.aisession import SessionChoice
from orbitalwindow.autotune_ops import AutotuneOps
from orbitalwindow.users import ValidationError


@pytest.fixture
def two_quants(service, model_on_disk, gguf_on_disk):  # noqa: F811 - fixtures
    """Qwen3-8B-GGUF with Q4_K_M and a second quant, Q8_0, as during a run; an AMD GPU."""
    from test_gguf import QWEN3_8B, file_bytes

    (gguf_on_disk / "Qwen3-8B-Q8_0.gguf").write_bytes(file_bytes(QWEN3_8B) + bytes(2000))
    meta = gguf_on_disk / ".cache" / "huggingface" / "download"
    meta.mkdir(parents=True)
    (meta / "Qwen3-8B-Q8_0.gguf.metadata").write_text("x")
    service.db.set_setting("gpu_vendor", "amd")
    service.update_settings("boss", {"ai_engine": "vllm"})  # the settings must not matter
    return gguf_on_disk


def run_row(service) -> dict:
    run_id = service.db.scalar(
        "INSERT INTO autotune_runs (repo, revision, task_type, sessions, status, created_by) "
        "VALUES ('Qwen/Qwen3-8B-GGUF', 'x', 'coding', 2, 'running', 'boss') RETURNING id"
    )
    return service.db.one("SELECT * FROM autotune_runs WHERE id = ?", [run_id])


def step(backend: str = "vulkan", model_file: str = "Qwen3-8B-Q8_0.gguf") -> dict:
    return {
        "id": 1,
        "run_id": 1,
        "engine": "llamacpp",
        "backend": backend,
        "model_file": model_file,
        "tokens": 16384,
        "sessions": 2,
    }


def test_start_with_an_option(service, two_quants, monkeypatch):
    """The option's engine, backend, GGUF file and sessions are used, not the AI settings."""
    monkeypatch.setattr(service.gpus, "amd_render_node", lambda index: "/dev/dri/renderD128")
    ops = AutotuneOps(service, service.ai._client)
    ops.start(run_row(service), step())
    image, kwargs = service.ai._client.runs[-1]
    command = kwargs["command"]
    assert image.endswith(":server-vulkan-v1.2.0")
    assert command[1] == "/models/Qwen/Qwen3-8B-GGUF/Qwen3-8B-Q8_0.gguf"
    assert command[command.index("--parallel") + 1] == "2"
    assert command[command.index("--ctx-size") + 1] == str(2 * 16384)
    assert service.ai_engine() == "vllm"  # unchanged until the best option is applied
    with pytest.raises(ValidationError, match="no GGUF file other.gguf"):
        service.start_ai_session(
            "autotune",
            "Qwen/Qwen3-8B-GGUF",
            0,
            16384,
            0,
            SessionChoice("llamacpp", "rocm", "other.gguf", 2),
        )


def test_normal_actions_wait_for_autotune(service, two_quants):
    """While a run runs, nobody else starts, stops or benchmarks the model, or deletes one."""
    run_row(service)
    for action in (
        lambda: service.start_ai_session("boss", "Qwen/Qwen3-8B-GGUF", 0, 8192, 0),
        lambda: service.stop_ai_session("boss"),
        lambda: service.queue_benchmark("boss", "Qwen/Qwen3-8B-GGUF", "humaneval"),
        lambda: service.delete_model("boss", "Qwen/Qwen3-8B-GGUF"),
    ):
        with pytest.raises(ValidationError, match="Autotune run .* is running"):
            action()


def test_keep_quant_deletes_the_losers(service, two_quants):
    """The winner stays; the other quant and its download metadata go."""
    ops = AutotuneOps(service, service.ai._client)
    deleted = ops.keep_quant("Qwen/Qwen3-8B-GGUF", "Qwen3-8B-Q4_K_M.gguf", ["Qwen3-8B-Q8_0.gguf"])
    assert deleted == ["Qwen3-8B-Q8_0.gguf"]
    assert sorted(p.name for p in two_quants.glob("*.gguf")) == ["Qwen3-8B-Q4_K_M.gguf"]
    assert not (two_quants / ".cache/huggingface/download/Qwen3-8B-Q8_0.gguf.metadata").exists()


def test_keep_quant_without_a_winner_deletes_only_downloads(service, two_quants):
    """No GGUF quant won: only what the run downloaded goes; the quant from before stays."""
    ops = AutotuneOps(service, service.ai._client)
    assert ops.keep_quant("Qwen/Qwen3-8B-GGUF", "", ["Qwen3-8B-Q8_0.gguf"]) == [
        "Qwen3-8B-Q8_0.gguf"
    ]
    assert [p.name for p in two_quants.glob("*.gguf")] == ["Qwen3-8B-Q4_K_M.gguf"]


def test_apply_makes_the_best_the_ai_settings(service, two_quants):
    """The best option's engine, backend and sessions become the AI settings, and it starts."""
    ops = AutotuneOps(service, service.ai._client)
    ops.apply(run_row(service), step(backend="rocm", model_file="Qwen3-8B-Q4_K_M.gguf"))
    assert (service.ai_engine(), service.amd_backend(), service.ai_users()) == (
        "llamacpp",
        "rocm",
        2,
    )
    image, kwargs = service.ai._client.runs[-1]
    assert image.endswith(":server-rocm-v1.2.0")
    assert kwargs["command"][1].endswith("Qwen3-8B-Q4_K_M.gguf")
