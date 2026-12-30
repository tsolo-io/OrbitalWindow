# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Autotune's operations on the service: sessions with an option, guards, quants (#122)."""

from unittest.mock import MagicMock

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
        "host_bytes": 0,
        "mtp": False,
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
    with pytest.raises(ValidationError, match="no model file other.gguf"):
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


def test_keep_quant_keeps_a_quant_from_before(service, two_quants):
    """A quant that was on the server before the run stays, also when another quant wins."""
    ops = AutotuneOps(service, service.ai._client)
    assert ops.keep_quant("Qwen/Qwen3-8B-GGUF", "Qwen3-8B-Q8_0.gguf", ["Qwen3-8B-Q8_0.gguf"]) == []
    assert len(list(two_quants.glob("*.gguf"))) == 2


def test_keep_quant_without_a_winner_deletes_only_downloads(service, two_quants):
    """No GGUF quant won: only what the run downloaded goes; the quant from before stays."""
    ops = AutotuneOps(service, service.ai._client)
    assert ops.keep_quant("Qwen/Qwen3-8B-GGUF", "", ["Qwen3-8B-Q8_0.gguf"]) == [
        "Qwen3-8B-Q8_0.gguf"
    ]
    assert [p.name for p in two_quants.glob("*.gguf")] == ["Qwen3-8B-Q4_K_M.gguf"]


def test_keep_quant_deletes_a_losing_basalt_file(service, two_quants):
    """The folder of the Basalt repository goes with its only file; other models stay."""
    folder = service.models.root / "j" / "M-Basalt"
    (folder / ".cache/huggingface/download").mkdir(parents=True)
    (folder / "M-NVFP4.basalt").write_bytes(b"x")
    ops = AutotuneOps(service, service.ai._client)
    assert ops.keep_quant("j/M-Basalt", "M-NVFP4.basalt", ["M-NVFP4.basalt"]) == []
    assert ops.keep_quant("j/M-Basalt", "", ["M-NVFP4.basalt"]) == ["M-NVFP4.basalt"]
    assert not folder.exists() and len(list(two_quants.glob("*.gguf"))) == 2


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


def test_the_chosen_quant_is_what_the_ai_page_loads(service, two_quants, monkeypatch):
    """Two quants stay in the folder: the AI page's next start loads autotune's choice, not the
    smallest quant."""
    model = service._local_model("Qwen/Qwen3-8B-GGUF")
    assert model.gguf.name == "Qwen3-8B-Q4_K_M.gguf"  # no choice yet: the smallest
    # The host's GPU must not matter: CI has no render device (#126 failed there).
    monkeypatch.setattr(service.gpus, "amd_render_node", lambda index: "/dev/dri/renderD128")
    ops = AutotuneOps(service, service.ai._client)
    ops.apply(run_row(service), step(backend="vulkan", model_file="Qwen3-8B-Q8_0.gguf"))
    assert service._local_model("Qwen/Qwen3-8B-GGUF").gguf.name == "Qwen3-8B-Q8_0.gguf"
    service.db.execute("UPDATE autotune_runs SET status = 'done'")
    service.stop_ai_session("boss")
    service.start_ai_session("boss", "Qwen/Qwen3-8B-GGUF", 0, 16384, 0.0)
    assert service.ai._client.runs[-1][1]["command"][1].endswith("Qwen3-8B-Q8_0.gguf")
    (two_quants / "Qwen3-8B-Q8_0.gguf").unlink()  # the chosen file is gone: the smallest again
    assert service._local_model("Qwen/Qwen3-8B-GGUF").gguf.name == "Qwen3-8B-Q4_K_M.gguf"


def finished_run(service, model_file: str = "Qwen3-8B-Q8_0.gguf") -> tuple[int, int]:
    """A finished run with one passed run step that has a HumanEval+ benchmark."""
    run_id = service.db.scalar(
        "INSERT INTO autotune_runs (repo, revision, task_type, sessions, status, created_by) "
        "VALUES ('Qwen/Qwen3-8B-GGUF', 'def456', 'coding', 2, 'done', 'boss') RETURNING id"
    )
    bench_id = service.db.scalar(
        "INSERT INTO benchmarks (repo, suite, status, total, started_by, gpu_index, context, "
        "gpu_share, plus_score, engine, backend, model_file, image, revision, sessions) VALUES "
        "('Qwen/Qwen3-8B-GGUF', 'humaneval', 'done', 164, 'autotune', 0, 16384, 0, 0.88, "
        "'llamacpp', 'vulkan', ?, 'llama:old', 'def456', 2) RETURNING id",
        [model_file],
    )
    step_id = service.db.scalar(
        "INSERT INTO autotune_steps (run_id, position, kind, status, text, quant, model_file, "
        "engine, backend, tokens, sessions, errors, session_tokens_per_second, plus_score, "
        "benchmark_id) VALUES (?, 0, 'run', 'done', 'Run …', 'Q8_0', ?, 'llamacpp', 'vulkan', "
        "16384, 2, 0, 50.0, 0.88, ?) RETURNING id",
        [run_id, model_file, bench_id],
    )
    service.db.execute("UPDATE autotune_runs SET best_step = ? WHERE id = ?", [step_id, run_id])
    return run_id, step_id


def test_use_settings_of_a_quant_on_the_server(service, two_quants):
    """No download: the plan copies the tested step and finishes by starting it."""
    _, step_id = finished_run(service)
    run_id = service.plan_use_settings("boss", step_id)
    plan = service.get_autotune(run_id)
    assert [(s["kind"], s["status"]) for s in plan["steps"]] == [
        ("run", "done"),
        ("finish", "planned"),
    ]
    assert plan["steps"][1]["text"] == "Start these settings."
    assert plan["steps"][0]["plus_score"] == 0.88 and plan["steps"][0]["backend"] == "vulkan"
    assert plan["summary"] == ">10 min" and plan["status"] == "planned"
    service.approve_autotune("boss", run_id)  # a plan with a run step can be approved


def test_use_settings_of_a_deleted_quant_downloads_it(service, two_quants, monkeypatch):
    """A quant that was deleted is downloaded again first; the plan says its size."""
    from test_ai_models import gguf_info

    monkeypatch.setattr(service.hub, "inspect", lambda repo, rev, token: gguf_info(repo))
    (two_quants / "Qwen3-8B-Q8_0.gguf").unlink()
    _, step_id = finished_run(service)
    plan = service.get_autotune(service.plan_use_settings("boss", step_id))
    assert [s["kind"] for s in plan["steps"]] == ["download", "run", "finish"]
    assert plan["steps"][0]["text"].startswith("Download Qwen/Qwen3-8B-GGUF Q8_0: 9 GB download")
    assert plan["steps"][0]["model_file"] == "Qwen3-8B-Q8_0.gguf"
    assert plan["summary"].startswith("9 GB download, >")


def test_use_settings_needs_a_passed_option(service, two_quants):
    _, step_id = finished_run(service)
    service.db.execute("UPDATE autotune_steps SET status = 'rejected' WHERE id = ?", [step_id])
    with pytest.raises(ValidationError, match="passed its tests"):
        service.plan_use_settings("boss", step_id)


def test_autotune_results_on_the_pages(service, two_quants):
    """The benchmarks page names autotune's option; the run's tables show steps and results."""
    from orbitalwindow.ui.autotune import option_text, result_rows, step_rows
    from orbitalwindow.ui.benchmarks import settings_text

    run_id, step_id = finished_run(service)
    service.plan_use_settings("boss", step_id)  # a copy of the step: no second row
    (row,) = service.list_benchmarks()
    assert settings_text(row) == (
        f"llama.cpp Vulkan · Q8_0 · 16,384 tokens per session · 2 sessions · "
        f"drafting (MTP) off · autotune run {run_id}"
    )
    plan = service.get_autotune(run_id)
    assert option_text(plan["steps"][0]) == (
        "llama.cpp Vulkan, Q8_0, 16,384 tokens per session, 2 sessions, drafting (MTP) off"
    )
    results = result_rows(plan)
    assert results[0]["best"] == "★" and results[0]["plus"] == "88.0 %"
    assert results[0]["session"] == "50.0" and results[0]["can_use"]
    assert results[0]["tokens"] == "16,384" and results[0]["memory"] == "–"
    service.db.execute(
        "UPDATE autotune_steps SET status = 'running', phase = 'humaneval' WHERE id = ?",
        [step_id],
    )
    assert step_rows(service.get_autotune(run_id))[0]["status"] == "running: HumanEval+"


def test_an_option_with_more_tokens_is_named(service, two_quants):
    """The rule stays, but the admin sees an option with a longer context than the winner."""
    from orbitalwindow.ui.autotune import more_tokens_text

    run_id, step_id = finished_run(service)
    assert more_tokens_text(service.get_autotune(run_id)) == ""
    service.db.execute(
        "INSERT INTO autotune_steps (run_id, position, kind, status, text, quant, engine, backend, "
        "tokens, sessions, plus_score, session_tokens_per_second) VALUES (?, 1, 'run', 'done', "
        "'x', 'IQ4_XS', 'llamacpp', 'vulkan', 131072, 2, 0.861, 40)",
        [run_id],
    )
    text = more_tokens_text(service.get_autotune(run_id))
    assert "llama.cpp Vulkan, IQ4_XS, 131,072 tokens per session" in text
    assert "HumanEval+ 86.1 %, 40.0 tokens/s" in text and "HumanEval+ 88.0 % and 50.0" in text


def test_run_summary_says_where_a_run_is(service, two_quants):
    from orbitalwindow.ui.autotune import run_summary_text

    run_id, _ = finished_run(service)
    service.db.execute(
        "UPDATE autotune_runs SET started_at = now() - interval '94 minutes 10 seconds', "
        "finished_at = now() WHERE id = ?",
        [run_id],
    )
    assert run_summary_text(service.get_autotune(run_id)) == (
        "Took 95 min. Best: llama.cpp Vulkan, Q8_0, 16,384 tokens per session, 2 sessions, "
        "drafting (MTP) off."
    )
    service.db.execute("UPDATE autotune_runs SET status = 'running' WHERE id = ?", [run_id])
    assert run_summary_text(service.get_autotune(run_id)).startswith("To do: ")


def add_mtp_layers(path):
    """Replace a GGUF file with one that also has the tensors of an MTP layer."""
    from test_gguf import QWEN3_8B, file_with_tensors

    tensors = {"blk.0.attn_k.weight": 640, "blk.36.nextn.eh_proj.weight": 64}
    path.write_bytes(file_with_tensors(tensors, extra=QWEN3_8B))


def test_apply_with_drafting_saves_it(service, two_quants, monkeypatch):
    """The winner's drafting becomes the setting, and its session starts with it."""
    monkeypatch.setattr(service.gpus, "amd_render_node", lambda index: "/dev/dri/renderD128")
    add_mtp_layers(two_quants / "Qwen3-8B-Q8_0.gguf")
    ops = AutotuneOps(service, service.ai._client)
    ops.apply(run_row(service), step() | {"mtp": True})
    assert service.ai_mtp()
    command = service.ai._client.runs[-1][1]["command"]
    assert command[command.index("--spec-type") + 1] == "draft-mtp"
    assert service.db.scalar("SELECT mtp FROM ai_sessions ORDER BY id DESC LIMIT 1") is True


def test_a_plan_keeps_the_drafting_choice(service, two_quants, monkeypatch):
    """The plan, its steps and the audit log keep the choice (#141)."""
    from orbitalwindow import autotune
    from orbitalwindow.ui.autotune import choice_text

    option = autotune.Option("llamacpp", "vulkan", "Q4_K_M", "m.gguf", 1, 65536, 2, mtp=True)
    asked = []

    def make_plan(*args):
        """Return a plan with one drafting option."""
        asked.append(args[-1])
        steps = (autotune.Step("run", "r", option=option), autotune.Step("finish", "f"))
        return autotune.Plan("coding", 2, "o/m", "abc", steps)

    monkeypatch.setattr(autotune, "make_plan", make_plan)
    monkeypatch.setattr(service, "inspect_model", lambda repo: MagicMock(repo=repo, revision="a"))
    monkeypatch.setattr(service, "_autotune_candidates", lambda info: [])
    run = service.get_autotune(service.plan_autotune("boss", "coding", 2, "o/m", mtp=True))
    assert asked == [True] and run["mtp"]
    assert [step["mtp"] for step in run["steps"]] == [True, False]
    assert "Drafting (MTP)" in choice_text(run) and "Drafting" not in choice_text(run | {"mtp": 0})
    detail = service.db.scalar("SELECT detail FROM audit WHERE action = 'ai.autotune.plan'")
    assert detail.endswith(" mtp")
