# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Radiance as the engine of the AI session, for AMD Radeon GPUs (#115, ADR 0058).

Radiance loads its own model files, ``.rad``: one file with the weights, the tokenizer, the vision
tower and the drafter. It keeps the experts of a MoE model that do not fit on the GPU in system
memory, and reads the n-gram table of Qwen4 from the disk. The session runs the published image.

A file starts with a header, the metadata and a list of the weights (``radiance/rad_format.h`` in
the image). The metadata has the keys of the model's ``config.json``, so the fit check reads the
same keys as for safetensors models.
"""

import json
import re
import struct
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

from docker.types import Ulimit

from .basalt import Pack, model_name
from .fit import HOST_MARGIN_BYTES, VLLM_SEQS, Shape, shape_from_config
from .gguf import GgufModel

SUFFIX = ".rad"
MODEL_MOUNT = "/models"
# The GPUs that the image has code for: RDNA 3, 3.5 and 4 (its label ``radiance.gpu-targets``).
GPU_TARGETS = frozenset(
    ("gfx1100", "gfx1101", "gfx1102", "gfx1103", "gfx1150", "gfx1151", "gfx1152")
    + ("gfx1200", "gfx1201")
)
# The repositories that autotune knows, as ``basalt.KNOWN``: only of the author of Radiance.
KNOWN = {
    "qwen4-35b-a3b": ("StillDeadcode/qwen4-35b-a3b-iqr-v4", ""),
    "qwen3.6-35b-a3b": ("StillDeadcode/qwen3.6-35b-a3b-iq8r", ""),
    "qwen3.8-27b": ("StillDeadcode/qwen3.8-27b-iqr-v4", ""),
    "qwen3.8-flash-next": ("StillDeadcode/qwen3.8-next-flash-fp8-iq4r-moe", ""),
    "gemma-4-26b-a4b-it": ("StillDeadcode/gemma4-26b-a4b-dflash-fp8", ""),
    "muse-glimmer-30b": ("StillDeadcode/muse-glimmer-30b-iq8r-dflash", ""),
    "minicpm5-2b": ("StillDeadcode/minicpm5-2b-iq8r", ""),
}
# The number formats and what follows them in the name, e.g. ``iq4r-v4-df2-1215`` or ``fp8``.
QUANT_RE = re.compile(r"-((?:iq\d|i\d|mxfp\d|fp\d|bf16).*)$", re.IGNORECASE)
MAGIC = 0x31444152  # "RAD1"
VERSION = 2
# magic, version, bytes of the file, 5 texts, then offset and size of: texts, metadata, weights
HEADER = struct.Struct("<II6Q6Q")
KEY_VALUE = struct.Struct("<QI4x8s")  # key, type, value
TYPE_INT, TYPE_TEXT = 1, 2
ENTRY = struct.Struct("<Q72x4xi24xQ16x")  # name, expert (-1: none), bytes
HEAD_LIMIT = 64 << 20  # a larger start of the file is not one (12 MB for a 120 GB model)
# More room in system memory for experts than the fit check calculates: Radiance refuses to start
# when the experts do not fit in the GPU memory and this pool together.
HOST_POOL_MARGIN = 1 << 30
NGRAM_TABLE = ".ple_ngram."  # the table that ``ngram-placement`` moves
# The key comes from the environment: arguments are visible to every process on the server.
START = """set -eu
umask 077
printf '%s' "$OW_CONFIG" > /tmp/radiance.json
unset OW_CONFIG
exec radiance --config /tmp/radiance.json
"""


def packs(files: list[tuple[str, int]]) -> list[GgufModel]:
    """List the Radiance files in a repository or folder.

    Args:
        files: (path, bytes) of the files.

    Returns:
        One model per file, smallest first.
    """
    found = []
    for path, size in files:
        if path.endswith(SUFFIX):
            match = QUANT_RE.search(PurePosixPath(path).stem)
            quant = match.group(1) if match else ""
            found.append(GgufModel(path, quant, (path,), size, (size,)))
    return sorted(found, key=lambda model: (model.bytes, model.name))


def known_packs(repo: str) -> tuple[str, str] | None:
    """Find the Radiance repository of a model, as ``basalt.known_packs`` does.

    Args:
        repo: The model id, e.g. ``unsloth/Qwen4-35B-A3B-GGUF``.

    Returns:
        The repository, and how the names of the model's files start; None when there is none.
    """
    return KNOWN.get(model_name(repo))


def read_pack(read: Callable[[int, int], bytes], seqs: int = VLLM_SEQS) -> Pack | None:
    """Read the sizes and the shape of a Radiance file from its start.

    Args:
        read: Returns ``size`` bytes at ``offset`` of the file.
        seqs: Requests served at the same time.

    Returns:
        The facts, or None when the file is not a Radiance file or can't be read.
    """
    try:
        fields = HEADER.unpack(read(0, HEADER.size))
        if fields[:2] != (MAGIC, VERSION):
            return None
        texts_at, texts_size, meta_at, meta_count, list_at, list_count = fields[8:]
        end = max(
            texts_at + texts_size,
            meta_at + meta_count * KEY_VALUE.size,
            list_at + list_count * ENTRY.size,
        )
        if end > HEAD_LIMIT:
            return None
        head = read(0, end)
        if len(head) < end:
            return None

        def text(offset: int) -> str:
            """Return the text at an offset of the file's texts."""
            start = texts_at + offset
            return head[start : head.index(b"\0", start)].decode(errors="replace")

        metadata: dict[str, Any] = {}
        for index in range(meta_count):
            key, kind, raw = KEY_VALUE.unpack_from(head, meta_at + index * KEY_VALUE.size)
            if kind in (TYPE_INT, TYPE_TEXT):
                number = struct.unpack("<q", raw)[0]
                metadata[text(key)] = number if kind == TYPE_INT else text(number)
        weights = experts = lazy = 0
        for index in range(list_count):
            name, expert, size = ENTRY.unpack_from(head, list_at + index * ENTRY.size)
            weights += size
            if expert >= 0:
                experts += size
            elif NGRAM_TABLE in text(name):
                lazy += size
        architecture = text(fields[3])
    except struct.error, ValueError:
        return None
    return Pack(architecture, _shape(metadata, seqs), weights, experts, lazy)


def _shape(metadata: dict[str, Any], seqs: int) -> Shape | None:
    """Return the attention shape: the keys of ``config.json``, with lists as text.

    Args:
        metadata: The file's metadata.
        seqs: Requests served at the same time.

    Returns:
        The shape, or None when keys are missing (not a language model).
    """
    kinds = metadata.get("layer_types")
    config = metadata | {"torch_dtype": "int8"}  # kv-cache-dtype, see ``config``
    if isinstance(kinds, str):
        config["layer_types"] = kinds.split()
    return shape_from_config(config, seqs)


def read_file(path: str, seqs: int = VLLM_SEQS) -> Pack | None:
    """Read the facts of a Radiance file on this server.

    Args:
        path: The file.
        seqs: Requests served at the same time.

    Returns:
        The facts, or None when they can't be read.
    """

    def read(offset: int, size: int) -> bytes:
        """Return bytes of the file."""
        file.seek(offset)
        return file.read(size)

    try:
        with open(path, "rb") as file:
            return read_pack(read, seqs)
    except OSError:
        return None


def config(
    model_file: str, repo: str, context: int, users: int, port: int, host_pool_mib: int = 0
) -> str:
    """Return Radiance's settings file for a session.

    Args:
        model_file: The ``.rad`` file.
        repo: The model id, which clients use as the model name.
        context: Tokens per session.
        users: Requests at the same time.
        port: The port to listen on.
        host_pool_mib: System memory for the experts that do not fit on the GPU.

    Returns:
        JSON, which Radiance reads as YAML.
    """
    return json.dumps(
        {
            "server": {"host": "0.0.0.0", "port": port, "api-key-env": "OW_API_KEY"},
            "memory": {"host-headroom-mib": HOST_MARGIN_BYTES >> 20},
            "models": {
                repo: {
                    "model": f"{MODEL_MOUNT}/{PurePosixPath(model_file).name}",
                    "tp": 1,  # one GPU: the only one that the container sees
                    "max-num-seqs": users,
                    "max-model-len": context,
                    # Half of the memory for the context. The author of the models uses it too.
                    "kv-cache-dtype": "i8",
                    # In memory, the table of Qwen4-35B-A3B would lock 19 GB.
                    "ngram-placement": "disk",
                    "host-pool-mib": host_pool_mib,
                    "preload": True,  # else the first request waits for the load
                }
            },
        }
    )


def spec(
    image: str,
    model_dir: str,
    model_file: str,
    render_node: str,
    settings: str,
    api_key: str,
    port: int,
    tz: str,
) -> dict[str, Any]:
    """Build the part of the ``containers.run`` arguments that is special for Radiance.

    Args:
        image: The Radiance image.
        model_dir: The model's folder on the host.
        model_file: The ``.rad`` file in it.
        render_node: The render device of the GPU.
        settings: Radiance's settings file (``config``).
        api_key: The key clients must send.
        port: The port to listen on.
        tz: Time zone.

    Returns:
        Keyword arguments for ``client.containers.run``.
    """
    return {
        "image": image,
        "entrypoint": ["sh", "-c", START],
        # The image's user is not in the group of the GPU devices, whose number differs per host.
        "user": "0:0",
        "environment": {"OW_CONFIG": settings, "OW_API_KEY": api_key, "TZ": tz},
        "volumes": {
            f"{model_dir}/{model_file}": {
                "bind": f"{MODEL_MOUNT}/{PurePosixPath(model_file).name}",
                "mode": "ro",
            }
        },
        # ROCm uses only the GPUs whose render device it can open.
        "devices": ["/dev/kfd:/dev/kfd:rwm", f"{render_node}:{render_node}:rwm"],
        # The experts in system memory are locked there, for the GPU to read.
        "ulimits": [Ulimit(name="memlock", soft=-1, hard=-1)],
        "cap_drop": ["ALL"],
        "healthcheck": {
            "test": ["CMD", "curl", "-fsS", "-o", "/dev/null", f"http://127.0.0.1:{port}/health"],
            "interval": 10 * 10**9,
            "timeout": 5 * 10**9,
            "start_period": 30 * 60 * 10**9,
            "start_interval": 5 * 10**9,
            "retries": 3,
        },
    }
