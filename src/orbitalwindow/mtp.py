# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Drafting with MTP layers (#141): which engines can do it, and which models vLLM drafts with.

Drafting is a request, not a requirement: a model or an engine that can't draft runs without it.
llama.cpp drafts with every GGUF file that has the layers (``gguf.Layout.mtp``). vLLM drafts only
with the model families that it has the code for, and only when the weights have the layers: a
quantized version often leaves them out, although its ``config.json`` still names them.
"""

import json
import re
from collections.abc import Callable, Iterable
from functools import lru_cache
from pathlib import Path
from typing import Any

ENGINES = ("llamacpp", "vllm")
# vLLM on Intel GPUs is not tested with MTP.
VLLM_VENDORS = ("nvidia",)
# Tokens that vLLM guesses at a time: the value that its documentation recommends to start with.
VLLM_DRAFT_TOKENS = 1
# ``model_type`` of the families that vLLM v0.30.0 drafts with (``vllm/config/speculative.py``).
VLLM_FAMILIES = frozenset(
    {
        "deepseek_v3",
        "deepseek_v32",
        "deepseek_v4",
        "ernie4_5_moe",
        "exaone_moe",
        "glm4_moe",
        "glm4_moe_lite",
        "glm_moe_dsa",
        "hy_v3",
        "hy_v4",
        "longcat_flash",
        "nemotron_h",
        "qwen3_5",
        "qwen3_5_moe",
        "qwen3_5_moe_text",
        "qwen3_5_text",
        "qwen3_next",
        "qwen4_exp",
        "qwen4_exp_text",
    }
)
# Tensors of an MTP layer: ``mtp.fc.weight`` (Qwen), ``model.layers.61.eh_proj.weight`` (DeepSeek,
# GLM: the layer after the last one).
TENSOR_RE = re.compile(r"(^|\.)mtp(_\w+)?\.|\.eh_proj\.|\.mtp_block\.")
INDEX_FILE = "model.safetensors.index.json"
MAX_HEADER_BYTES = 64 << 20  # a larger header is not a safetensors file


def vllm_command() -> list[str]:
    """Return the options that make vLLM draft with the model's own MTP layers.

    Returns:
        Options for ``vllm serve``.
    """
    return [
        "--speculative-config",
        json.dumps({"method": "mtp", "num_speculative_tokens": VLLM_DRAFT_TOKENS}),
    ]


def vllm_can_draft(
    vendor: str, config: dict[str, Any] | None, tensors: Callable[[], Iterable[str]]
) -> bool:
    """Tell whether vLLM can draft with a model.

    Args:
        vendor: The GPU vendor.
        config: The model's ``config.json``, or None.
        tensors: Returns the names of the model's tensors; called only for a family that can.

    Returns:
        True when the GPU, the family and the weights allow it.
    """
    if vendor not in VLLM_VENDORS or (config or {}).get("model_type") not in VLLM_FAMILIES:
        return False
    return any(TENSOR_RE.search(name) for name in tensors())


def index_tensors(data: Any) -> list[str]:
    """Return the tensor names from a safetensors index file.

    Args:
        data: The decoded JSON of ``INDEX_FILE``.

    Returns:
        The names; empty when it is not an index.
    """
    weights = data.get("weight_map") if isinstance(data, dict) else None
    return list(weights) if isinstance(weights, dict) else []


def header_tensors(read: Callable[[int, int], bytes]) -> list[str]:
    """Return the tensor names from the header of a safetensors file.

    Args:
        read: Returns the bytes at an offset, with a length; fewer at the end or on an error.

    Returns:
        The names; empty when the header can't be read.
    """
    size = int.from_bytes(read(0, 8), "little")
    if not 0 < size <= MAX_HEADER_BYTES:
        return []
    try:
        header = json.loads(read(8, size))
    except ValueError:
        return []
    return [name for name in header if name != "__metadata__"] if isinstance(header, dict) else []


def folder_tensors(folder: Path) -> tuple[str, ...]:
    """Return the tensor names of the safetensors weights in a model folder.

    Args:
        folder: The model folder.

    Returns:
        The names.
    """
    names: list[str] = []
    for file in sorted(folder.glob("*.safetensors")):
        try:
            changed = file.stat().st_mtime_ns
        except OSError:
            continue
        names += _file_tensors(file, changed)
    return tuple(names)


@lru_cache(maxsize=512)
def _file_tensors(file: Path, changed: int) -> tuple[str, ...]:
    """Return the tensor names of one file; read again only when the file changed.

    Args:
        file: The safetensors file.
        changed: Its modification time.

    Returns:
        The names; empty when the file can't be read.
    """
    try:
        with file.open("rb") as stream:

            def read(offset: int, size: int) -> bytes:
                """Return a part of the file."""
                stream.seek(offset)
                return stream.read(size)

            return tuple(header_tensors(read))
    except OSError:
        return ()
