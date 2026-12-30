# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

import json
import os
import stat
from types import SimpleNamespace

import docker
import pytest

from orbitalwindow import aisession
from orbitalwindow.aisession import (
    AiSessions,
    SessionRequest,
    clean_log,
    reasoning_parser,
    session_spec,
    tool_parser,
)
from orbitalwindow.config import Settings
from orbitalwindow.metrics import GpuStat
from orbitalwindow.users import ValidationError

CONFIG = {
    "model_type": "qwen3",
    "num_hidden_layers": 28,
    "num_attention_heads": 16,
    "num_key_value_heads": 8,
    "head_dim": 128,
    "max_position_embeddings": 40960,
}
REQUEST = SessionRequest("Qwen/Qwen3-0.6B", 0, 8192, 0.5, False)


def test_spec_private_session():
    """A private session has no Traefik labels; the key is in the environment, models read-only."""
    from orbitalwindow.config import Settings

    settings = Settings(root="/srv/ow", hostname="h")
    spec = session_spec(REQUEST, settings, "ow-key", 7)
    assert spec["name"] == "ow-ai-model" and spec["network"] == "ow-ai"
    command = spec["command"]
    assert command[:3] == ["/models/Qwen/Qwen3-0.6B", "--served-model-name", "Qwen/Qwen3-0.6B"]
    assert "--api-key" not in spec["command"] and spec["environment"]["VLLM_API_KEY"] == "ow-key"
    assert spec["command"][-6:] == [
        "--max-model-len",
        "8192",
        "--gpu-memory-utilization",
        "0.50",
        "--max-num-seqs",
        "4",
    ]
    assert spec["volumes"]["/srv/ow/shared/models"] == {"bind": "/models", "mode": "ro"}
    assert spec["device_requests"][0]["DeviceIDs"] == ["0"]
    assert spec["environment"]["HF_HUB_OFFLINE"] == "1"
    assert not any(key.startswith("traefik") for key in spec["labels"])
    assert spec["labels"]["ow.ai.session"] == "7"


def test_spec_intel_session():
    """On Intel the XPU image gets /dev/dri and picks the GPU with ZE_AFFINITY_MASK."""
    from dataclasses import replace

    from orbitalwindow.config import Settings

    settings = Settings(root="/srv/ow", hostname="h")
    spec = session_spec(replace(REQUEST, gpu_index=1, gpu_vendor="intel"), settings, "k", 7)
    assert spec["image"] == "vllm/vllm-openai-xpu:v0.30.0"
    assert spec["devices"] == ["/dev/dri:/dev/dri:rwm"] and spec["device_requests"] == []
    assert spec["environment"]["ZE_AFFINITY_MASK"] == "1"
    nvidia = session_spec(REQUEST, settings, "k", 7)
    assert nvidia["image"] == "vllm/vllm-openai:v0.30.0" and nvidia["devices"] == []
    assert "ZE_AFFINITY_MASK" not in nvidia["environment"]


def test_spec_arc_a_series_flags():
    """Arc A-series sessions run in float16 with Triton attention and a KV cache under 4 GiB."""
    from dataclasses import replace

    from orbitalwindow.aisession import is_xe_hpg
    from orbitalwindow.config import Settings

    assert is_xe_hpg("intel", "Intel Arc A770") and is_xe_hpg("intel", "Intel Arc A-series GPU")
    assert is_xe_hpg("intel", "Intel Data Center GPU Flex 170")
    assert not is_xe_hpg("intel", "Intel GPU (8086:e20b)") and not is_xe_hpg("nvidia", "Arc A")
    settings = Settings(root="/srv/ow", hostname="h")
    request = replace(REQUEST, gpu_vendor="intel", xe_hpg=True)
    command = session_spec(request, settings, "k", 7)["command"]
    assert command[-6:] == [
        "--dtype",
        "half",
        "--attention-backend",
        "TRITON_ATTN",
        "--kv-cache-memory-bytes",
        str(int(3.75 * 1024**3)),
    ]
    assert "--dtype" not in session_spec(REQUEST, settings, "k", 7)["command"]


def test_llamacpp_spec_per_vendor():
    """llama.cpp runs the vendor's image with the GGUF file, the key in the environment."""
    from dataclasses import replace

    from orbitalwindow.config import Settings

    settings = Settings(root="/srv/ow", hostname="h")
    base = replace(REQUEST, engine="llamacpp", model_file="Qwen3-8B-Q4_K_M.gguf", gpu_index=1)
    intel = session_spec(replace(base, gpu_vendor="intel"), settings, "k", 7)
    assert intel["image"] == "ghcr.io/ggml-org/llama.cpp:server-intel-v1.2.0"
    assert intel["command"][:2] == ["--model", "/models/Qwen/Qwen3-0.6B/Qwen3-8B-Q4_K_M.gguf"]
    assert intel["command"][intel["command"].index("--ctx-size") + 1] == "32768"  # 4 users
    assert intel["environment"]["LLAMA_API_KEY"] == "k" and "k" not in intel["command"]
    assert intel["environment"]["ONEAPI_DEVICE_SELECTOR"] == "level_zero:1"
    assert intel["devices"] == ["/dev/dri:/dev/dri:rwm"] and intel["device_requests"] == []
    assert intel["name"] == "ow-ai-model" and intel["network"] == "ow-ai"
    nvidia = session_spec(base, settings, "k", 7)
    assert nvidia["image"].endswith(":server-cuda-v1.2.0")
    assert nvidia["device_requests"][0]["DeviceIDs"] == ["1"] and nvidia["devices"] == []
    amd = session_spec(replace(base, gpu_vendor="amd"), settings, "k", 7)
    assert amd["image"].endswith(":server-rocm-v1.2.0")
    assert "/dev/kfd:/dev/kfd:rwm" in amd["devices"]
    assert amd["environment"]["HIP_VISIBLE_DEVICES"] == "1"
    vulkan = session_spec(
        replace(base, gpu_vendor="amd", backend="vulkan", render_node="/dev/dri/renderD128"),
        settings,
        "k",
        7,
    )
    assert vulkan["image"].endswith(":server-vulkan-v1.2.0")
    assert vulkan["devices"] == ["/dev/dri/renderD128:/dev/dri/renderD128:rwm"]
    assert "HIP_VISIBLE_DEVICES" not in vulkan["environment"]
    assert vulkan["environment"]["GGML_VK_ALLOW_GRAPHICS_QUEUE"] == "1"  # faster on the R9700
    assert "GGML_VK_ALLOW_GRAPHICS_QUEUE" not in amd["environment"]
    cached = session_spec(replace(base, moe_cache_mib=4096), settings, "k", 7)["command"]
    assert cached[cached.index("--moe-cache-mib") + 1] == "4096"
    assert cached[cached.index("--load-mode") + 1] == "none"  # no mmap with experts on the CPU
    assert "--load-mode" not in vulkan["command"]


def test_spec_public_session_routes_v1():
    """A public session is routed under /v1 on the TLS entrypoint."""
    from orbitalwindow.config import Settings

    spec = session_spec(
        SessionRequest("a/b", 1, 4096, 0.9, True), Settings(root="/x", hostname="h"), "k", 1
    )
    labels = spec["labels"]
    assert labels["traefik.http.routers.ow-ai-api.rule"] == "PathPrefix(`/v1`)"
    assert labels["traefik.docker.network"] == "ow-ai"
    assert labels["traefik.http.services.ow-ai-api.loadbalancer.server.port"] == "8000"
    assert spec["device_requests"][0]["DeviceIDs"] == ["1"]


def test_tool_parser_by_model_family():
    """Known families get vLLM's tool call parser; others none (and no tool flags)."""
    assert tool_parser({"model_type": "qwen3"}, "Qwen/Qwen3-8B") == "hermes"
    assert tool_parser({"model_type": "qwen3_moe"}, "Qwen/Qwen3-Coder-30B-A3B") == "qwen3_coder"
    assert tool_parser({"model_type": "llama"}, "meta-llama/Llama-3.1-8B-Instruct") == "llama3_json"
    assert tool_parser({"model_type": "gpt_oss"}, "openai/gpt-oss-20b") == "openai"
    assert tool_parser({"model_type": "qwen3_5"}, "Qwen/Qwen3.5-4B") == "qwen3_coder"
    xml = "<tool_call>\n<function=example_function_name>"
    assert tool_parser({"model_type": "qwen3"}, "someone/qwen-tuned", xml) == "qwen3_coder"
    assert tool_parser({"model_type": "phi3"}, "microsoft/Phi-3") == ""
    assert tool_parser({}, "a/b") == ""
    assert (
        "--enable-auto-tool-choice"
        not in session_spec(REQUEST, Settings(root="/x"), "k", 1)["command"]
    )
    request = SessionRequest("a/b", 0, 4096, 0.5, False, "hermes")
    command = session_spec(request, Settings(root="/x"), "k", 1)["command"]
    assert command[-3:] == ["--enable-auto-tool-choice", "--tool-call-parser", "hermes"]


def test_reasoning_parser_for_thinking_qwen_models():
    """Qwen3 models with <think> in their template get the qwen3 reasoning parser."""
    assert reasoning_parser({"model_type": "qwen3_5"}, "{{ '<think>\\n' }}") == "qwen3"
    assert reasoning_parser({"model_type": "qwen3"}, "no thinking here") == ""
    assert reasoning_parser({"model_type": "llama"}, "<think>") == ""
    request = SessionRequest("a/b", 0, 4096, 0.5, False, "", "qwen3")
    command = session_spec(request, Settings(root="/x"), "k", 1)["command"]
    assert command[-2:] == ["--reasoning-parser", "qwen3"] and "--tool-call-parser" not in command


def test_clean_log_drops_progress_bars():
    """Progress bars and blank lines are dropped from the log shown on the page."""
    text = "INFO loading\nCapturing CUDA graphs: 10%|█| 5/51 [00:01<00:09, 4.8it/s]\n\nERROR oom\n"
    assert clean_log(text) == "INFO loading\nERROR oom"


class FakeContainer:
    def __init__(self, labels, status="running", health="starting", log=b""):
        """Remember labels, status, health and log."""
        self.labels, self.status, self._log, self.removed = labels, status, log, False
        self.attrs = {"State": {"Health": {"Status": health}}}

    def reload(self):
        """Keep the scripted state."""

    def logs(self, tail=200):
        """Return the scripted log."""
        return self._log

    def remove(self, force=False):
        """Mark as removed."""
        self.removed = True


class FakeNetwork:
    def __init__(self):
        """Start without members."""
        self.name, self.attrs, self.connected = "ow-ai", {"Containers": {}}, []

    def reload(self):
        """Nothing to reload."""

    def connect(self, name):
        """Record a connection."""
        self.connected.append(name)
        self.attrs["Containers"][name] = {"Name": name}


class FakeClient:
    def __init__(self, fail=None):
        """Script an optional run failure."""
        self.current, self.runs, self.fail, self.network = None, [], fail, None
        self.containers = SimpleNamespace(get=self._get, run=self._run)
        self.networks = SimpleNamespace(list=self._list, create=self._create)
        self.images = SimpleNamespace(get=lambda image: None, pull=lambda image: None)

    def _get(self, name):
        """Return the session container or raise NotFound."""
        if self.current is None or self.current.removed:
            raise docker.errors.NotFound("none")
        return self.current

    def _run(self, image, **kwargs):
        """Record the run and create a starting container."""
        if self.fail:
            raise self.fail
        self.runs.append((image, kwargs))
        self.current = FakeContainer(kwargs["labels"])
        return self.current

    def _list(self, names=None):
        """Return the session network if it exists."""
        return [self.network] if self.network else []

    def _create(self, name, **kwargs):
        """Create the session network and remember that it is internal."""
        self.network = FakeNetwork()
        self.network.internal = kwargs.get("internal")
        return self.network


@pytest.fixture
def sessions(service):
    """AiSessions with a fake Docker client on the test database."""
    return AiSessions(FakeClient(), service.db, service.settings)


def test_session_lifecycle(sessions):
    """Stopped → starting (loading) → running (healthy) → stopped, with a row per start."""
    assert sessions.state().status == "stopped"
    session_id = sessions.start(REQUEST, "ow-key", "boss", wait=True)
    client = sessions._client
    assert client.network.internal is True and client.network.connected == []
    image, kwargs = client.runs[0]
    assert image == "vllm/vllm-openai:v0.30.0" and kwargs["labels"]["ow.ai.session"] == str(
        session_id
    )
    state = sessions.state()
    assert state.status == "starting" and state.repo == "Qwen/Qwen3-0.6B" and state.gpu_share == 0.5
    client.current.attrs["State"]["Health"]["Status"] = "healthy"
    assert sessions.state().status == "running"
    with pytest.raises(ValidationError, match="already running"):
        sessions.start(REQUEST, "ow-key", "boss", wait=True)
    assert sessions.stop() == "Qwen/Qwen3-0.6B" and client.current.removed
    assert sessions.state().status == "stopped"
    row = sessions._db.one("SELECT * FROM ai_sessions WHERE id = ?", [session_id])
    assert row["status"] == "stopped" and row["stopped_at"] is not None


def test_public_session_connects_traefik(sessions):
    """With the API public, Traefik joins the session network."""
    sessions.start(SessionRequest("a/b", 0, 4096, 0.5, True), "k", "boss", wait=True)
    assert sessions._client.network.connected == ["ow-traefik"]


def test_crashed_session_is_failed_with_log(sessions):
    """A container that exits shows as failed with the end of its log, also after removal."""
    sessions.start(REQUEST, "k", "boss", wait=True)
    container = sessions._client.current
    container.status = "exited"
    container._log = b"INFO start\nValueError: not enough GPU memory\n"
    state = sessions.state()
    assert state.status == "failed" and "not enough GPU memory" in state.error
    container.removed = True
    assert sessions.state().status == "failed"


def test_launch_failure_is_recorded(service):
    """If Docker can't run the container, the session is failed with the reason."""
    sessions = AiSessions(
        FakeClient(fail=docker.errors.APIError("could not select device driver")),
        service.db,
        service.settings,
    )
    sessions.start(REQUEST, "k", "boss", wait=True)
    state = sessions.state()
    assert state.status == "failed" and "could not select device driver" in state.error


def test_vanished_container_counts_as_stopped(sessions):
    """A session whose container disappeared without a stop is recorded as stopped."""
    session_id = sessions.start(REQUEST, "k", "boss", wait=True)
    sessions._client.current.removed = True
    assert sessions.state().status == "stopped"
    status = sessions._db.scalar("SELECT status FROM ai_sessions WHERE id = ?", [session_id])
    assert status == "stopped"


# --- service ----------------------------------------------------------------------------------


@pytest.fixture
def model_on_disk(service):
    """A downloaded Qwen3-0.6B-like model in the library and one 16 GB GPU."""
    folder = service.settings.models_dir / "Qwen" / "Qwen3-0.6B"
    folder.mkdir(parents=True)
    (folder / "config.json").write_text(json.dumps(CONFIG))
    (folder / "model.safetensors").write_bytes(b"x" * 1000)
    service.gpus.stats = lambda: [GpuStat(0, "RTX 5080", 0, 1024**3, 16 * 1024**3)]
    service.ai = AiSessions(FakeClient(), service.db, service.settings)
    original = service.ai.start
    service.ai.start = lambda request, key, actor: original(request, key, actor, wait=True)
    return folder


def test_start_session_validates_and_audits(service, model_on_disk):
    """Bad values are refused; a good start runs vLLM with the stored key and is audited."""
    for args, message in (
        (("Qwen/Qwen3-8B", 0, 8192, 0.5), "not downloaded"),
        (("Qwen/Qwen3-0.6B", 3, 8192, 0.5), "GPU"),
        (("Qwen/Qwen3-0.6B", 0, 100, 0.5), "Context length"),
        (("Qwen/Qwen3-0.6B", 0, 50000, 0.5), "Context length"),
        (("Qwen/Qwen3-0.6B", 0, 8192, 0.99), "between 10 % and 95 %"),
        (("Qwen/Qwen3-0.6B", 0, 8192, "lots"), "number"),
    ):
        with pytest.raises(ValidationError, match=message):
            service.start_ai_session("boss", *args)
    service.start_ai_session("boss", "Qwen/Qwen3-0.6B", "0", "8192", 0.5)
    _, kwargs = service.ai._client.runs[0]
    assert kwargs["environment"]["VLLM_API_KEY"] == service.ai_api_key()
    assert kwargs["command"][-2:] == ["--tool-call-parser", "hermes"]
    assert service._model_tools("Qwen/Qwen3-0.6B") and not service._model_tools("")
    assert service.db.scalar("SELECT count(*) FROM audit WHERE action = 'ai.session.start'") == 1
    with pytest.raises(ValidationError, match="running in the AI session"):
        service.delete_model("boss", "Qwen/Qwen3-0.6B")
    service.stop_ai_session("boss")
    assert service.ai.state().status == "stopped"


def test_start_needs_gpu_numbers(service, model_on_disk):
    """Without GPU numbers (no NVML or exporter) there is no AI session."""
    service.gpus.stats = lambda: []
    with pytest.raises(ValidationError, match="numbers"):
        service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0, 8192, 0.5)


def test_start_needs_an_nvidia_or_intel_host(service, model_on_disk):
    """AMD hosts have no AI session; Intel hosts run the XPU image."""
    service.db.set_setting("gpu_vendor", "amd")
    with pytest.raises(ValidationError, match="NVIDIA or Intel"):
        service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0, 8192, 0.5)
    service.db.set_setting("gpu_vendor", "intel")
    service.gpus.stats = lambda: [GpuStat(0, "Intel Arc A770", 0, 1024**3, 16 * 1024**3)]
    with pytest.raises(ValidationError, match="at most 35,108 tokens"):
        service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0, 40960, 0.5)
    service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0, 8192, 0.5)
    image, kwargs = service.ai._client.runs[0]
    assert "TRITON_ATTN" in kwargs["command"]
    assert image == "vllm/vllm-openai-xpu:v0.30.0"
    assert kwargs["devices"] == ["/dev/dri:/dev/dri:rwm"]


def test_session_defaults(service, model_on_disk):
    """Defaults cap the context at the model's maximum and size the GPU share from the estimate."""
    defaults = service.session_defaults("Qwen/Qwen3-0.6B", 100_000)
    assert defaults["context"] == 40960 and defaults["max_context"] == 40960
    assert 0.3 <= defaults["gpu_share"] <= 0.9 and defaults["verdict"].level == "fits"
    assert defaults["short_for_coding"] is False
    suggested = service.session_defaults("Qwen/Qwen3-0.6B")
    assert suggested["context"] == 40960  # longest the model allows, under 64k
    assert service.session_defaults("Qwen/Qwen3-0.6B", 8192)["short_for_coding"] is True


def test_api_key_and_public_setting(service):
    """The key is made once (mode 600), replaced on request and never logged; public is off."""
    key = service.ai_api_key()
    path = service.settings.ai_api_key_path
    assert key.startswith("ow-") and stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert service.ai_api_key() == key
    service.new_ai_api_key("boss")
    assert service.ai_api_key() != key
    assert service.db.scalar("SELECT count(*) FROM audit WHERE detail LIKE '%ow-%'") == 0
    assert not service.ai_api_public()
    service.set_ai_api_public("boss", True)
    assert service.ai_api_public() and service.ai_api_url() == "https://desk.test/v1"


def test_failed_start_removes_its_container(service, model_on_disk, monkeypatch):
    """When a step after the container start fails, the engine does not stay and block a start."""
    service.set_ai_api_public("boss", True)
    error = docker.errors.APIError("404 No such container: ep-6376")

    def fail(network, containers):
        """Fail as Docker did for the endpoint of a removed container (#133)."""
        raise error

    monkeypatch.setattr(aisession, "join_network", fail)
    service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0, 8192, 0.5)
    assert service.ai._client.current.removed
    assert "ep-6376" in service.db.scalar("SELECT error FROM ai_sessions ORDER BY id DESC")
    monkeypatch.undo()


def test_reconcile_reconnects_traefik_for_public_session(service, model_on_disk):
    """After a restart Traefik is reconnected to the session network of a public session."""
    service.set_ai_api_public("boss", True)
    service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0, 8192, 0.5)
    network = service.ai._client.network
    network.attrs["Containers"].clear()
    network.connected.clear()
    service.ai.ensure_connected()
    assert network.connected == [service.settings.traefik_container]
    assert aisession.CONTAINER == "ow-ai-model"


@pytest.fixture
def gguf_on_disk(service):
    """A downloaded Qwen3-8B GGUF model (only its metadata) and one 16 GB GPU."""
    from test_gguf import QWEN3_8B, file_bytes

    folder = service.settings.models_dir / "Qwen" / "Qwen3-8B-GGUF"
    folder.mkdir(parents=True)
    (folder / "Qwen3-8B-Q4_K_M.gguf").write_bytes(file_bytes(QWEN3_8B) + bytes(1000))
    return folder


def test_ai_engine_setting(service):
    """The engine is vLLM until changed; unknown engines are refused."""
    assert service.ai_engine() == "vllm"
    service.update_settings("boss", {"ai_engine": "llamacpp"})
    assert service.ai_engine() == "llamacpp"
    with pytest.raises(ValidationError, match="Unknown AI engine"):
        service.update_settings("boss", {"ai_engine": "ollama"})


def test_start_with_llamacpp(service, model_on_disk, gguf_on_disk):
    """Each engine runs only its own model format; llama.cpp also runs on AMD."""
    with pytest.raises(ValidationError, match="Choose llama.cpp"):
        service.start_ai_session("boss", "Qwen/Qwen3-8B-GGUF", 0, 8192, 0.5)
    service.update_settings("boss", {"ai_engine": "llamacpp"})
    with pytest.raises(ValidationError, match="no GGUF file"):
        service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0, 8192, 0.5)
    service.db.set_setting("gpu_vendor", "amd")
    defaults = service.session_defaults("Qwen/Qwen3-8B-GGUF")
    # 4 users, each with its own cache (#120): 4 × 40,960 tokens do not fit on the 16 GB GPU.
    assert defaults["context"] == 26624
    service.db.set_setting("ai_users", "2")
    defaults = service.session_defaults("Qwen/Qwen3-8B-GGUF")
    assert defaults["context"] == 40960  # the model's maximum: the GGUF metadata's
    assert defaults["estimate"].shape.layers == 36
    service.start_ai_session("boss", "Qwen/Qwen3-8B-GGUF", 0, 32768, "ignored")
    image, kwargs = service.ai._client.runs[0]
    assert image.endswith(":server-rocm-v1.2.0")
    assert kwargs["command"][1] == "/models/Qwen/Qwen3-8B-GGUF/Qwen3-8B-Q4_K_M.gguf"
    assert "--n-gpu-layers" not in kwargs["command"]  # --fit places the layers (#97)
    assert "--moe-cache-mib" not in kwargs["command"]  # not a MoE model
    assert "--load-mode" not in kwargs["command"]
    assert service._model_tools("Qwen/Qwen3-8B-GGUF")
    row = service.db.one("SELECT * FROM ai_sessions ORDER BY id DESC LIMIT 1")
    assert row["gpu_share"] == 0


def test_amd_backend_setting(service, model_on_disk, gguf_on_disk, monkeypatch):
    """On AMD, llama.cpp runs with ROCm unless the admin chooses Vulkan, which needs the GPU's
    render device (#98)."""
    assert service.amd_backend() == "rocm"
    with pytest.raises(ValidationError, match="Unknown llama.cpp backend"):
        service.update_settings("boss", {"amd_backend": "cuda"})
    service.update_settings("boss", {"ai_engine": "llamacpp", "amd_backend": "vulkan"})
    service.db.set_setting("gpu_vendor", "amd")
    monkeypatch.setattr(service.gpus, "amd_render_node", lambda index: None)
    with pytest.raises(ValidationError, match="render device"):
        service.start_ai_session("boss", "Qwen/Qwen3-8B-GGUF", 0, 8192, 0)
    monkeypatch.setattr(service.gpus, "amd_render_node", lambda index: "/dev/dri/renderD128")
    service.start_ai_session("boss", "Qwen/Qwen3-8B-GGUF", 0, 8192, 0)
    image, kwargs = service.ai._client.runs[0]
    assert image.endswith(":server-vulkan-v1.2.0")
    assert kwargs["devices"] == ["/dev/dri/renderD128:/dev/dri/renderD128:rwm"]


def test_benchmark_settings_without_a_gpu_share():
    """llama.cpp benchmarks show no GPU share (it is a vLLM setting)."""
    from orbitalwindow.ui.benchmarks import settings_text

    row = {"gpu_index": 0, "context": 40960, "gpu_share": 0.0}
    assert settings_text(row) == "GPU 0 · 40,960 tokens · drafting (MTP) off"
    assert settings_text(row | {"gpu_share": 0.35}) == (
        "GPU 0 · 40,960 tokens · drafting (MTP) off · 35%"
    )


def test_context_typed_in_a_number_field(service, model_on_disk):
    """A number field gives 8192.0: whole floats are accepted, fractions are not."""
    service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0.0, 8192.0, 0.5)
    command = service.ai._client.runs[0][1]["command"]
    assert command[command.index("--max-model-len") + 1] == "8192"
    service.stop_ai_session("boss")
    with pytest.raises(ValidationError, match="whole number"):
        service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0, 8192.5, 0.5)


def test_users_go_to_each_engine():
    """The sessions at the same time are llama.cpp's --parallel and vLLM's --max-num-seqs."""
    from dataclasses import replace

    from orbitalwindow.config import Settings

    settings = Settings(root="/srv/ow", hostname="h")
    llama = replace(REQUEST, engine="llamacpp", model_file="m.gguf", users=10)
    command = session_spec(llama, settings, "k", 7)["command"]
    assert command[command.index("--parallel") + 1] == "10"
    command = session_spec(replace(REQUEST, users=12), settings, "k", 7)["command"]
    assert command[command.index("--max-num-seqs") + 1] == "12"


def test_llamacpp_gives_each_user_the_whole_context():
    """Each user has its own cache of the context: no shared cache that one user can fill (#120).

    With --kv-unified, two OpenCode prompts of 48K and 35K tokens in a 64K session made each
    other fail with "Context size has been exceeded", again at each retry.
    """
    from dataclasses import replace

    from orbitalwindow.config import Settings

    settings = Settings(root="/srv/ow", hostname="h")
    llama = replace(REQUEST, engine="llamacpp", model_file="m.gguf", context=65536, users=2)
    command = session_spec(llama, settings, "k", 7)["command"]
    assert "--kv-unified" not in command
    assert command[command.index("--ctx-size") + 1] == str(2 * 65536)
    # llama.cpp gives each slot ctx-size / parallel: whole 256-token blocks, never less.
    odd = session_spec(replace(llama, context=65000, users=3), settings, "k", 7)["command"]
    assert command[command.index("--parallel") + 1] == "2"
    assert odd[odd.index("--ctx-size") + 1] == str(3 * 65024)


def test_ai_users_setting(service, model_on_disk, gguf_on_disk):
    """The setting is 4 until it is set, 2 to 20, audited, and used by the next start (#98)."""
    assert service.ai_users() == 4
    for value in (1, 21, "lots", 2.5):
        with pytest.raises(ValidationError, match="Sessions at the same time"):
            service.set_ai_users("boss", value)
    assert service.set_ai_users("boss", 10.0) == 10  # number fields give floats
    assert service.ai_users() == 10
    assert service.db.scalar("SELECT count(*) FROM audit WHERE action = 'settings.ai_users'") == 1
    service.set_ai_users("boss", "10")  # unchanged: no second audit row
    assert service.db.scalar("SELECT count(*) FROM audit WHERE action = 'settings.ai_users'") == 1
    service.db.set_setting("ai_users", "99")  # an old or edited value is kept in range
    assert service.ai_users() == 20
    service.set_ai_users("boss", 10)
    service.update_settings("boss", {"ai_engine": "llamacpp"})
    service.start_ai_session("boss", "Qwen/Qwen3-8B-GGUF", 0, 8192, 0)
    _, kwargs = service.ai._client.runs[0]
    assert kwargs["command"][kwargs["command"].index("--parallel") + 1] == "10"
    detail = service.db.scalar("SELECT detail FROM audit WHERE action = 'ai.session.start'")
    assert detail.endswith("users=10")


def test_sessions_are_kept_and_shown(service, model_on_disk, gguf_on_disk):
    """Each AI session keeps its sessions at the same time; the dashboard shows them (#120)."""
    from orbitalwindow.ui.dashboard import sessions_text

    service.update_settings("boss", {"ai_engine": "llamacpp"})
    service.db.set_setting("ai_users", "2")
    service.start_ai_session("boss", "Qwen/Qwen3-8B-GGUF", 0, 8192, 0)
    row = service.db.one("SELECT * FROM ai_sessions ORDER BY id DESC LIMIT 1")
    assert row["sessions"] == 2 and row["context"] == 8192
    assert sessions_text(65536, 2) == "65,536 tokens per session, 2 sessions"
    assert sessions_text(65536, None) == "65,536 tokens per session"  # started before #120


@pytest.mark.parametrize(
    ("stats", "used"),
    [
        ({"memory_stats": {"usage": 99, "stats": {"anon": 7, "shmem": 2, "file": 90}}}, 9),
        ({"memory_stats": {"stats": {"rss": 5, "cache": 90}}}, 5),
        ({"memory_stats": {}}, None),
    ],
)
def test_host_memory_leaves_out_the_page_cache(service, stats, used):
    """The model file in the page cache is not memory that the model needs (#129)."""
    client = FakeClient()
    sessions = AiSessions(client, service.db, service.settings)
    assert sessions.host_memory() is None  # no session
    client.current = FakeContainer({})
    client.current.stats = lambda **options: stats
    assert sessions.host_memory() == used


def test_drafting_is_off_until_it_is_set(service, model_on_disk, gguf_on_disk):
    """The setting counts more GPU memory and adds the flag, only for a file with MTP layers."""
    from test_autotune_ops import add_mtp_layers

    from orbitalwindow import fit

    repo = "Qwen/Qwen3-8B-GGUF"
    service.update_settings("boss", {"ai_engine": "llamacpp"})
    service.db.set_setting("ai_users", "2")
    assert not service.session_defaults(repo, 8192)["can_draft"]
    service.set_ai_mtp("boss", True)
    assert service.session_defaults(repo, 8192)["estimate"].mtp == 0  # this file can't
    service.start_ai_session("boss", repo, 0, 8192, 0)
    assert "--spec-type" not in service.ai._client.runs[-1][1]["command"]
    service.ai.stop()

    add_mtp_layers(gguf_on_disk / "Qwen3-8B-Q4_K_M.gguf")
    on = service.session_defaults(repo, 8192)
    service.set_ai_mtp("boss", False)
    off = service.session_defaults(repo, 8192)
    assert on["can_draft"] and off["can_draft"]
    assert on["estimate"].total - off["estimate"].total == fit.LLAMACPP_MTP_BYTES
    service.start_ai_session("boss", repo, 0, 8192, 0)
    assert "--spec-type" not in service.ai._client.runs[-1][1]["command"]
    service.ai.stop()
    service.set_ai_mtp("boss", True)
    service.start_ai_session("boss", repo, 0, 8192, 0)
    command = service.ai._client.runs[-1][1]["command"]
    assert command[command.index("--spec-type") + 1] == "draft-mtp"
    rows = service.db.all("SELECT mtp FROM ai_sessions ORDER BY id")
    assert [row["mtp"] for row in rows] == [False, False, True]
    changes = service.db.all("SELECT detail FROM audit WHERE action = 'settings.ai_mtp'")
    assert [row["detail"] for row in changes] == ["on", "off", "on"]


@pytest.mark.parametrize(("family", "drafts"), [("qwen3_5", True), ("qwen3", False)])
def test_vllm_session_drafts_only_when_it_can(service, model_on_disk, family, drafts):
    """The setting is a request: a model that can't draft starts without it."""
    from test_mtp import QWEN, safetensors

    folder = model_on_disk
    config = json.loads((folder / "config.json").read_text()) | {"model_type": family}
    (folder / "config.json").write_text(json.dumps(config))
    (folder / "model.safetensors").write_bytes(safetensors(QWEN))
    service.set_ai_mtp("boss", True)
    assert service.session_defaults("Qwen/Qwen3-0.6B", 8192)["can_draft"] is drafts
    service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0, 8192, 0.5)
    command = service.ai._client.runs[-1][1]["command"]
    assert ("--speculative-config" in command) is drafts
    if drafts:
        options = json.loads(command[command.index("--speculative-config") + 1])
        assert options == {"method": "mtp", "num_speculative_tokens": 1}
    assert service.db.scalar("SELECT mtp FROM ai_sessions ORDER BY id DESC LIMIT 1") is drafts
    assert service.ai_mtp()  # the setting stays


def test_the_drafting_switch_is_grey_when_it_can_do_nothing():
    """The switch keeps its value; the note shows only for a chosen model that can't draft."""
    from nicegui import Client, ui

    from orbitalwindow.ui.ai_session import show_drafting

    with Client(ui.page("/")):
        switch, note = ui.switch("Drafting (MTP)", value=True), ui.label("note")
        for can_draft, model, noted in ((False, "", False), (False, "o/m", True), (True, "o/m", 0)):
            show_drafting(switch, note, can_draft, model)
            assert switch.enabled is can_draft and switch.value
            assert note.visible is bool(noted)
