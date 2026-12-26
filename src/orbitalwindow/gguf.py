# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""GGUF files (llama.cpp's model format): which files make up a model, and its attention shape.

A GGUF repository on Hugging Face usually holds one file per quantisation (``Q4_K_M``, ``Q8_0``,
…); large ones are split into ``…-00001-of-00003.gguf`` parts, sometimes in a folder per
quantisation. The fit check needs the KV cache per token, which is in the metadata at the start
of the (first) file: the reader parses only that part, so a few MB fetched from the Hub suffice.
"""

import re
import struct
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from .fit import Shape

MAGIC = b"GGUF"
SPLIT_RE = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$")
# Vision projectors, importance matrices and multi-token-prediction drafts (MTP) are helper files,
# not models of their own.
SKIP_RE = re.compile(r"(^|/)(mmproj|imatrix|mtp)[^/]*$|(^|/)mtp/", re.IGNORECASE)
QUANT_RE = re.compile(r"(?:^|[-_.])((?:I?Q\d[A-Z0-9_]*)|BF16|F16|F32)(?:[-_.]|$)", re.IGNORECASE)
PREFERRED = "Q4_K_M"  # the usual balance of size and quality
KV_BYTES = 2  # llama.cpp keeps the KV cache in float16 by default
# llama.cpp's sliding-window cache: one window per request slot (the "sessions at the same time"
# setting) plus a batch (n_ubatch), rounded up to 256 cells. gpt-oss-20b: 128 × 4 + 512 = 1,024
# cells.
SWA_SEQS = 4  # the slots when none are given
# The state of a linear-attention (recurrent) layer, one copy per slot. llama.cpp keeps it in
# float32 (llama_hparams::n_embd_r and n_embd_s, the Mamba case).
STATE_BYTES = 4
SWA_BATCH = 512
# llama.cpp's built-in sliding-window periods for files without sliding_window_pattern.
SWA_PATTERNS = {"gpt-oss": 2, "gemma2": 2, "gemma3": 6, "cohere2": 4}
# Block-sparse attention keeps an index key next to the keys and values of each token. Rows per
# architecture in llama.cpp: Qwen4 stores the key of the token and the pooled key of its block.
INDEXER_ROWS = {"qwen4exp": 2}
DEFAULT_ALIGNMENT = 32  # of the tensor data, unless general.alignment says otherwise
# The routed experts of a MoE model: --fit (or --n-cpu-moe) can keep them in host memory. The
# shared expert (``_shexp``) is used for every token and stays on the GPU.
EXPERTS_RE = re.compile(r"\.ffn_(?:gate|up|down|gate_up)_exps\.")
# The layers that guess the next tokens (MTP). llama.cpp can draft with them; the metadata alone
# does not say if a file has them, because some quants leave them out (#141).
MTP_RE = re.compile(r"\.nextn\.")
# llama.cpp's --lazy-mode auto reads tensors larger than this from disk when it needs their rows
# (the n-gram table of Qwen4), so they use neither GPU nor host memory of their own.
LAZY_BYTES = 4 << 30
# Metadata value types: struct format and size of the fixed-size ones.
SCALARS = {
    0: ("<B", 1),
    1: ("<b", 1),
    2: ("<H", 2),
    3: ("<h", 2),
    4: ("<I", 4),
    5: ("<i", 4),
    6: ("<f", 4),
    7: ("<?", 1),
    10: ("<Q", 8),
    11: ("<q", 8),
    12: ("<d", 8),
}
STRING, ARRAY = 8, 9


class GgufError(Exception):
    """The data is not a GGUF file, or it ends before the needed metadata."""


@dataclass(frozen=True)
class GgufModel:
    name: str  # the file to load: the only file, or the first part of a split model
    quant: str  # e.g. Q4_K_M; empty when the name doesn't say
    files: tuple[str, ...]  # every file of the model
    bytes: int
    sizes: tuple[int, ...] = ()  # bytes of each file, in the order of ``files``

    @property
    def parts(self) -> list[tuple[str, int]]:
        """(path, bytes) of each file of the model."""
        return list(zip(self.files, self.sizes, strict=True))


def group_files(files: list[tuple[str, int]]) -> list[GgufModel]:
    """Group a repository's GGUF files into models (one per quantisation).

    Args:
        files: (path, bytes) of the repository's files.

    Returns:
        The models, smallest first; helper files (vision projectors) are left out.
    """
    groups: dict[str, list[tuple[str, int]]] = {}
    for path, size in files:
        if not path.endswith(".gguf") or SKIP_RE.search(path):
            continue
        groups.setdefault(SPLIT_RE.sub(".gguf", path), []).append((path, size))
    models = []
    for key, parts in groups.items():
        parts.sort()
        match = QUANT_RE.search(PurePosixPath(key).stem.split(".")[-1]) or QUANT_RE.search(key)
        models.append(
            GgufModel(
                name=parts[0][0],
                quant=match.group(1).upper() if match else "",
                files=tuple(path for path, _ in parts),
                bytes=sum(size for _, size in parts),
                sizes=tuple(size for _, size in parts),
            )
        )
    return sorted(models, key=lambda model: (model.bytes, model.name))


def preferred(models: list[GgufModel]) -> GgufModel | None:
    """Pick the model to offer first: ``PREFERRED`` if there is one, else the smallest over 4 bits.

    Args:
        models: The repository's models, from ``group_files``.

    Returns:
        The model, or None for an empty list.
    """
    for model in models:
        if model.quant == PREFERRED:
            return model
    return next((m for m in models if not m.quant.startswith(("Q2", "Q3", "IQ"))), None) or (
        models[0] if models else None
    )


class _Reader:
    """Reads values from a buffer that ``more`` can extend (for example by an HTTP range)."""

    def __init__(self, data: bytes, more: Callable[[int], bytes] | None) -> None:
        """Create the reader.

        Args:
            data: The bytes at the start of the file.
            more: Returns the bytes from a given offset on (b"" at the end), or None.
        """
        self.data = data
        self.pos = 0
        self._more = more

    def take(self, size: int) -> bytes:
        """Return the next bytes, fetching more if needed.

        Args:
            size: How many bytes.

        Returns:
            The bytes.

        Raises:
            GgufError: If the data ends first.
        """
        while self.pos + size > len(self.data):
            extra = self._more(len(self.data)) if self._more else b""
            if not extra:
                raise GgufError("the file ends inside its metadata")
            self.data += extra
        chunk = self.data[self.pos : self.pos + size]
        self.pos += size
        return chunk

    def unpack(self, fmt: str, size: int) -> Any:
        """Read one fixed-size value.

        Args:
            fmt: ``struct`` format.
            size: Its size in bytes.

        Returns:
            The value.
        """
        return struct.unpack(fmt, self.take(size))[0]

    def string(self) -> str:
        """Read a length-prefixed string.

        Returns:
            The string.
        """
        return self.take(self.unpack("<Q", 8)).decode("utf-8", errors="replace")

    def value(self, kind: int, keep: bool) -> Any:
        """Read (or skip) one metadata value.

        Args:
            kind: The value type.
            keep: False to skip it (arrays of the tokenizer are large).

        Returns:
            The value, or None when skipped.

        Raises:
            GgufError: For an unknown value type.
        """
        if kind in SCALARS:
            return self.unpack(*SCALARS[kind])
        if kind == STRING:
            return self.string()
        if kind == ARRAY:
            item, count = self.unpack("<I", 4), self.unpack("<Q", 8)
            if item in SCALARS and not keep:
                self.take(SCALARS[item][1] * count)
                return None
            values = [self.value(item, keep) for _ in range(count)]
            return values if keep else None
        raise GgufError(f"unknown metadata type {kind}")


def read_metadata(
    data: bytes,
    more: Callable[[int], bytes] | None = None,
    wanted: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Parse the metadata at the start of a GGUF file.

    Args:
        data: The first bytes of the file.
        more: Returns further bytes from an offset (b"" at the end); None if ``data`` is all.
        wanted: Tells which keys to keep; None keeps all but the ``tokenizer.`` arrays.

    Returns:
        The kept metadata by key.

    Raises:
        GgufError: If it is not a GGUF file or the data ends early.
    """
    return _read_header(_Reader(data, more), wanted)[1]


def _read_header(
    reader: _Reader, wanted: Callable[[str], bool] | None = None
) -> tuple[int, dict[str, Any]]:
    """Parse the header and the metadata.

    Args:
        reader: A reader at the start of the file.
        wanted: Tells which keys to keep; None keeps all but the ``tokenizer.`` arrays.

    Returns:
        The number of tensors and the kept metadata by key.

    Raises:
        GgufError: If it is not a GGUF file or the data ends early.
    """
    if reader.take(4) != MAGIC:
        raise GgufError("not a GGUF file")
    version = reader.unpack("<I", 4)
    if version < 2:
        raise GgufError(f"GGUF version {version} is too old")
    tensors = reader.unpack("<Q", 8)
    count = reader.unpack("<Q", 8)
    metadata: dict[str, Any] = {}
    for _ in range(count):
        key = reader.string()
        kind = reader.unpack("<I", 4)
        keep = wanted(key) if wanted else not key.startswith("tokenizer.")
        value = reader.value(kind, keep)
        if keep:
            metadata[key] = value
    return tensors, metadata


def read_tensors(data: bytes, more: Callable[[int], bytes] | None, size: int) -> dict[str, int]:
    """Read the size of each tensor in one GGUF file (or one part of a split model).

    The sizes come from the offsets: each tensor ends where the next one starts, the last one at
    the end of the file. This needs no table of the quantisation types.

    Args:
        data: The first bytes of the file.
        more: Returns further bytes from an offset (b"" at the end); None if ``data`` is all.
        size: The size of the file in bytes.

    Returns:
        Bytes by tensor name.

    Raises:
        GgufError: If it is not a GGUF file, or the data ends early.
    """
    reader = _Reader(data, more)
    count, metadata = _read_header(reader, lambda key: key == "general.alignment")
    offsets = []
    for _ in range(count):
        name = reader.string()
        dims = reader.unpack("<I", 4)
        reader.take(8 * dims + 4)  # the dimensions and the type
        offsets.append((reader.unpack("<Q", 8), name))
    if not offsets:
        return {}
    alignment = metadata.get("general.alignment") or DEFAULT_ALIGNMENT
    start = -(-reader.pos // alignment) * alignment  # the tensor data starts aligned
    offsets.sort()
    ends = [offset for offset, _ in offsets[1:]] + [size - start]
    return {name: end - offset for (offset, name), end in zip(offsets, ends, strict=True)}


@dataclass(frozen=True)
class Layout:
    experts: int  # bytes of routed experts, which can stay in host memory
    lazy: int  # bytes that llama.cpp reads from disk when needed
    mtp: bool = False  # the files have the layers for drafting (MTP)


def layout(sizes: dict[str, int]) -> Layout:
    """Sort a model's tensors by where llama.cpp keeps them.

    Args:
        sizes: Bytes by tensor name, of all the files of the model.

    Returns:
        The bytes of the routed experts and of the tensors read from disk, and whether there are
        MTP layers.
    """
    lazy = sum(size for size in sizes.values() if size > LAZY_BYTES)
    experts = sum(
        size for name, size in sizes.items() if size <= LAZY_BYTES and EXPERTS_RE.search(name)
    )
    return Layout(experts, lazy, any(MTP_RE.search(name) for name in sizes))


def shape_from_metadata(metadata: dict[str, Any], seqs: int = SWA_SEQS) -> Shape | None:
    """Read the attention shape that the KV cache size depends on, layer by layer.

    Full-attention layers cache every token of the context. Sliding-window layers keep only
    one window per slot and a batch, as llama.cpp sizes that cache. Linear-attention layers of
    hybrid models (Qwen3.5, Qwen4) keep a state of a fixed size for each slot, which does not
    grow with the context. Layers that reuse another layer's cache keep nothing. Qwen4's full
    layers also cache the keys of their index (``INDEXER_ROWS``).

    Args:
        metadata: The file's metadata.
        seqs: Requests served at the same time (llama.cpp ``--parallel``).

    Returns:
        The shape, or None if the metadata lacks the needed keys.
    """
    arch = metadata.get("general.architecture")

    def key(name: str, default: Any = None) -> Any:
        """Return an architecture key of the metadata.

        Args:
            name: The key without the architecture, e.g. ``attention.key_length``.
            default: Returned when the key is missing.

        Returns:
            The value.
        """
        return metadata.get(f"{arch}.{name}", default)

    try:
        count = int(key("block_count"))
        heads = key("attention.head_count")
        if isinstance(heads, list):
            heads = max(int(value) for value in heads)
        kv_heads = key("attention.head_count_kv", heads)
        k_full = int(key("attention.key_length") or int(key("embedding_length")) // int(heads))
        v_full = int(key("attention.value_length") or k_full)
        k_swa = int(key("attention.key_length_swa") or k_full)
        v_swa = int(key("attention.value_length_swa") or v_full)
        window = int(key("attention.sliding_window") or 0)
        pattern = key("attention.sliding_window_pattern", SWA_PATTERNS.get(arch))
        interval = int(key("full_attention_interval") or 0)
        shared = int(key("attention.shared_kv_layers") or 0)
        nextn = int(key("nextn_predict_layers") or 0)  # MTP layers: no recurrent state
        conv = int(key("ssm.conv_kernel") or 0)
        inner = int(key("ssm.inner_size") or 0)
        state = int(key("ssm.state_size") or 0)
        groups = int(key("ssm.group_count") or 0)
        context = key("context_length")
        index_bytes = (
            int(key("attention.indexer.key_length") or 0) * INDEXER_ROWS.get(arch, 0) * KV_BYTES
        )
    except KeyError, TypeError, ValueError, ZeroDivisionError:
        return None
    full_layers = full_bytes = swa_bytes = linear_layers = 0
    full_heads = 0
    for layer in range(count - shared):
        if interval > 1 and (layer + 1) % interval:
            linear_layers += layer < count - nextn
            continue  # linear attention (hybrid models)
        if isinstance(kv_heads, list):
            layer_heads = int(kv_heads[layer]) if layer < len(kv_heads) else 0
        else:
            layer_heads = int(kv_heads)
        if not layer_heads:
            continue
        if window and _is_sliding(pattern, layer):
            swa_bytes += layer_heads * (k_swa + v_swa) * KV_BYTES
        else:
            full_layers += 1
            full_heads = max(full_heads, layer_heads)
            full_bytes += layer_heads * (k_full + v_full) * KV_BYTES + index_bytes
    cells = -(-(window * seqs + SWA_BATCH) // 256) * 256 if swa_bytes else 0
    # llama.cpp's conv state and SSM state of one layer (the Mamba case of n_embd_r and n_embd_s).
    per_layer = (max(conv - 1, 0) * (inner + 2 * groups * state) + state * inner) * STATE_BYTES
    return Shape(
        layers=full_layers,
        kv_heads=full_heads,
        head_dim=k_full,
        kv_bytes=KV_BYTES,
        max_context=int(context) if context else None,
        full_bytes=full_bytes,
        swa_bytes=swa_bytes,
        swa_tokens=cells,
        state_bytes=linear_layers * per_layer * seqs,
    )


def _is_sliding(pattern: Any, layer: int) -> bool:
    """Tell whether a layer uses the sliding window, as llama.cpp decides it.

    Args:
        pattern: ``sliding_window_pattern`` from the file (one bool per layer), or the period
            ``n`` of llama.cpp's built-in pattern (layer ``i`` slides when ``i % n < n - 1``), or
            None (every layer slides, as in Mistral 7B).
        layer: The layer number.

    Returns:
        True for a sliding-window layer.
    """
    if isinstance(pattern, list):
        return bool(pattern[layer]) if layer < len(pattern) else False
    if pattern:
        return layer % int(pattern) < int(pattern) - 1
    return True


def shape_of_file(path: str, seqs: int = SWA_SEQS) -> Shape | None:
    """Read the shape of a local GGUF file.

    Args:
        path: The file (the first part of a split model).
        seqs: Requests served at the same time.

    Returns:
        The shape, or None if the file can't be read or lacks the keys.
    """
    try:
        with open(path, "rb") as file:
            return shape_from_metadata(
                read_metadata(file.read(4 << 20), lambda offset: _read_at(file, offset)), seqs
            )
    except OSError, GgufError:
        return None


def layout_of_files(paths: list[str]) -> Layout | None:
    """Read the layout of a local model.

    Args:
        paths: All its files (the parts of a split model).

    Returns:
        The layout, or None if a file can't be read.
    """
    sizes: dict[str, int] = {}
    try:
        for path in paths:
            with open(path, "rb") as file:
                size = file.seek(0, 2)
                file.seek(0)
                sizes |= read_tensors(
                    file.read(4 << 20), lambda offset, f=file: _read_at(f, offset), size
                )
    except OSError, GgufError:
        return None
    return layout(sizes)


def _read_at(file: Any, offset: int) -> bytes:
    """Read the next 4 MB of an open file.

    Args:
        file: The open file.
        offset: Where to read from.

    Returns:
        The bytes (b"" at the end).
    """
    file.seek(offset)
    return file.read(4 << 20)
