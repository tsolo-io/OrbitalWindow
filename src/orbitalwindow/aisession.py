# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""The AI session: one vLLM, llama.cpp or Magnitude container serving one
downloaded model on one GPU.

The container ``ow-ai-model`` runs on its own internal network ``ow-ai`` and serves vLLM's
OpenAI-compatible API on port 8000, protected by an API key. When the API is made reachable
from outside the server, Traefik routes ``/v1`` to it (vLLM checks the key). Whether it runs is
read from Docker each time (its healthcheck says when the model is loaded); the database keeps a
row per start for the history.
"""

import logging
import os
import re
import tarfile
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import docker
import httpx2
from docker.types import DeviceRequest

from . import basalt, magnitude, radiance
from . import mtp as mtp_mod
from .config import Settings
from .db import Database
from .dockerstate import member_names
from .users import ValidationError

log = logging.getLogger(__name__)

CONTAINER = "ow-ai-model"
NETWORK = "ow-ai"
PORT = 8000
CACHE_VOLUME = "ow-vllm-cache"  # compiled kernels and CUDA graphs: later starts are faster
ROUTER = "ow-ai-api"
API_PREFIX = "/v1"
MOUNT = "/models"
MIN_CONTEXT = 256
# Requests served at once: the "sessions at the same time" setting on the AI page (#98). More
# requests wait in the engine's queue. vLLM's own default is 256; hybrid models such as Qwen3.5
# need a state block per request and fail to start when the GPU share has fewer blocks than this,
# and fewer also means fewer CUDA graphs to capture at start.
MIN_USERS = 2
MAX_USERS = 20
DEFAULT_USERS = 4
# Intel Arc A-series and Flex (Xe-HPG) need three changes (tested on an Arc A770, ADR 0038):
# float16 (vLLM refuses bfloat16 on the A770), Triton attention (vLLM's Flash Attention kernels
# need Xe2 or newer) and a KV cache under 4 GiB (larger blocks can't be addressed and give
# garbage, so vLLM's whole cache must stay one block below that).
XE_HPG_NAMES = ("Arc A", "Flex 1")
XE_HPG_KV_BYTES = int(3.75 * 1024**3)
# llama.cpp (ADR 0039): each request served at once has its own KV cache of the session's
# context (ADR 0052). A shared cache let one user's long prompt make another user's fail (#120).
# GPU cache for the experts of a MoE model that stay in host memory (--moe-cache-mib). 4 GiB
# doubled the speed of Qwen4-35B-A3B on an RTX 5080, next to --fit (#95), and gave 39 % more with
# 10 users on an R9700 with ROCm (#97). fit.LLAMACPP_MOE_CACHE_BYTES must be the same size.
LLAMACPP_MOE_CACHE_MIB = 4096
# llama.cpp's image per GPU vendor: CUDA, SYCL (Intel's oneAPI; much faster than Vulkan on an
# Arc A770) and ROCm.
LLAMACPP_BACKENDS = {"nvidia": "cuda", "intel": "intel", "amd": "rocm"}
AMD_BACKENDS = ("rocm", "vulkan")  # llama.cpp on AMD: the admin chooses (#98)
# The engines that load a GGUF file; vLLM loads safetensors.
GGUF_ENGINES = ("llamacpp", "magnitude")
# The engines that load one chosen file of the model folder (Basalt, Radiance: their own format).
FILE_ENGINES = (*GGUF_ENGINES, "basalt", "radiance")
LABEL_REPO = "ow.ai.repo"
LABEL_SESSION = "ow.ai.session"
# vLLM's tool call parser per model family (config.json ``model_type``). Open WebUI asks the model
# to call tools, which vLLM refuses without a parser; for other families the chat falls back to
# prompt-based tools.
TOOL_PARSERS = {
    "qwen2": "hermes",
    "qwen2_moe": "hermes",
    "qwen3": "hermes",
    "qwen3_moe": "hermes",
    "qwen3_next": "hermes",
    "qwen3_5": "qwen3_coder",
    "qwen3_5_moe": "qwen3_coder",
    "llama": "llama3_json",
    "mistral": "mistral",
    "gpt_oss": "openai",
    "granite": "granite",
    "granitemoehybrid": "granite4",
    "olmo3": "olmo3",
    "gemma4": "gemma4",
}
# Progress bars and blank lines in vLLM's log are noise on the page.
NOISE_RE = re.compile(r"\r|it/s\]|s/it\]|^\s*$")


@dataclass(frozen=True)
class SessionRequest:
    repo: str
    gpu_index: int
    context: int
    gpu_share: float
    public: bool  # route /v1 through Traefik
    tool_parser: str = ""  # vLLM tool call parser; empty: no tool calling
    reasoning_parser: str = ""  # vLLM reasoning parser; empty: thinking stays in the answer
    gpu_vendor: str = "nvidia"  # nvidia: CUDA image; intel: XPU image
    xe_hpg: bool = False  # Intel Arc A-series or Flex: see XE_HPG_NAMES
    engine: str = "vllm"  # vllm | llamacpp | magnitude | basalt | radiance
    model_file: str = ""  # the file in the model folder, for ``FILE_ENGINES``
    moe_cache_mib: int = 0  # llama.cpp: GPU cache for experts kept in host memory; 0: none
    backend: str = ""  # llama.cpp on AMD: rocm or vulkan; empty: the vendor's default
    render_node: str = ""  # Vulkan, Radiance: the GPU's render device (/dev/dri/renderD…)
    users: int = DEFAULT_USERS  # requests served at the same time; more wait in a queue
    image: str = ""  # the engine image to use instead of the settings' (a benchmark's, #130)
    revision: str = ""  # the model's commit, kept with the session
    one_slot: bool = False  # Basalt: the model runs one request at a time
    model_files: tuple[str, ...] = ()  # Magnitude, Basalt: every part of the file
    mtp: bool = False  # llama.cpp, vLLM: draft with the model's MTP layers (#141)
    host_pool_mib: int = 0  # Radiance: system memory for experts that do not fit on the GPU


def is_xe_hpg(vendor: str, gpu_name: str) -> bool:
    """Tell whether a GPU is an Intel Arc A-series or Flex GPU, which vLLM needs to treat apart.

    Args:
        vendor: The GPU setting.
        gpu_name: The GPU's name from the GPU numbers.

    Returns:
        True for those GPUs.
    """
    return vendor == "intel" and any(part in gpu_name for part in XE_HPG_NAMES)


def tool_parser(config: dict[str, Any], repo: str, template: str = "") -> str:
    """Pick vLLM's tool call parser for a model.

    Args:
        config: The model's ``config.json``.
        repo: Model id (Qwen3 coder models use their own parser).
        template: The model's chat template; Qwen's XML tool format (``<function=…>``) needs
            the ``qwen3_coder`` parser whatever the model type.

    Returns:
        The parser name, or an empty string for a family without a known parser.
    """
    model_type = str(config.get("model_type", ""))
    if model_type.startswith("qwen") and "<function=" in template:
        return "qwen3_coder"
    if model_type.startswith("qwen3") and "coder" in repo.lower():
        return "qwen3_coder"
    return TOOL_PARSERS.get(model_type, "")


def reasoning_parser(config: dict[str, Any], template: str) -> str:
    """Pick vLLM's reasoning parser for a model that thinks before it answers.

    The parser moves the thinking out of the answer into its own field, which Open WebUI shows
    folded. Qwen3.5's template opens ``<think>`` in the prompt, so without the parser the chat
    shows the thinking as part of the answer.

    Args:
        config: The model's ``config.json``.
        template: The model's chat template.

    Returns:
        The parser name, or an empty string.
    """
    if str(config.get("model_type", "")).startswith("qwen3") and "<think>" in template:
        return "qwen3"
    return ""


def api_base(engine: str | None) -> str:
    """Return the address of the session's OpenAI-compatible API on the session network.

    Args:
        engine: The session's engine; None for a session from before it was kept.

    Returns:
        For example ``http://ow-ai-model:8000/v1``.
    """
    path = magnitude.API_PATH if engine == "magnitude" else API_PREFIX
    return f"http://{CONTAINER}:{PORT}{path}"


def session_image(request: SessionRequest, settings: Settings) -> str:
    """Return the engine image of a session.

    Args:
        request: What to serve and with which resources.
        settings: Application settings (the images).

    Returns:
        The image that the request names, else the one from the settings for its engine and GPU.
    """
    if request.image:
        return request.image
    return engine_image(settings, request.engine, request.gpu_vendor, request.backend)


def session_spec(
    request: SessionRequest, settings: Settings, api_key: str, session_id: int
) -> dict[str, Any]:
    """Build the ``containers.run`` arguments for a session.

    Args:
        request: What to serve and with which resources.
        settings: Application settings (image, models folder, Traefik entrypoint).
        api_key: The key clients must send.
        session_id: The session's database id (a label).

    Returns:
        Keyword arguments for ``client.containers.run``.
    """
    labels = {
        "ow.managed": "true",
        "ow.role": "ai-model",
        LABEL_REPO: request.repo,
        LABEL_SESSION: str(session_id),
    }
    if request.public:
        labels |= {
            "traefik.enable": "true",
            "traefik.docker.network": NETWORK,
            f"traefik.http.routers.{ROUTER}.rule": f"PathPrefix(`{API_PREFIX}`)",
            f"traefik.http.routers.{ROUTER}.entrypoints": settings.entrypoint,
            f"traefik.http.routers.{ROUTER}.tls": "true",
            f"traefik.http.routers.{ROUTER}.service": ROUTER,
            f"traefik.http.services.{ROUTER}.loadbalancer.server.port": str(PORT),
        }
    if request.engine == "llamacpp":
        return llamacpp_spec(request, settings, api_key, labels)
    if request.engine == "magnitude":
        return magnitude_spec(request, settings, api_key, labels)
    if request.engine == "basalt":
        return basalt_spec(request, settings, api_key, labels)
    if request.engine == "radiance":
        return radiance_spec(request, settings, api_key, labels)
    intel = request.gpu_vendor == "intel"
    return {
        "image": session_image(request, settings),
        "command": [
            f"{MOUNT}/{request.repo}",
            "--served-model-name",
            request.repo,
            "--host",
            "0.0.0.0",
            "--port",
            str(PORT),
            "--max-model-len",
            str(request.context),
            "--gpu-memory-utilization",
            f"{request.gpu_share:.2f}",
            "--max-num-seqs",
            str(request.users),
        ]
        + (
            ["--enable-auto-tool-choice", "--tool-call-parser", request.tool_parser]
            if request.tool_parser
            else []
        )
        + (["--reasoning-parser", request.reasoning_parser] if request.reasoning_parser else [])
        + (mtp_mod.vllm_command() if request.mtp else [])
        + (
            [
                "--dtype",
                "half",
                "--attention-backend",
                "TRITON_ATTN",
                "--kv-cache-memory-bytes",
                str(XE_HPG_KV_BYTES),
            ]
            if request.xe_hpg
            else []
        ),
        "name": CONTAINER,
        "hostname": CONTAINER,
        "detach": True,
        "labels": labels,
        "environment": {
            "VLLM_API_KEY": api_key,
            "HF_HUB_OFFLINE": "1",
            "VLLM_NO_USAGE_STATS": "1",
            "DO_NOT_TRACK": "1",
            "TZ": settings.tz,
        }
        # Level Zero numbers the Intel GPUs like the exporter does (render node order).
        | ({"ZE_AFFINITY_MASK": str(request.gpu_index)} if intel else {}),
        "volumes": {
            str(settings.models_dir): {"bind": MOUNT, "mode": "ro"},
            CACHE_VOLUME: {"bind": "/root/.cache", "mode": "rw"},
        },
        "devices": ["/dev/dri:/dev/dri:rwm"] if intel else [],
        "device_requests": []
        if intel
        else [DeviceRequest(device_ids=[str(request.gpu_index)], capabilities=[["gpu"]])],
        "shm_size": "2g",
        "network": NETWORK,
        "security_opt": ["no-new-privileges"],
        "healthcheck": {
            "test": ["CMD", "curl", "-fsS", "-o", "/dev/null", f"http://localhost:{PORT}/health"],
            "interval": 10 * 10**9,
            "timeout": 5 * 10**9,
            # Loading, compiling and capturing CUDA graphs can take many minutes the first time.
            "start_period": 30 * 60 * 10**9,
            "start_interval": 5 * 10**9,
            "retries": 3,
        },
        "restart_policy": {"Name": "no"},
    }


def engine_image(settings: Settings, engine: str, vendor: str, backend: str = "") -> str:
    """Return the image that the settings name for an engine and a GPU vendor.

    Args:
        settings: Application settings (the images).
        engine: ``vllm``, ``llamacpp``, ``magnitude``, ``basalt`` or ``radiance``.
        vendor: The GPU setting.
        backend: The llama.cpp backend; empty for the vendor's default.

    Returns:
        The image.
    """
    if engine == "llamacpp":
        return llamacpp_image(settings, vendor, backend)
    if engine == "magnitude":
        return settings.magnitude_image
    if engine == "basalt":
        return f"{basalt.IMAGE}:{settings.basalt_version}"
    if engine == "radiance":
        return settings.radiance_image
    return settings.vllm_intel_image if vendor == "intel" else settings.vllm_image


def llamacpp_image(settings: Settings, vendor: str, backend: str = "") -> str:
    """Return the llama.cpp server image for a GPU vendor.

    Args:
        settings: Application settings (repository and build).
        vendor: The GPU setting.
        backend: The backend to use instead of the vendor's default (AMD: ``vulkan``).

    Returns:
        For example ``ghcr.io/ggml-org/llama.cpp:server-intel-v1.2.0``.
    """
    backend = backend or LLAMACPP_BACKENDS.get(vendor, "vulkan")
    return f"{settings.llamacpp_image}:server-{backend}-{settings.llamacpp_build}"


def llamacpp_spec(
    request: SessionRequest, settings: Settings, api_key: str, labels: dict[str, str]
) -> dict[str, Any]:
    """Build the ``containers.run`` arguments for a llama.cpp session.

    Same name, network, port and key as a vLLM session, so the chat, the API and the benchmarks
    don't depend on the engine.

    Args:
        request: What to serve and with which resources (``model_file`` is the GGUF file).
        settings: Application settings.
        api_key: The key clients must send.
        labels: The container labels.

    Returns:
        Keyword arguments for ``client.containers.run``.
    """
    index = str(request.gpu_index)
    environment = {"LLAMA_API_KEY": api_key, "TZ": settings.tz}
    devices: list[str] = []
    device_requests: list[DeviceRequest] = []
    if request.gpu_vendor == "nvidia":
        device_requests.append(DeviceRequest(device_ids=[index], capabilities=[["gpu"]]))
    elif request.gpu_vendor == "intel":
        devices.append("/dev/dri:/dev/dri:rwm")
        environment["ONEAPI_DEVICE_SELECTOR"] = f"level_zero:{index}"
    elif request.backend == "vulkan":
        # Only the chosen GPU's render device: Vulkan numbers the GPUs in its own order, and the
        # graphics in the processor would be one of them.
        devices.append(f"{request.render_node}:{request.render_node}:rwm")
        # The graphics queue made Vulkan faster on the R9700 for 1–4 users and long prompts,
        # and did not change the output (#98).
        environment["GGML_VK_ALLOW_GRAPHICS_QUEUE"] = "1"
    else:
        devices += ["/dev/dri:/dev/dri:rwm", "/dev/kfd:/dev/kfd:rwm"]
        environment["HIP_VISIBLE_DEVICES"] = index
    return {
        "image": session_image(request, settings),
        "command": [
            "--model",
            f"{MOUNT}/{request.repo}/{request.model_file}",
            "--alias",
            request.repo,
            "--host",
            "0.0.0.0",
            "--port",
            str(PORT),
            # One context for each user: without --kv-unified, llama.cpp gives each slot
            # ctx-size / parallel tokens. Whole 256-token blocks, so the division is exact.
            "--ctx-size",
            str(-(-request.context // 256) * 256 * request.users),
            # No --n-gpu-layers: llama.cpp's --fit (on by default) puts as much as fits on the
            # GPU and keeps the experts of a large MoE model in host memory (#97).
            "--parallel",
            str(request.users),
            "--jinja",  # the model's own chat template: tool calls and thinking
            "--no-webui",
            # Experts in host memory: the cache, and no mmap. llama.cpp recommends --load-mode none
            # when tensors go to the CPU; it was 4 % faster with 10 users, and the RAM it takes
            # then shows as used memory, which the host memory check sees (#97).
            *(
                ["--moe-cache-mib", str(request.moe_cache_mib), "--load-mode", "none"]
                if request.moe_cache_mib
                else []
            ),
            *(["--spec-type", "draft-mtp"] if request.mtp else []),
        ],
        "name": CONTAINER,
        "hostname": CONTAINER,
        "detach": True,
        "labels": labels,
        "environment": environment,
        "volumes": {str(settings.models_dir): {"bind": MOUNT, "mode": "ro"}},
        "devices": devices,
        "device_requests": device_requests,
        "network": NETWORK,
        "security_opt": ["no-new-privileges"],
        "healthcheck": {
            "test": ["CMD", "curl", "-fsS", "-o", "/dev/null", f"http://localhost:{PORT}/health"],
            "interval": 10 * 10**9,
            "timeout": 5 * 10**9,
            "start_period": 30 * 60 * 10**9,
            "start_interval": 5 * 10**9,
            "retries": 3,
        },
        "restart_policy": {"Name": "no"},
    }


def magnitude_spec(
    request: SessionRequest, settings: Settings, api_key: str, labels: dict[str, str]
) -> dict[str, Any]:
    """Build the ``containers.run`` arguments for a Magnitude session.

    Same name, network, port and key as the other engines. Its API has another path: programs use
    ``api_base``, and Traefik adds the prefix for the public API.

    Args:
        request: What to serve and with which resources (``model_files``: the GGUF files).
        settings: Application settings.
        api_key: The key clients must send.
        labels: The container labels.

    Returns:
        Keyword arguments for ``client.containers.run``.
    """
    if request.public:
        prefix = magnitude.API_PATH.removesuffix(API_PREFIX)
        labels = labels | {
            f"traefik.http.middlewares.{ROUTER}.addprefix.prefix": prefix,
            f"traefik.http.routers.{ROUTER}.middlewares": f"{ROUTER}@docker",
        }
    return magnitude.spec(
        session_image(request, settings),
        f"{settings.models_dir}/{request.repo}",
        request.model_files or (request.model_file,),
        request.gpu_index,
        request.render_node,
        request.context,
        api_key,
        PORT,
        settings.tz,
    ) | {
        "name": CONTAINER,
        "hostname": CONTAINER,
        "detach": True,
        "labels": labels,
        "network": NETWORK,
        "security_opt": ["no-new-privileges"],
        "restart_policy": {"Name": "no"},
    }


def radiance_spec(
    request: SessionRequest, settings: Settings, api_key: str, labels: dict[str, str]
) -> dict[str, Any]:
    """Build the ``containers.run`` arguments for a Radiance session.

    Same name, network, port, key and API path as a vLLM session.

    Args:
        request: What to serve and with which resources (``render_node``: the GPU).
        settings: Application settings.
        api_key: The key clients must send.
        labels: The container labels.

    Returns:
        Keyword arguments for ``client.containers.run``.
    """
    return radiance.spec(
        session_image(request, settings),
        f"{settings.models_dir}/{request.repo}",
        request.model_file,
        request.render_node,
        radiance.config(
            request.model_file,
            request.repo,
            request.context,
            request.users,
            PORT,
            request.host_pool_mib,
        ),
        api_key,
        PORT,
        settings.tz,
    ) | {
        "name": CONTAINER,
        "hostname": CONTAINER,
        "detach": True,
        "labels": labels,
        "network": NETWORK,
        "security_opt": ["no-new-privileges"],
        "restart_policy": {"Name": "no"},
    }


def basalt_spec(
    request: SessionRequest, settings: Settings, api_key: str, labels: dict[str, str]
) -> dict[str, Any]:
    """Build the ``containers.run`` arguments for a Basalt session.

    Same name, network, port, key and API path as a vLLM session.

    Args:
        request: What to serve and with which resources (``model_files``: the pack).
        settings: Application settings.
        api_key: The key clients must send.
        labels: The container labels.

    Returns:
        Keyword arguments for ``client.containers.run``.
    """
    return basalt.spec(
        session_image(request, settings),
        f"{settings.models_dir}/{request.repo}",
        request.model_files or (request.model_file,),
        request.gpu_index,
        basalt.config(
            request.model_file,
            request.repo,
            request.context,
            request.users,
            PORT,
            slots=not request.one_slot,
        ),
        api_key,
        PORT,
        settings.tz,
    ) | {
        "name": CONTAINER,
        "hostname": CONTAINER,
        "detach": True,
        "labels": labels,
        "network": NETWORK,
        "security_opt": ["no-new-privileges"],
        "restart_policy": {"Name": "no"},
    }


def ensure_network(client: docker.DockerClient) -> Any:
    """Return the session network ``ow-ai``, creating it if needed (internal: no internet).

    The LLM gateway runs on it all the time, so it exists also without a session.

    Args:
        client: Docker client.

    Returns:
        The Docker network.
    """
    for net in client.networks.list(names=[NETWORK]):
        if net.name == NETWORK:
            return net
    return client.networks.create(
        NETWORK, driver="bridge", internal=True, labels={"ow.managed": "true"}
    )


def restart(container: Any) -> bool:
    """Start a stopped container again; remove it when Docker cannot start it (#106).

    A container keeps the ids of its networks. When a network was created again (for example
    ``ow-db`` after ``make update``), Docker refuses to start the container ("network ... not
    found"), and starting it again on each round never helps.

    Args:
        container: The stopped container.

    Returns:
        True when it runs, False when it was removed and must be created again.
    """
    try:
        container.start()
    except docker.errors.APIError as exc:
        log.warning("cannot start %s (%s); creating it again", container.name, exc)
        container.remove(force=True)
        return False
    return True


def join_network(network: Any, containers: tuple[str, ...]) -> None:
    """Connect containers to a network, skipping those already on it or not here.

    Args:
        network: Docker network.
        containers: Container names.
    """
    network.reload()
    present = member_names(network)
    for name in containers:
        if name in present:
            continue
        try:
            network.connect(name)
        except docker.errors.NotFound:
            log.info("%s is not a container here; not joining %s", name, network.name)
        except docker.errors.APIError as exc:
            if "already exists" not in str(exc):
                raise


@dataclass(frozen=True)
class SessionChoice:
    """Settings of an AI session start instead of the AI settings.

    They are autotune's options (#122), or the settings of a benchmark (#130).
    """

    engine: str  # vllm | llamacpp | magnitude | basalt | radiance
    backend: str  # llama.cpp on AMD: rocm | vulkan; otherwise ignored
    model_file: str  # the GGUF file; "" for vLLM
    users: int  # sessions at the same time
    image: str = ""  # the engine image; "" for the one from the settings
    mtp: bool = False  # drafts with the model's MTP layers


@dataclass(frozen=True)
class SessionState:
    status: str  # stopped | starting | running | failed
    repo: str = ""
    gpu_index: int | None = None
    context: int | None = None  # tokens per session
    gpu_share: float | None = None
    public: bool = False
    sessions: int | None = None  # requests served at the same time; None for older rows
    started_by: str = ""
    started_at: datetime | None = None
    error: str = ""
    # The rest of the settings, for a benchmark's row (#130); None for older sessions.
    engine: str | None = None
    backend: str | None = None
    model_file: str | None = None
    image: str | None = None
    revision: str | None = None
    mtp: bool | None = None


def clean_log(text: str, lines: int = 20) -> str:
    """Return the end of vLLM's log without progress bars.

    Args:
        text: Container log.
        lines: How many lines to keep.

    Returns:
        The last meaningful lines.
    """
    kept = [line for line in text.splitlines() if not NOISE_RE.search(line)]
    return "\n".join(kept[-lines:])


class AiSessions:
    def __init__(self, client: docker.DockerClient, db: Database, settings: Settings) -> None:
        """Create the session manager.

        Args:
            client: Docker client.
            db: Service database.
            settings: Application settings.
        """
        self._client = client
        self._db = db
        self._settings = settings
        self._lock = threading.Lock()
        self._launching: int | None = None  # session id while its image is pulled / started

    def _container(self) -> Any | None:
        """Return the session container, if there is one.

        Returns:
            The container, or None.
        """
        try:
            return self._client.containers.get(CONTAINER)
        except docker.errors.NotFound:
            return None

    def state(self) -> SessionState:
        """Read the session's state from Docker and its database row.

        Returns:
            The state; ``failed`` includes the end of vLLM's log.
        """
        container = self._container()
        row = self._db.one("SELECT * FROM ai_sessions ORDER BY id DESC LIMIT 1")
        if row is not None and container is None and self._launching == row["id"]:
            return self._state("starting", row)
        if container is None or row is None:
            if row is not None and row["status"] == "failed":
                return self._state("failed", row)
            if row is not None and row["status"] == "started":
                # Gone without a stop (removed by hand, or the service restarted mid-start).
                self._db.execute(
                    "UPDATE ai_sessions SET status = 'stopped', stopped_at = now() WHERE id = ?",
                    [row["id"]],
                )
            return SessionState("stopped")
        if str(row["id"]) != container.labels.get(LABEL_SESSION):
            return SessionState("starting", repo=container.labels.get(LABEL_REPO, ""))
        container.reload()
        health = container.attrs.get("State", {}).get("Health", {}).get("Status")
        if container.status == "running" and health == "healthy":
            return self._state("running", row)
        if container.status in ("created", "running") and health in (None, "starting"):
            return self._state("starting", row)
        error = clean_log(container.logs(tail=200).decode(errors="replace")) or "vLLM stopped."
        self._db.execute(
            "UPDATE ai_sessions SET status = 'failed', error = ?, stopped_at = now() "
            "WHERE id = ? AND status <> 'failed'",
            [error, row["id"]],
        )
        return self._state("failed", row | {"error": error})

    @staticmethod
    def _state(status: str, row: dict[str, Any]) -> SessionState:
        """Build a state from a session row.

        Args:
            status: The status to report.
            row: The session's database row.

        Returns:
            The state.
        """
        return SessionState(
            status=status,
            repo=row["repo"],
            gpu_index=row["gpu_index"],
            context=row["context"],
            sessions=row.get("sessions"),
            gpu_share=row["gpu_share"],
            public=row["public"],
            started_by=row["started_by"],
            started_at=row["started_at"],
            error=row["error"] if status == "failed" else "",
            engine=row.get("engine"),
            backend=row.get("backend"),
            model_file=row.get("model_file"),
            mtp=row.get("mtp"),
            image=row.get("image"),
            revision=row.get("revision"),
        )

    def host_memory(self) -> int | None:
        """Return the system memory that the session's processes use now.

        It leaves out the page cache (the model file that was read), which Linux frees when other
        programs need the memory.

        Returns:
            Bytes, or None without a session or when Docker can't tell.
        """
        container = self._container()
        if container is None:
            return None
        try:
            stats = container.stats(stream=False, one_shot=True)
        except docker.errors.APIError as exc:
            log.warning("could not read the memory of the AI session: %s", exc)
            return None
        parts = (stats.get("memory_stats") or {}).get("stats") or {}
        if "anon" in parts:  # cgroup v2
            return int(parts["anon"]) + int(parts.get("shmem", 0))
        return int(parts["rss"]) if "rss" in parts else None

    def log_tail(self, lines: int = 20) -> str:
        """Return the end of the running session's log.

        Args:
            lines: How many lines.

        Returns:
            The lines, or an empty string without a session.
        """
        container = self._container()
        if container is None:
            return ""
        return clean_log(container.logs(tail=300).decode(errors="replace"), lines)

    def start(
        self, request: SessionRequest, api_key: str, actor: str, *, wait: bool = False
    ) -> int:
        """Record a new session, then pull the image and run the container in the background.

        Args:
            request: What to serve and with which resources.
            api_key: The key clients must send.
            actor: Who started it.
            wait: Run the launch in this thread (tests).

        Returns:
            The session id.

        Raises:
            ValidationError: If a session is already starting or running.
        """
        with self._lock:
            if self._launching is not None:
                raise ValidationError("An AI session is already starting.")
            container = self._container()
            if container is not None:
                container.reload()
                if container.status in ("created", "running", "restarting"):
                    raise ValidationError(
                        "An AI session is already running. Stop it before starting another model."
                    )
                container.remove(force=True)  # a failed or stopped one
            session_id = self._db.scalar(
                "INSERT INTO ai_sessions (repo, gpu_index, context, sessions, gpu_share, public, "
                "engine, backend, model_file, image, revision, mtp, status, started_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'started', ?) RETURNING id",
                [
                    request.repo,
                    request.gpu_index,
                    request.context,
                    request.users,
                    request.gpu_share,
                    request.public,
                    request.engine,
                    (request.backend or LLAMACPP_BACKENDS.get(request.gpu_vendor, "vulkan"))
                    if request.engine == "llamacpp"
                    else request.backend,
                    request.model_file,
                    session_image(request, self._settings),
                    request.revision,
                    request.mtp,
                    actor,
                ],
            )
            self._launching = session_id
        if wait:
            self._launch(request, api_key, session_id)
        else:
            threading.Thread(
                target=self._launch,
                args=(request, api_key, session_id),
                name="ow-ai-start",
                daemon=True,
            ).start()
        return session_id

    def _launch(self, request: SessionRequest, api_key: str, session_id: int) -> None:
        """Pull the image if needed and run the container; record a failure on the session.

        Args:
            request: What to serve and with which resources.
            api_key: The key clients must send.
            session_id: The session's database id.
        """
        started = False
        try:
            network = self._ensure_network()
            spec = session_spec(request, self._settings, api_key, session_id)
            image = spec.pop("image")
            self._ensure_image(image)
            started = True
            self._client.containers.run(image, **spec)
            if request.public:
                self._connect(network, self._settings.traefik_container)
            log.info("AI session %s: %s on GPU %s", session_id, request.repo, request.gpu_index)
        except (docker.errors.DockerException, ValidationError) as exc:
            log.warning("AI session %s could not start: %s", session_id, exc)
            self._db.execute(
                "UPDATE ai_sessions SET status = 'failed', error = ?, stopped_at = now() "
                "WHERE id = ?",
                [f"The AI session could not start: {exc}", session_id],
            )
            if started:
                self._remove_failed()
        finally:
            self._launching = None

    def _remove_failed(self) -> None:
        """Remove the container of a failed start; it would block the next start."""
        try:
            container = self._container()
            if container is not None:
                container.remove(force=True)
        except docker.errors.DockerException as exc:
            log.warning("could not remove the AI session that failed to start: %s", exc)

    def stop(self) -> str | None:
        """Stop and remove the session container.

        Returns:
            The model that was served, or None if no session existed.
        """
        container = self._container()
        row = self._db.one("SELECT * FROM ai_sessions ORDER BY id DESC LIMIT 1")
        if row is not None:
            self._db.execute(
                "UPDATE ai_sessions SET status = 'stopped', stopped_at = now() "
                "WHERE id = ? AND status = 'started'",
                [row["id"]],
            )
        if container is None:
            return None
        repo = container.labels.get(LABEL_REPO)
        container.remove(force=True)
        return repo

    def ensure_connected(self) -> None:
        """Reconnect Traefik to the session network if the API is public (after a restart)."""
        container = self._container()
        if container is None or "traefik.enable" not in container.labels:
            return
        self._connect(self._ensure_network(), self._settings.traefik_container)

    def _ensure_network(self) -> Any:
        """Return the session network, creating it if needed (internal: no internet).

        Returns:
            The Docker network.
        """
        return ensure_network(self._client)

    def _connect(self, network: Any, container: str) -> None:
        """Connect a container to a network, if not already connected.

        Args:
            network: Docker network.
            container: Container name.
        """
        join_network(network, (container,))

    def _ensure_image(self, image: str) -> None:
        """Pull the engine's image (build Basalt's) unless it is there. It can be tens of GB.

        Args:
            image: The image of the session.

        Raises:
            ValidationError: If it can't be pulled.
        """
        try:
            self._client.images.get(image)
        except docker.errors.ImageNotFound:
            if image.startswith(f"{basalt.IMAGE}:"):
                self._build_basalt(image)
                return
            log.info("pulling %s", image)
            try:
                self._client.images.pull(image)
            except docker.errors.DockerException as exc:
                raise ValidationError(f"Could not pull {image}: {exc}") from exc

    def _build_basalt(self, image: str) -> None:
        """Build Basalt's image from the source of its release (some minutes, one time).

        Args:
            image: ``ow-basalt:<release>``.

        Raises:
            ValidationError: If the source can't be fetched or the build fails.
        """
        url = basalt.SOURCE_URL.format(version=image.partition(":")[2])
        log.info("building %s from %s", image, url)
        # The build starts one compiler per CPU that it sees: fewer when there is little memory.
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        cpus = max(min(os.cpu_count() or 1, memory // basalt.BUILD_JOB_BYTES), 1)
        try:
            response = httpx2.get(url, follow_redirects=True, timeout=120.0)
            response.raise_for_status()
            context = basalt.build_context(response.content)
        except (httpx2.HTTPError, tarfile.TarError, OSError) as exc:
            raise ValidationError(f"Could not get the source of Basalt: {exc}") from exc
        try:
            for line in self._client.api.build(
                fileobj=context,
                custom_context=True,
                tag=image,
                rm=True,
                forcerm=True,
                decode=True,
                container_limits={"cpusetcpus": f"0-{cpus - 1}"},
            ):
                if "error" in line:
                    raise ValidationError(f"Could not build {image}: {line['error'][-1000:]}")
        except docker.errors.DockerException as exc:
            raise ValidationError(f"Could not build {image}: {exc}") from exc
