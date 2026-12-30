# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""The autotune plan (#122, ADR 0053)."""

from dataclasses import replace

import pytest

from orbitalwindow import autotune, fit, magnitude
from orbitalwindow.autotune import Candidate, Facts
from orbitalwindow.users import ValidationError

GIB = fit.GIB
# Like Qwen3.6-35B-A3B: 10 full-attention layers, 2 KV heads of 256: 20 KiB a token.
SHAPE = fit.Shape(layers=10, kv_heads=2, head_dim=256, kv_bytes=2, max_context=262_144)
QUANTS = {  # GB of a 35B MoE model
    "Q2_K": 13,
    "Q3_K_M": 16,
    "Q4_K_M": 21,
    "Q6_K": 27,
    "Q8_0": 35,
    "BF16": 65,
}
R9700 = fit.Gpu("Radeon AI PRO R9700", 32 * GIB, 30 * GIB)


def candidates(local: str = "") -> list[Candidate]:
    """Return the GGUF quants of the model, as the Hub lists them."""
    return [
        Candidate(quant, f"m-{quant}.gguf", size * GIB, local=quant == local)
        for quant, size in QUANTS.items()
    ]


def estimate(sessions: int):
    """Return an estimator like the service's: llama.cpp, experts are 90 % of the weights."""

    def run(candidate: Candidate, tokens: int) -> fit.Estimate:
        if candidate.engine == "vllm":
            return fit.estimate(candidate.bytes, None, tokens, SHAPE, seqs=sessions)
        return fit.estimate(
            candidate.bytes,
            None,
            tokens,
            SHAPE,
            "llamacpp",
            experts=candidate.bytes * 0.9,
            contexts=sessions,
        )

    return run


def facts(**changes) -> Facts:
    """Return the facts of an AMD server like the office one."""
    values = {
        "vendor": "amd",
        "gpu": R9700,
        "host_free": 40 * GIB,
        "disk_free": 500 * GIB,
        "download_speed": 100e6,
        "humaneval_seconds": 600.0,
    }
    return Facts(**(values | changes))


def plan(
    sessions: int = 2, local: str = "", priority: str = "quick", memory: str = "gpu", **changes
) -> autotune.Plan:
    """Plan coding on the model."""
    return autotune.make_plan(
        "coding",
        sessions,
        "u/M-GGUF",
        "abc",
        candidates(local),
        facts(**changes),
        estimate(sessions),
        priority,
        memory,
    )


def options_of(result: autotune.Plan) -> dict[str, autotune.Option]:
    """Return the llama.cpp or vLLM option of each quant that a plan tests."""
    options = [step.option for step in result.steps if step.option]
    return {option.quant: option for option in options if option.engine != "magnitude"}


def test_quant_bits():
    assert autotune.quant_bits("Q4_K_M") == 4
    assert autotune.quant_bits("IQ3_XXS") == 3
    assert autotune.quant_bits("q8_0") == 8
    assert autotune.quant_bits("BF16") == 16
    assert autotune.quant_bits("UD-Q4_K_XL") is None


def test_rough_estimates():
    """Downloads in whole GB rounded up, times rounded up to 10 minutes (Martin, #122)."""
    assert autotune.gb_text(3.2 * GIB) == "4 GB"
    assert autotune.gb_text(4 * GIB) == "4 GB"
    assert autotune.gb_text(10) == "1 GB"
    assert autotune.time_text(30) == ">10 min"
    assert autotune.time_text(600) == ">10 min"
    assert autotune.time_text(601) == ">20 min"


def test_amd_plan_two_quants_two_backends():
    """The quality quant (largest on the GPU) and the speed quant (smallest of 4 bits), each with
    ROCm and Vulkan; then the losers are deleted."""
    result = plan()
    kinds = [
        (step.kind, step.quant, step.option.backend if step.option else "") for step in result.steps
    ]
    assert kinds == [
        ("download", "Q4_K_M", ""),
        ("run", "Q4_K_M", "rocm"),
        ("run", "Q4_K_M", "vulkan"),
        ("download", "Q6_K", ""),
        ("run", "Q6_K", "rocm"),
        ("run", "Q6_K", "vulkan"),
        ("run", "Q6_K", "magnitude"),
        ("finish", "", ""),
    ]
    q4, q6 = result.steps[1].option, result.steps[4].option
    assert q4.tokens == 131_072  # the target: it fits
    assert 65_536 <= q6.tokens < 131_072  # less room next to the larger weights
    assert q6.tokens % 1024 == 0 and q4.host_bytes == q6.host_bytes == 0
    assert q4.sessions == 2
    # Below 4 bits is not a choice; Q8_0 and BF16 fit only with system memory.
    assert not any("Q2_K" in text or "Q3_K_M" in text for text in result.skipped)
    assert any(text.startswith("BF16:") for text in result.skipped)
    assert any(
        text.startswith("Q8_0: it needs ") and text.endswith("the plan uses GPU memory only.")
        for text in result.skipped
    )
    assert result.download_bytes == (21 + 27) * GIB
    assert result.steps[0].text == "Download u/M-GGUF Q4_K_M: 21 GB download, >10 min"
    assert result.steps[1].text.startswith(
        "Run llama.cpp ROCm, Q4_K_M, 131,072 tokens per session, 2 sessions: run >"
    )
    assert result.summary.startswith("5 runs, 48 GB download, >")
    assert result.notes == ("The AI model is not available to users while autotune runs.",)
    assert result.steps[-1].text == (
        "Delete the downloaded quants that do not win (Q4_K_M, Q6_K). Then start the best option."
    )


def test_quant_on_the_server_needs_no_download():
    """A quant that is already on the server takes the place of the speed quant, runs first,
    and stays after the run; only the downloaded quant can be deleted."""
    result = plan(local="Q4_K_M")
    assert [step.kind for step in result.steps][:3] == ["run", "run", "download"]
    assert result.download_bytes == 27 * GIB
    assert result.steps[-1].text == (
        "Delete the downloaded quants that do not win (Q6_K). Then start the best option. "
        "The quants on the server before stay: Q4_K_M."
    )


def test_a_local_quant_that_is_not_tested_stays():
    """Autotune never deletes a quant that was on the server before, tested or not (#122)."""
    result = plan(local="Q3_K_M")
    assert "Delete the downloaded quants that do not win (" in result.steps[-1].text
    assert result.steps[-1].text.endswith("The quants on the server before stay: Q3_K_M.")


def test_more_sessions_fewer_tokens():
    """Each session has its own cache: with more sessions, a large quant no longer fits."""
    four = plan(sessions=4)
    assert {step.quant for step in four.steps if step.kind == "run"} == {"Q4_K_M"}
    assert any(text.startswith("Q6_K: it needs ") for text in four.skipped)
    # 10 sessions: nothing fits on the GPU. The plan is empty, or it uses system memory.
    assert not plan(sessions=10).steps
    ten = options_of(plan(sessions=10, memory="system"))
    assert ten and all(option.host_bytes > 0 for option in ten.values())


def test_system_memory_tests_a_larger_quant():
    """With system memory the largest quant that fits is tested too, and its line says how much
    goes there. BF16 needs more than the 32 GB that can be used."""
    result = plan(memory="system")
    options = options_of(result)
    assert set(options) == {"Q4_K_M", "Q6_K", "Q8_0"}
    assert options["Q6_K"].host_bytes == 0 < options["Q8_0"].host_bytes <= 32 * GIB
    line = next(s.text for s in result.steps if s.kind == "run" and s.quant == "Q8_0")
    assert "GB of experts in system memory" in line
    assert any(t.startswith("BF16:") and "32 GB can be used" in t for t in result.skipped)


def test_magnitude_runs_the_largest_quant():
    """Magnitude is tested one time, with the quant that needs system memory when there is one, and
    with a context that it has."""
    result = plan(memory="system")
    found = [s.option for s in result.steps if s.option and s.option.engine == "magnitude"]
    assert [option.quant for option in found] == ["Q8_0"]
    assert found[0].tokens in magnitude.CONTEXT_STEPS
    assert 65_536 <= found[0].tokens <= options_of(result)["Q8_0"].tokens
    assert found[0].label.startswith("Magnitude, Q8_0, ")
    llama = next(s for s in result.steps if s.quant == "Q8_0" and s.kind == "run")
    ours = next(s for s in result.steps if s.option is found[0])
    assert ours.option.host_bytes == llama.option.host_bytes > 0


def basalt_plan(gpu: str = "NVIDIA GeForce RTX 5090", **changes) -> autotune.Plan:
    """Plan a model that has two Basalt files in another repository."""
    packs = [
        Candidate(quant, f"M-{quant}.basalt", size * GIB, repo="j/M-Basalt", revision="def")
        for quant, size in (("NVFP4", 20), ("MXFP8", 24), ("UD-IQ1_M", 9))
    ]
    return autotune.make_plan(
        "coding",
        2,
        "u/M-GGUF",
        "abc",
        candidates() + packs,
        facts(vendor="nvidia", gpu=fit.Gpu(gpu, 32 * GIB, 30 * GIB)),
        estimate(2),
        **changes,
    )


@pytest.mark.parametrize(("priority", "quant"), [("quick", "NVFP4"), ("quality", "MXFP8")])
def test_basalt_runs_one_file_of_its_own_repository(priority, quant):
    """One Basalt file is tested, downloaded from its repository at its commit."""
    result = basalt_plan(priority=priority)
    steps = [s for s in result.steps if s.model_file.endswith(".basalt")]
    assert [(s.kind, s.quant, s.repo, s.revision) for s in steps] == [
        ("download", quant, "j/M-Basalt", "def"),
        ("run", quant, "j/M-Basalt", "def"),
    ]
    assert steps[0].text.startswith(f"Download j/M-Basalt {quant}: ")
    assert steps[1].option.label.startswith(f"Basalt, {quant}, ")
    assert (steps[1].option.engine, steps[1].option.backend) == ("basalt", "basalt")
    assert all(not s.repo for s in result.steps if s not in steps)
    assert f"Basalt {quant}" in result.steps[-1].text  # deleted when it does not win
    assert any(line.startswith("Not tested, one Basalt file") for line in result.skipped)


def test_basalt_needs_blackwell():
    """On an older GPU the plan says why Basalt is not tested."""
    result = basalt_plan("NVIDIA GeForce RTX 4090")
    assert not any(s.model_file.endswith(".basalt") for s in result.steps)
    assert "Basalt NVFP4: it needs an NVIDIA Blackwell GPU." in result.skipped


def test_quality_leaves_out_the_speed_quant():
    """Quality tests the largest quants; the smallest only when there is no other choice."""
    assert set(options_of(plan(priority="quality", memory="system"))) == {"Q6_K", "Q8_0"}
    assert set(options_of(plan(priority="quality"))) == {"Q4_K_M", "Q6_K"}


def test_fewer_tokens_when_the_system_memory_is_small():
    """Less cache leaves room for experts on the GPU, so a quant can still fit with fewer
    tokens."""
    much = options_of(plan(memory="system"))["Q8_0"]
    need = much.host_bytes
    little = options_of(plan(memory="system", host_free=need + fit.HOST_MARGIN_BYTES - GIB))["Q8_0"]
    assert 65_536 <= little.tokens < much.tokens
    assert little.host_bytes <= need - GIB


def test_nvidia_and_intel_backends():
    """NVIDIA tries llama.cpp CUDA and vLLM (safetensors); Intel only llama.cpp SYCL."""
    with_weights = [*candidates(), Candidate(autotune.SAFETENSORS, "", 20 * GIB)]
    nvidia = autotune.make_plan(
        "coding", 2, "m", "abc", with_weights, facts(vendor="nvidia"), estimate(2)
    )
    engines = {(s.option.engine, s.option.backend) for s in nvidia.steps if s.option}
    assert engines == {("llamacpp", "cuda"), ("magnitude", "magnitude"), ("vllm", "")}
    intel = autotune.make_plan(
        "coding", 2, "m", "abc", with_weights, facts(vendor="intel"), estimate(2)
    )
    engines = {(s.option.engine, s.option.backend) for s in intel.steps if s.option}
    assert engines == {("llamacpp", "intel")}


def test_disk_too_small_drops_the_largest_download():
    result = plan(disk_free=25 * GIB)
    assert {step.quant for step in result.steps if step.kind == "run"} == {"Q4_K_M"}
    assert any("does not fit on the disk" in text for text in result.skipped)
    assert result.steps[-1].text == "Start the best option."  # one quant: nothing to delete


def test_nothing_fits():
    small = fit.Gpu("small", 8 * GIB, 8 * GIB)
    result = plan(gpu=small, host_free=4 * GIB)
    assert result.steps == () and result.notes == ()
    assert all(
        "tokens per session" in text or "system memory" in text or "does not fit" in text
        for text in result.skipped
    )


def test_unknown_task_type():
    with pytest.raises(KeyError):
        autotune.make_plan("poetry", 2, "m", "abc", [], facts(), estimate(2))


@pytest.fixture
def amd_server(service, monkeypatch):
    """The service on an AMD server with a 32 GB GPU, and Qwen3-8B-GGUF on the Hub (Q4, Q8)."""
    from test_ai_models import gguf_info

    from orbitalwindow.metrics import GpuStat

    service.settings.models_dir.mkdir(parents=True)
    service.db.set_setting("gpu_vendor", "amd")
    monkeypatch.setattr(service.gpus, "stats", lambda: [GpuStat(0, "R9700", 0, 0, 32 * GIB)])
    monkeypatch.setattr(service, "host_free", lambda: 40 * GIB)
    monkeypatch.setattr(service.hub, "inspect", lambda repo, rev, token: gguf_info(repo))
    monkeypatch.setattr(service.hub, "gguf_shape", lambda *args: SHAPE)
    monkeypatch.setattr(service.hub, "gguf_layout", lambda *args: None)
    return service


def test_plan_is_saved_and_shown(amd_server):
    """The plan is saved with its steps; nothing runs before an admin approves it."""
    run_id = amd_server.plan_autotune("boss", "coding", 2.0, "Qwen/Qwen3-8B-GGUF")
    run = amd_server.get_autotune(run_id)
    assert (run["status"], run["task_label"], run["sessions"]) == ("planned", "Coding agent", 2)
    assert run["revision"] == "def456"
    kinds = [(step["kind"], step["quant"], step["backend"]) for step in run["steps"]]
    assert kinds == [
        ("download", "Q4_K_M", ""),
        ("run", "Q4_K_M", "rocm"),
        ("run", "Q4_K_M", "vulkan"),
        ("download", "Q8_0", ""),
        ("run", "Q8_0", "rocm"),
        ("run", "Q8_0", "vulkan"),
        ("run", "Q8_0", "magnitude"),
        ("finish", "", ""),
    ]
    first_run = run["steps"][1]
    assert first_run["image"].endswith(":server-rocm-v1.2.0")
    assert run["steps"][2]["image"].endswith(":server-vulkan-v1.2.0")
    assert (first_run["tokens"], first_run["sessions"]) == (131_072, 2)
    assert first_run["status"] == "planned"
    assert run["summary"].startswith("5 runs, 13 GB download, >")
    assert run["runs"] == 5
    assert run["steps"][6]["image"] == "magnitudedev/magnitude:0.3.50"
    audit = amd_server.db.one("SELECT * FROM audit ORDER BY id DESC LIMIT 1")
    assert audit["action"] == "ai.autotune.plan"


def test_approve_and_cancel(amd_server):
    """Only a plan can be approved; one run waits or runs at a time; a cancelled plan stays."""
    run_id = amd_server.plan_autotune("boss", "coding", 2, "Qwen/Qwen3-8B-GGUF")
    amd_server.approve_autotune("boss", run_id)
    run = amd_server.get_autotune(run_id)
    assert (run["status"], run["approved_by"]) == ("queued", "boss")
    with pytest.raises(ValidationError, match="Only a plan"):
        amd_server.approve_autotune("boss", run_id)
    with pytest.raises(ValidationError, match=f"Autotune run {run_id} is waiting or running"):
        amd_server.plan_autotune("boss", "coding", 2, "Qwen/Qwen3-8B-GGUF")
    amd_server.cancel_autotune("boss", run_id)
    run = amd_server.get_autotune(run_id)
    assert run["status"] == "cancelled" and run["finished_at"] is not None
    assert {step["status"] for step in run["steps"]} == {"cancelled"}
    with pytest.raises(ValidationError, match="Only a plan, or a run"):
        amd_server.cancel_autotune("boss", run_id)
    # A running run stops through the runner: it is marked, not finished here.
    second = amd_server.plan_autotune("boss", "coding", 2, "Qwen/Qwen3-8B-GGUF")
    amd_server.db.execute("UPDATE autotune_runs SET status = 'running' WHERE id = ?", [second])
    amd_server.cancel_autotune("boss", second)
    assert amd_server.get_autotune(second)["status"] == "cancelling"


def test_a_plan_without_options_cannot_be_approved(amd_server, monkeypatch):
    from orbitalwindow.metrics import GpuStat

    monkeypatch.setattr(amd_server.gpus, "stats", lambda: [GpuStat(0, "small", 0, 0, 4 * GIB)])
    monkeypatch.setattr(amd_server, "host_free", lambda: 1 * GIB)
    run_id = amd_server.plan_autotune("boss", "coding", 2, "Qwen/Qwen3-8B-GGUF")
    run = amd_server.get_autotune(run_id)
    assert run["steps"] == [] and len(run["skipped"]) == 2
    with pytest.raises(ValidationError, match="no options to test"):
        amd_server.approve_autotune("boss", run_id)


def test_the_choices_are_saved(amd_server, monkeypatch):
    """The run keeps the priority and memory; memory of the running model counts as free."""
    from orbitalwindow.ui.autotune import choice_text

    monkeypatch.setattr(amd_server.ai, "host_memory", lambda: 5 * GIB)
    assert amd_server.autotune_facts().host_free == 45 * GIB
    run_id = amd_server.plan_autotune(
        "boss", "coding", 2, "Qwen/Qwen3-8B-GGUF", "quality", "system"
    )
    run = amd_server.get_autotune(run_id)
    assert (run["priority"], run["memory"]) == ("quality", "system")
    assert choice_text(run).startswith("Quality: ") and "system memory" in choice_text(run)
    with pytest.raises(ValidationError, match="priority or memory"):
        amd_server.plan_autotune("boss", "coding", 2, "Qwen/Qwen3-8B-GGUF", "slow")


def test_plan_refuses_bad_input(amd_server):
    with pytest.raises(ValidationError, match="Unknown task type"):
        amd_server.plan_autotune("boss", "poetry", 2, "Qwen/Qwen3-8B-GGUF")
    with pytest.raises(ValidationError, match="Sessions at the same time"):
        amd_server.plan_autotune("boss", "coding", 50, "Qwen/Qwen3-8B-GGUF")


def test_facts_use_this_servers_past_downloads(amd_server):
    """The download time comes from this server's recent downloads; a default without any."""
    assert amd_server.autotune_facts().download_speed == autotune.DOWNLOAD_BYTES_PER_SECOND
    amd_server.db.execute(
        "INSERT INTO model_downloads (repo, revision, status, bytes_total, bytes_done, "
        "requested_by, started_at, finished_at) VALUES ('a/b', 'x', 'done', ?, ?, 'boss', "
        "now() - interval '100 seconds', now())",
        [20 * 10**9, 20 * 10**9],
    )
    facts = amd_server.autotune_facts()
    assert facts.download_speed == pytest.approx(200e6)
    assert (facts.vendor, facts.gpu.total, facts.host_free) == ("amd", 32 * GIB, 40 * GIB)


def test_radiance_runs_one_file_on_a_new_radeon():
    """A new Radeon GPU gets one Radiance file; an older one gets the reason."""
    files = [
        Candidate(quant, f"m-{quant}.rad", size * GIB, repo="S/m", revision="def")
        for quant, size in (("iq2r-v4", 8), ("iq4r-v4", 14), ("iq5r-v4", 17))
    ]
    everything = candidates() + files

    def make(target: str, priority: str = "quick") -> autotune.Plan:
        """Plan for a GPU."""
        server = facts(gpu_target=target)
        return autotune.make_plan(
            "coding", 2, "u/M-GGUF", "abc", everything, server, estimate(2), priority
        )

    for priority, quant in (("quick", "iq4r-v4"), ("quality", "iq5r-v4")):
        result = make("gfx1201", priority)
        steps = [s for s in result.steps if s.model_file.endswith(".rad")]
        assert [(s.kind, s.quant, s.repo) for s in steps] == [
            ("download", quant, "S/m"),
            ("run", quant, "S/m"),
        ]
        assert (steps[1].option.engine, steps[1].option.backend) == ("radiance", "radiance")
        assert steps[1].option.label.startswith(f"Radiance, {quant}, ")
        assert f"Radiance {quant}" in result.steps[-1].text  # deleted when it does not win
        assert any(line.startswith("Not tested, one Radiance file") for line in result.skipped)
    older = make("gfx1030")
    assert not any(s.model_file.endswith(".rad") for s in older.steps)
    assert any(line.startswith("Radiance iq4r-v4: it needs an AMD") for line in older.skipped)


def test_the_service_adds_the_known_radiance_repository(amd_server, monkeypatch):
    """The plan for a GGUF repository also tests the Radiance file, on a new Radeon GPU only."""
    from test_ai_models import gguf_info

    from orbitalwindow import radiance
    from orbitalwindow.models import Space, parse_repo_info

    def inspect(repo, rev, token):
        """Return the Radiance repository or the GGUF one."""
        if not repo.startswith("StillDeadcode/"):
            return gguf_info(repo)
        siblings = [{"rfilename": "qwen3.8-27b-iq4r-v4.rad", "size": 17 * GIB}]
        return parse_repo_info({"id": repo, "sha": "rrr", "siblings": siblings})

    monkeypatch.setattr(amd_server.hub, "inspect", inspect)
    pack = radiance.Pack("qwen35", SHAPE, 17 * GIB, 0, 0)
    monkeypatch.setattr(amd_server.hub, "pack_facts", lambda *args: pack)
    monkeypatch.setattr(amd_server.models, "space", lambda: Space(10**12, 0, 100 * GIB))
    for target, count in (("gfx1030", 0), ("gfx1201", 1)):
        monkeypatch.setattr(amd_server.gpus, "amd_target", lambda index, target=target: target)
        run_id = amd_server.plan_autotune("boss", "coding", 2, "unsloth/Qwen3.8-27B-GGUF")
        steps = amd_server.get_autotune(run_id)["steps"]
        rows = [s for s in steps if s["kind"] == "run" and s["engine"] == "radiance"]
        assert len(rows) == count
    assert (rows[0]["repo"], rows[0]["revision"]) == ("StillDeadcode/qwen3.8-27b-iqr-v4", "rrr")
    assert rows[0]["image"] == amd_server.settings.radiance_image


def test_the_service_adds_the_known_basalt_repository(amd_server, monkeypatch):
    """The plan for a GGUF repository also tests the Basalt file, on a Blackwell GPU only."""
    from test_ai_models import gguf_info

    from orbitalwindow import basalt
    from orbitalwindow.metrics import GpuStat
    from orbitalwindow.models import Space, parse_repo_info

    def inspect(repo, rev, token):
        """Return the Basalt repository or the GGUF one."""
        if not repo.endswith("-Basalt"):
            return gguf_info(repo)
        siblings = [
            {"rfilename": f"Gemma-4-{name}.basalt", "size": 13 * GIB}
            for name in ("12B-it-F8", "26B-A4B-it-NVFP4-F8")
        ]
        return parse_repo_info({"id": repo, "sha": "bbb", "siblings": siblings})

    monkeypatch.setattr(amd_server.hub, "inspect", inspect)
    pack = basalt.Pack("gemma4", SHAPE, 13 * GIB, 0, 0)
    monkeypatch.setattr(amd_server.hub, "pack_facts", lambda *args: pack)
    # The plan leaves out a download that does not fit on the disk, so do not use the real disk.
    monkeypatch.setattr(amd_server.models, "space", lambda: Space(10**12, 0, 100 * GIB))
    amd_server.db.set_setting("gpu_vendor", "nvidia")
    for name, count in (("RTX 4090", 0), ("RTX 5090", 1)):
        monkeypatch.setattr(
            amd_server.gpus, "stats", lambda name=name: [GpuStat(0, name, 0, 0, 32 * GIB)]
        )
        run_id = amd_server.plan_autotune("boss", "coding", 2, "unsloth/gemma-4-12B-it-GGUF")
        run = amd_server.get_autotune(run_id)
        rows = [s for s in run["steps"] if s["kind"] == "run" and s["engine"] == "basalt"]
        assert len(rows) == count
    row = rows[0]
    assert (row["repo"], row["revision"]) == ("jesdga/Gemma-4-Basalt", "bbb")
    assert (row["model_file"], row["image"]) == ("Gemma-4-12B-it-F8.basalt", "ow-basalt:v0.9.0")
    assert run["repo"] == "unsloth/gemma-4-12B-it-GGUF"

    amd_server.db.execute("UPDATE autotune_steps SET status = 'done' WHERE id = ?", [row["id"]])
    again = amd_server.get_autotune(amd_server.plan_use_settings("boss", row["id"]))
    assert again["repo"] == "jesdga/Gemma-4-Basalt" and again["revision"] == "bbb"
    assert again["steps"][0]["text"].startswith("Download jesdga/Gemma-4-Basalt F8")


def with_mtp(candidate: Candidate, tokens: int) -> fit.Estimate:
    """Estimate a model whose files all have MTP layers."""
    return replace(estimate(2)(candidate, tokens), has_mtp=True)


def mtp_plan(estimator=with_mtp, mtp=True, **changes) -> autotune.Plan:
    """Plan with drafting (MTP)."""
    return autotune.make_plan(
        "coding", 2, "u/M", "abc", candidates(), facts(**changes), estimator, mtp=mtp
    )


def test_drafting_is_used_where_it_can_be():
    """llama.cpp drafts, but not with a quant that leaves no memory for it; Magnitude never does."""
    result = mtp_plan()
    options = [step.option for step in result.steps if step.option]
    assert {option.engine for option in options} >= {"llamacpp", "magnitude"}
    for option in options:
        assert option.mtp is (option.engine == "llamacpp" and option.quant == "Q4_K_M")
        assert ("drafting (MTP)" in option.label) is option.mtp
    assert len(options) == plan().runs  # no extra runs
    assert [line for line in result.skipped if "without drafting" in line] == [
        "Q6_K is tested without drafting (MTP): too little memory is left for it."
    ]


def test_drafting_is_off_or_not_possible():
    """Off: no option drafts. On, but no file has the layers: the same plan, and it says why."""
    assert not any(step.option.mtp for step in mtp_plan(mtp=False).steps if step.option)
    result = mtp_plan(estimator=estimate(2))
    assert result.steps == mtp_plan(mtp=False).steps
    assert "Drafting (MTP) is not used" in result.skipped[-1]


def test_drafting_does_not_push_a_model_out_of_the_gpu():
    """An option that fits only without the memory for drafting is tested without it (#141)."""
    task = autotune.TASK_TYPES["coding"]
    candidate = next(item for item in candidates() if item.engine == "llamacpp")
    needed = with_mtp(candidate, task.min_tokens).total / fit.LLAMACPP_SHARE
    for room, drafts in ((1 * GIB, False), (3 * GIB, True)):
        gpu = fit.Gpu("R9700", needed + room, needed + room)
        found = autotune._fit(candidate, task, facts(gpu=gpu), with_mtp, "gpu")
        assert found.on_gpu
        again = autotune._with_mtp(found, task, facts(gpu=gpu), with_mtp, "gpu")
        assert (again is not None) is drafts
