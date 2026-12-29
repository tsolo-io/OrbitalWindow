# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Basalt as the engine of the AI session, for NVIDIA Blackwell GPUs (#95, ADR 0056).

Basalt loads its own model files, ``.basalt`` *packs*: one file with the weights, the tokenizer and
the drafter, on Hugging Face as ``<org>/<model>-Basalt``. It keeps the experts of a MoE model that
do not fit on the GPU in system memory. Its project publishes no container image, so OrbitalWindow
builds one from the source of a pinned release (``build_context``).

A pack starts with a table of named sections (``include/basalt/core/model_format.hpp`` in Basalt).
The section ``meta`` has the metadata of a GGUF file as JSON, so the fit check reads the same keys.
"""

import io
import json
import re
import struct
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from docker.types import DeviceRequest

from . import gguf
from .fit import Shape
from .gguf import GgufModel

SUFFIX = ".basalt"
IMAGE = "ow-basalt"  # built on this server; the tag is the release
SOURCE_URL = "https://github.com/jesdga95/basalt/archive/refs/tags/{version}.tar.gz"
DATA_VOLUME = "ow-basalt-data"  # Basalt's logs and counters
MODEL_MOUNT = "/models"
# The GPUs that Basalt runs on, by name: compute capability 12.0 and 12.1.
# "RTX 5000" is older: Turing (Quadro) or Ada.
BLACKWELL_RE = re.compile(r"RTX 50[5-9]0|Blackwell|GB10|DGX Spark|RTX Spark", re.IGNORECASE)
PART_RE = re.compile(r"-(\d{2})\.basalt$")
# The number formats are the end of the name, e.g. ``NVFP4-DQ6_K`` or ``UD-IQ4_XS``.
QUANT_RE = re.compile(r"-((?:NVFP|MXFP|STQ|EXL|UD-|I?Q\d|F8|F16|BF16).*)$", re.IGNORECASE)
BITS_RE = re.compile(r"(?:FP|Q|F)(\d)", re.IGNORECASE)
# The Basalt repositories that autotune knows: model name -> repository, and how the names of the
# model's files start when the repository has more than one model. Only models of an author that we
# looked at are here, so a search on Hugging Face can't bring in an unknown one.
KNOWN = {
    "qwen4-35b-a3b": ("jesdga/Qwen4-35B-A3B-Basalt", ""),
    "qwen3.6-35b-a3b": ("jesdga/Qwen3.6-35B-A3B-Basalt", ""),
    "qwen3.8-27b": ("jesdga/Qwen3.8-27B-Basalt", ""),
    "qwen3.8-flash-next": ("jesdga/Qwen3.8-Flash-Next-Basalt", ""),
    "gemma-4-12b-it": ("jesdga/Gemma-4-Basalt", "Gemma-4-12B-it"),
    "gemma-4-26b-a4b-it": ("jesdga/Gemma-4-Basalt", "Gemma-4-26B-A4B-it"),
    "gemma-4-31b-it": ("jesdga/Gemma-4-Basalt", "Gemma-4-31B-it"),
    "hy4-flash": ("jesdga/Hy4-flash-Basalt", ""),
    "inkling-2-mini": ("jesdga/Inkling-2-Mini-Basalt", ""),
    "deepseek-v4.1-flash-1017": ("jesdga/DeepSeek-V4.1-Flash-1017-Basalt", ""),
    "deepseek-v4.1-flash-1214": ("jesdga/DeepSeek-V4.1-Flash-1214-Basalt", ""),
}
# What repositories add to the name of the same model: the format, or ``Qwen_`` in front.
FORMAT_RE = re.compile(r"^[a-z0-9]+_|-(?:gguf|fp8|awq|gptq|nvfp4)$")
MAGIC = b"BASALTMF"
HEADER_BYTES = 64 << 10
BUILD_JOB_BYTES = 4 << 30  # memory to allow for each compiler of the image build
ENTRY = struct.Struct("<64sQQ32sB15x")  # name, offset, bytes, sha256, part
META_LIMIT = 64 << 20  # a larger ``meta`` section is not one
# Not loaded for a chat: the vision tower (only with --vision), the tokenizer and the tables.
UNUSED_PREFIXES = ("vision/", "tokenizer/", "meta")
# These run one request at a time, and refuse to start with a number of requests.
ONE_SLOT_ARCHITECTURES = ("ernie", "glm")
# The key comes from a file: Basalt refuses it in the settings, and arguments are visible.
START = """set -eu
umask 077
printf '%s' "$OW_CONFIG" > /data/basalt_config.json
printf '%s\\n' "$OW_API_KEY" > /tmp/api_key
unset OW_CONFIG OW_API_KEY
exec basalt serve --config /data/basalt_config.json --host 0.0.0.0 \
  --api-key-file /tmp/api_key --health-loading 503
"""


@dataclass(frozen=True)
class Pack:
    """What the fit check needs to know about a pack."""

    architecture: str
    shape: Shape | None
    weights: int  # bytes that Basalt loads, with ``experts`` and ``lazy``
    experts: int  # routed experts: they can stay in system memory
    lazy: int  # tables that stay on the disk (the n-gram table of Qwen4)


def packs(files: list[tuple[str, int]]) -> list[GgufModel]:
    """List the packs in a repository or folder.

    Args:
        files: (path, bytes) of the files.

    Returns:
        One model per pack, smallest first; the parts of a large pack are together.
    """
    groups: dict[str, list[tuple[str, int]]] = {}
    for path, size in files:
        if path.endswith(SUFFIX):
            groups.setdefault(PART_RE.sub(SUFFIX, path), []).append((path, size))
    found = []
    for key, parts in groups.items():
        parts.sort()
        match = QUANT_RE.search(PurePosixPath(key).stem)
        found.append(
            GgufModel(
                name=parts[0][0],
                quant=match.group(1) if match else "",
                files=tuple(path for path, _ in parts),
                bytes=sum(size for _, size in parts),
                sizes=tuple(size for _, size in parts),
            )
        )
    return sorted(found, key=lambda model: (model.bytes, model.name))


def bits(quant: str) -> int | None:
    """Return the bits per weight that the name of a pack says.

    Args:
        quant: For example ``NVFP4``, ``NVFP4-DQ6_K`` or ``UD-IQ1_M``.

    Returns:
        The bits of the first format in the name, or None when there is none.
    """
    match = BITS_RE.search(quant)
    return int(match.group(1)) if match else None


def known_packs(repo: str) -> tuple[str, str] | None:
    """Find the Basalt repository of a model.

    Args:
        repo: The model id, e.g. ``unsloth/Qwen4-35B-A3B-GGUF``. A changed model (a fine-tune) has
            another name, so it is not found.

    Returns:
        The repository, and how the names of the model's files start; None when there is none.
    """
    return KNOWN.get(model_name(repo))


def model_name(repo: str) -> str:
    """Return the name of a model without its organisation and its format.

    Args:
        repo: The model id, e.g. ``unsloth/Qwen4-35B-A3B-GGUF``.

    Returns:
        For example ``qwen4-35b-a3b``.
    """
    return FORMAT_RE.sub("", repo.rpartition("/")[2].lower())


def read_pack(read: Callable[[int, int], bytes], seqs: int = gguf.SWA_SEQS) -> Pack | None:
    """Read the sizes and the shape of a pack from its header.

    Args:
        read: Returns ``size`` bytes at ``offset`` of the (first) file.
        seqs: Requests served at the same time.

    Returns:
        The facts, or None when the file is not a pack or its metadata can't be read.
    """
    header = read(0, HEADER_BYTES)
    if len(header) < HEADER_BYTES or not header.startswith(MAGIC):
        return None
    count = struct.unpack_from("<I", header, 12)[0]
    if count > (HEADER_BYTES - 64) // ENTRY.size:
        return None
    sections = {}
    for index in range(count):
        name, offset, size, _, part = ENTRY.unpack_from(header, 64 + index * ENTRY.size)
        sections[name.rstrip(b"\0").decode(errors="replace")] = (offset, size, part)
    offset, size, part = sections.get("meta", (0, 0, 0))
    if part or not 0 < size <= META_LIMIT:
        return None
    try:
        meta = json.loads(read(offset, size))
        metadata = meta["gguf_kv"]
        lazy = sum(
            int(tensor["bytes"])
            for tensor in meta["tensors"].values()
            if int(tensor["bytes"]) > gguf.LAZY_BYTES
        )
    except ValueError, KeyError, TypeError, AttributeError:
        return None
    return Pack(
        architecture=str(metadata.get("general.architecture", "")),
        shape=gguf.shape_from_metadata(metadata, seqs),
        weights=sum(
            size for name, (_, size, _) in sections.items() if not name.startswith(UNUSED_PREFIXES)
        ),
        experts=sections.get("experts", (0, 0, 0))[1],
        lazy=lazy,
    )


def read_file(path: str, seqs: int = gguf.SWA_SEQS) -> Pack | None:
    """Read the facts of a pack on this server.

    Args:
        path: The file (the first part of a large pack).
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


def config(model_file: str, repo: str, context: int, users: int, port: int, slots: bool) -> str:
    """Return Basalt's settings file for a session.

    Args:
        model_file: The pack (its first part).
        repo: The model id, which clients use as the model name.
        context: Tokens per session.
        users: Requests at the same time.
        port: The port to listen on.
        slots: False for a model that runs one request at a time.

    Returns:
        JSON.
    """
    model: dict[str, Any] = {
        "model": f"{MODEL_MOUNT}/{PurePosixPath(model_file).name}",
        "alias": repo,
        "gpu": 0,  # the only one the container sees
        "max-context": context,
    }
    if slots:
        model["max-running"] = users
    return json.dumps({"version": 2, "models": [model], "server": {"port": port}})


def spec(
    image: str,
    model_dir: str,
    files: tuple[str, ...],
    gpu_index: int,
    settings: str,
    api_key: str,
    port: int,
    tz: str,
) -> dict[str, Any]:
    """Build the part of the ``containers.run`` arguments that is special for Basalt.

    Args:
        image: The Basalt image.
        model_dir: The model's folder on the host.
        files: The pack, or every part of a large one.
        gpu_index: The GPU.
        settings: Basalt's settings file (``config``).
        api_key: The key clients must send.
        port: The port to listen on.
        tz: Time zone.

    Returns:
        Keyword arguments for ``client.containers.run``.
    """
    health = (
        "import urllib.request; "
        f"urllib.request.urlopen('http://127.0.0.1:{port}/health', timeout=4)"
    )
    return {
        "image": image,
        "entrypoint": ["sh", "-c", START],
        "environment": {"OW_CONFIG": settings, "OW_API_KEY": api_key, "TZ": tz},
        "volumes": {
            f"{model_dir}/{name}": {
                "bind": f"{MODEL_MOUNT}/{PurePosixPath(name).name}",
                "mode": "ro",
            }
            for name in files
        }
        | {DATA_VOLUME: {"bind": "/data", "mode": "rw"}},
        "device_requests": [DeviceRequest(device_ids=[str(gpu_index)], capabilities=[["gpu"]])],
        "cap_drop": ["ALL"],
        "healthcheck": {
            # 503 while the model loads (--health-loading), which urlopen raises as an error.
            "test": ["CMD", "python3", "-c", health],
            "interval": 10 * 10**9,
            "timeout": 5 * 10**9,
            "start_period": 30 * 60 * 10**9,
            "start_interval": 5 * 10**9,
            "retries": 3,
        },
    }


def build_context(archive: bytes) -> io.BytesIO:
    """Turn a release's source archive into a Docker build context.

    GitHub puts everything in one folder (``basalt-0.9.0/``); Docker needs the Dockerfile at the
    top.

    Args:
        archive: The ``.tar.gz`` of the release.

    Returns:
        The context, an uncompressed tar file.
    """
    context = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as source,
        tarfile.open(fileobj=context, mode="w") as target,
    ):
        for member in source:
            _, _, member.name = member.name.partition("/")
            if not member.name:
                continue
            target.addfile(member, source.extractfile(member) if member.isfile() else None)
    context.seek(0)
    return context
