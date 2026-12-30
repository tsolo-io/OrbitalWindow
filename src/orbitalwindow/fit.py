# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Will a model fit on the GPU? A GPU memory estimate for serving it with vLLM.

Needed memory = weights (the safetensors or GGUF files, loaded as they are) + KV cache for the
context length + overhead (vLLM: CUDA context, activations, CUDA graphs; llama.cpp: compute
buffers). vLLM uses at most ``GPU_SHARE`` of a GPU by default, so a model "fits" when the total is
within that share. With llama.cpp, the routed experts of a MoE model can stay in host memory
when the rest does not fit (llama.cpp's ``--fit`` places them), and very large tensors are read
from disk when needed (#97). Full-attention layers cache every token of the context;
sliding-window layers only their window (#60); linear-attention layers of hybrid models nothing
that grows.
"""

from dataclasses import dataclass
from typing import Any

# The fit check plans for the least coding tools need: OpenCode's first request alone is about
# 7,500 tokens, and the conversation grows from there (ADR 0031).
CODING_CONTEXT = 32_768
DEFAULT_CONTEXT = CODING_CONTEXT
SUGGESTED_CONTEXT = 65_536  # the session's default when it fits
GPU_SHARE = 0.9  # vLLM's default --gpu-memory-utilization
LLAMACPP_SHARE = 0.95  # llama.cpp has no such limit; leave a little for the desktops' encoders
OVERHEAD_BYTES = 1.5e9
OVERHEAD_SHARE = 0.05  # of the weights: activations grow with the model
# llama.cpp needs only its compute buffers (measured on an A770: weights + KV cache are within a
# few hundred MB of the GPU memory used, for gpt-oss-20b and Qwen3.5-9B).
LLAMACPP_OVERHEAD_BYTES = 0.5e9
GIB = 1024**3  # GPU memory is shown in binary units, as nvidia-smi and the admin page do
# More GPU memory when llama.cpp drafts with the MTP layers. Measured with Qwen4-35B-A3B on an
# R9700: 1.3 GiB on average, 2.0 GiB with 10 users (#98). The larger one, to be safe.
LLAMACPP_MTP_BYTES = 2 * GIB
# Requests served at the same time when none are given (the "sessions at the same time" setting);
# with vLLM, each keeps its own sliding window.
VLLM_SEQS = 4
DTYPE_BYTES = {"float32": 4, "float16": 2, "bfloat16": 2, "int8": 1}
# GPU cache for the experts of a MoE model that stay in host memory (llama.cpp --moe-cache-mib).
# The AI session turns it on when experts go to host memory. --fit keeps the GPU full, so the
# cache pushes as many more bytes of experts into host memory (measured on amdai, #97).
LLAMACPP_MOE_CACHE_BYTES = 4 * GIB
# Host memory that experts in host memory must leave free, for the desktops and the services.
HOST_MARGIN_BYTES = 8 * GIB


@dataclass(frozen=True)
class Shape:
    """What the KV cache size depends on, from the model's ``config.json``."""

    layers: int  # full-attention layers (hybrid models: not the linear-attention ones)
    kv_heads: int
    head_dim: int
    kv_bytes: int  # per value
    max_context: int | None
    full_bytes: int | None = None  # bytes per token of all full layers, when they differ per layer
    swa_bytes: int = 0  # bytes per cached token of all sliding-window layers
    swa_tokens: int = 0  # tokens the sliding-window layers keep (window × requests + a batch)
    state_bytes: int = 0  # the fixed state of all linear-attention layers, for all requests

    @property
    def kv_per_token(self) -> int:
        """Return the KV cache size of one token of context (keys and values, full layers).

        Returns:
            Bytes per token.
        """
        if self.full_bytes is not None:
            return self.full_bytes
        return 2 * self.layers * self.kv_heads * self.head_dim * self.kv_bytes

    def kv_cache(self, context: int) -> int:
        """Return the KV cache for a context: full layers grow with it, sliding ones stop.

        The state of the linear-attention layers is added: it does not depend on the context.

        Args:
            context: Context length in tokens.

        Returns:
            Bytes.
        """
        return (
            self.kv_per_token * context
            + self.swa_bytes * min(context, self.swa_tokens)
            + self.state_bytes
        )


def shape_from_config(config: dict[str, Any], seqs: int = VLLM_SEQS) -> Shape | None:
    """Read the attention shape from a model configuration.

    Multimodal models keep the language model's settings in ``text_config``. In ``layer_types``,
    ``sliding_attention`` layers cache only their ``sliding_window`` (per request); other kinds
    (linear attention) have no KV cache that grows.

    Args:
        config: The parsed ``config.json``.
        seqs: Requests served at the same time; each keeps its own sliding window.

    Returns:
        The shape, or None if the configuration lacks the needed fields.
    """
    text = config.get("text_config") or config
    try:
        layers = int(text["num_hidden_layers"])
        # Hybrid models (Qwen3.5, Qwen3-Next) mix full attention with linear attention layers,
        # whose state doesn't grow with the context: only the full attention layers count.
        kinds = text.get("layer_types")
        sliding = 0
        if isinstance(kinds, list) and "full_attention" in kinds:
            layers = kinds.count("full_attention")
            sliding = kinds.count("sliding_attention")
        heads = int(text["num_attention_heads"])
        kv_heads = int(text.get("num_key_value_heads") or heads)
        head_dim = int(text.get("head_dim") or int(text["hidden_size"]) // heads)
        window = int(text.get("sliding_window") or 0) if sliding else 0
    except KeyError, TypeError, ValueError, ZeroDivisionError:
        return None
    dtype = str(text.get("torch_dtype") or text.get("dtype") or config.get("torch_dtype") or "")
    kv_bytes = DTYPE_BYTES.get(dtype, 2)
    max_context = text.get("max_position_embeddings")
    return Shape(
        layers=layers,
        kv_heads=kv_heads,
        head_dim=head_dim,
        kv_bytes=kv_bytes,
        max_context=int(max_context) if max_context else None,
        swa_bytes=2 * sliding * kv_heads * head_dim * kv_bytes if window else 0,
        swa_tokens=window * seqs,
    )


@dataclass(frozen=True)
class Estimate:
    weights: float
    kv_cache: float | None  # None when the model's shape is unknown
    overhead: float
    context: int
    shape: Shape | None
    share: float = GPU_SHARE  # of the GPU the engine may use
    experts: float = 0.0  # part of ``weights``: routed experts that can stay in host memory
    lazy: float = 0.0  # not in ``weights``: tensors that llama.cpp reads from disk when needed
    # Contexts that the full-attention layers keep: llama.cpp keeps one for each user (#120).
    contexts: int = 1
    has_mtp: bool = False  # the engine can draft with this model's MTP layers
    mtp: float = 0.0  # part of ``overhead``: llama.cpp's memory for drafting, when it is on

    @property
    def total(self) -> float:
        """Return the memory needed with everything on the GPU.

        Returns:
            Bytes; without a known shape, weights and overhead only.
        """
        return self.weights + (self.kv_cache or 0) + self.overhead

    @property
    def minimum(self) -> float:
        """Return the GPU memory needed with all the routed experts in host memory.

        Returns:
            Bytes.
        """
        return self.total - self.experts

    def placement(self, gpu_bytes: float, moe_cache: float = 0.0) -> tuple[float, float]:
        """Return where the model goes: as much as fits on the GPU, the experts that don't in RAM.

        Args:
            gpu_bytes: Total memory of the GPU.
            moe_cache: The GPU cache for experts in host memory, used only when some are there.
                It takes room on the GPU, so as many more bytes of experts go to host memory.

        Returns:
            Bytes of the model on the GPU (without the cache) and bytes in host memory.
        """
        room = gpu_bytes * self.share
        if self.total <= room or not self.experts:
            return self.total, 0.0
        host = min(self.total - max(room, self.minimum) + moe_cache, self.experts)
        return self.total - host, host

    def max_context(
        self, gpu_bytes: float, kv_limit: float | None = None, host: bool = False
    ) -> int | None:
        """Return the longest context whose KV cache fits next to the weights.

        With llama.cpp, the context of each user: each one keeps its own (``contexts``).

        Args:
            gpu_bytes: Total memory of the GPU.
            kv_limit: Largest KV cache the GPU can hold, or None for no limit.
            host: True to count the routed experts as in host memory.

        Returns:
            Tokens (capped at the model's maximum), 0 if not even the weights fit, or None
            without a known shape.
        """
        if self.shape is None:
            return None
        weights = self.weights - self.experts if host else self.weights
        room = gpu_bytes * self.share - weights - self.overhead
        if kv_limit:
            room = min(room, kv_limit)
        room -= self.shape.swa_bytes * self.shape.swa_tokens  # the windows, whatever the context
        room -= self.shape.state_bytes  # the linear-attention state, whatever the context
        if self.shape.kv_per_token == 0:  # only sliding windows: the context costs nothing more
            tokens = self.shape.max_context or 0 if room >= 0 else 0
        else:
            tokens = max(int(room // (self.shape.kv_per_token * self.contexts)), 0)
        return min(tokens, self.shape.max_context) if self.shape.max_context else tokens


def estimate(
    weights: float,
    config: dict[str, Any] | None,
    context: int = DEFAULT_CONTEXT,
    shape: Shape | None = None,
    engine: str = "vllm",
    experts: float = 0.0,
    lazy: float = 0.0,
    seqs: int = VLLM_SEQS,
    contexts: int = 1,
    has_mtp: bool = False,
    mtp: bool = False,
) -> Estimate:
    """Estimate the GPU memory for serving a model.

    Args:
        weights: Size of the weight files in bytes.
        config: The model's ``config.json``, or None if it couldn't be read.
        context: Context length to plan the KV cache for (capped at the model's maximum).
        shape: The attention shape when there is no ``config.json`` (a GGUF file's metadata).
        engine: ``vllm`` or ``llamacpp``; their overhead differs.
        experts: llama.cpp: bytes of routed experts (part of ``weights``).
        lazy: llama.cpp: bytes read from disk when needed (part of ``weights``, left out).
        seqs: Requests served at the same time, for a shape read from ``config``.
        contexts: llama.cpp: the sessions at the same time. Each keeps its own cache of the full
            context, so one user's long prompt never takes the room of another (#120). vLLM
            shares one cache and makes requests wait when it is full: 1.
        has_mtp: The engine can draft with the model's MTP layers.
        mtp: Draft with them; ignored without the layers. Only llama.cpp needs more memory: vLLM's
            layers are in ``weights``, and it takes its share of the GPU at the start.

    Returns:
        The estimate.
    """
    shape = shape or (shape_from_config(config, seqs) if config else None)
    if shape is not None and shape.max_context:
        context = min(context, shape.max_context)
    kv_cache = shape.kv_cache(context) if shape else None
    if engine == "llamacpp":
        if shape is not None:
            kv_cache += shape.kv_per_token * context * (contexts - 1)
        drafting = LLAMACPP_MTP_BYTES if mtp and has_mtp else 0.0
        return Estimate(
            weights - lazy,
            kv_cache,
            LLAMACPP_OVERHEAD_BYTES + drafting,
            context,
            shape,
            LLAMACPP_SHARE,
            experts,
            lazy,
            contexts,
            has_mtp,
            drafting,
        )
    overhead, share = OVERHEAD_BYTES + OVERHEAD_SHARE * weights, GPU_SHARE
    return Estimate(weights, kv_cache, overhead, context, shape, share, has_mtp=has_mtp)


def suggest_context(
    estimate: Estimate, gpu_total: float | None, kv_limit: float | None = None
) -> int:
    """Return the context a session should start with.

    ``SUGGESTED_CONTEXT``, or less when the model allows less, the cache would not fit in
    ``GPU_SHARE`` of the GPU next to the weights (next to the weights without the routed experts,
    when the context would otherwise be shorter than coding tools need), or the cache would be
    larger than the GPU's limit. Rounded down to whole thousands (1,024).

    Args:
        estimate: The model's estimate (its shape gives the cache per token and the maximum).
        gpu_total: Memory of the GPU, or None when unknown.
        kv_limit: Largest KV cache the GPU can hold, or None for no limit.

    Returns:
        Tokens; ``DEFAULT_CONTEXT`` when nothing better is known or not even the weights fit.
    """
    if estimate.shape is None:
        return DEFAULT_CONTEXT
    tokens = SUGGESTED_CONTEXT
    if estimate.shape.max_context:
        tokens = min(tokens, estimate.shape.max_context)
    if gpu_total:
        longest = estimate.max_context(gpu_total, kv_limit) or 0
        if longest < CODING_CONTEXT and estimate.experts:
            longest = estimate.max_context(gpu_total, kv_limit, host=True) or 0
        if longest < 1024:
            return min(DEFAULT_CONTEXT, tokens)
        tokens = min(tokens, longest // 1024 * 1024)
    return tokens


@dataclass(frozen=True)
class Gpu:
    name: str
    total: float
    free: float
    kv_limit: float | None = None  # largest KV cache the GPU can hold in one block


@dataclass(frozen=True)
class Verdict:
    level: str  # fits | busy | host | tight | too-big | unknown
    text: str


def verdict(
    needed: float, gpu: Gpu | None, kv_cache: float | None = None, share: float = GPU_SHARE
) -> Verdict:
    """Compare an estimate with a GPU.

    Args:
        needed: Bytes the model needs.
        gpu: The GPU to run it on, or None if there is no GPU information.
        kv_cache: Bytes of KV cache in the estimate, checked against the GPU's limit.
        share: Share of the GPU the engine may use (``Estimate.share``).

    Returns:
        The level and a short explanation.
    """
    if gpu is None:
        return Verdict("unknown", "No GPU information (NVIDIA and Intel only).")
    usable = gpu.total * share
    if needed <= usable and gpu.kv_limit and kv_cache and kv_cache > gpu.kv_limit:
        return Verdict(
            "tight",
            f"Fits on the {gpu.name} with a shorter context: its context cache can be at most "
            f"{gpu.kv_limit / GIB:.2f} GB.",
        )
    if needed <= usable:
        if needed <= gpu.free:
            return Verdict("fits", f"Fits on the {gpu.name}.")
        return Verdict(
            "busy",
            f"Fits on the {gpu.name}, but only {gpu.free / GIB:.1f} GB is free right now.",
        )
    if needed <= gpu.total:
        return Verdict(
            "tight",
            f"Tight: needs more than the {share:.0%} of the {gpu.name} that the AI engine uses. "
            "A shorter context may help.",
        )
    return Verdict("too-big", f"Too big for the {gpu.name} ({gpu.total / GIB:.0f} GB).")


def check(estimate: Estimate, gpu: Gpu | None, host_free: float | None = None) -> Verdict:
    """Compare an estimate with a GPU, and with host memory for experts that don't fit (#97).

    Args:
        estimate: The model's estimate.
        gpu: The GPU to run it on, or None if there is no GPU information.
        host_free: Host memory available now, or None when unknown.

    Returns:
        The level and a short explanation; ``host`` when the model fits only with a part of its
        experts in host memory, which is slower.
    """
    result = verdict(estimate.total, gpu, estimate.kv_cache, estimate.share)
    if gpu is None or result.level not in ("tight", "too-big") or not estimate.experts:
        return result
    if estimate.minimum > gpu.total * estimate.share:
        return result
    on_gpu, in_ram = estimate.placement(gpu.total, LLAMACPP_MOE_CACHE_BYTES)
    if host_free is not None and in_ram > host_free - HOST_MARGIN_BYTES:
        return Verdict(
            "too-big",
            f"Too big: {in_ram / GIB:.1f} GB of experts must go in host memory, but only "
            f"{max(host_free - HOST_MARGIN_BYTES, 0) / GIB:.1f} GB can be used now.",
        )
    return Verdict(
        "host",
        f"Fits with host memory, slower: {on_gpu / GIB:.1f} GB on the {gpu.name}, "
        f"{in_ram / GIB:.1f} GB of experts in host memory.",
    )
