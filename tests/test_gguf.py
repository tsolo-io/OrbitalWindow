# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

import struct

import pytest

from orbitalwindow import gguf

# The metadata of Qwen/Qwen3-8B-GGUF Q4_K_M that the fit check needs (October 2026).
QWEN3_8B = {
    "general.architecture": "qwen3",
    "qwen3.block_count": 36,
    "qwen3.context_length": 40960,
    "qwen3.embedding_length": 4096,
    "qwen3.attention.head_count": 32,
    "qwen3.attention.head_count_kv": 8,
    "qwen3.attention.key_length": 128,
}


def encode(value) -> bytes:
    """Encode one metadata value with its type.

    Args:
        value: A str, int, or list of str or int.

    Returns:
        The type and the value as GGUF stores them.
    """
    if isinstance(value, str):
        raw = value.encode()
        return struct.pack("<IQ", 8, len(raw)) + raw
    if isinstance(value, int):
        return struct.pack("<II", 4, value)
    if all(isinstance(item, str) for item in value):
        items = b"".join(struct.pack("<Q", len(item)) + item.encode() for item in value)
        return struct.pack("<IIQ", 9, 8, len(value)) + items
    return struct.pack("<IIQ", 9, 4, len(value)) + b"".join(struct.pack("<I", v) for v in value)


def file_bytes(metadata: dict) -> bytes:
    """Build the start of a GGUF file (header and metadata, no tensors).

    Args:
        metadata: Values by key, in file order.

    Returns:
        The bytes.
    """
    out = b"GGUF" + struct.pack("<IQQ", 3, 0, len(metadata))
    for key, value in metadata.items():
        out += struct.pack("<Q", len(key)) + key.encode() + encode(value)
    return out


def test_shape_of_qwen3_8b_matches_its_config():
    """The GGUF metadata gives the same shape as the model's config.json."""
    shape = gguf.shape_from_metadata(gguf.read_metadata(file_bytes(QWEN3_8B)))
    assert shape.kv_per_token == 2 * 36 * 8 * 128 * 2
    assert shape.max_context == 40960


def test_metadata_is_read_in_parts_and_tokenizer_arrays_skipped():
    """A large tokenizer array is skipped; the reader asks for more bytes as it goes."""
    data = file_bytes(
        {"general.architecture": "qwen3", "tokenizer.ggml.tokens": ["tok"] * 5000} | QWEN3_8B
    )
    asked = []

    def more(offset):
        """Return the next 100 bytes of the file.

        Args:
            offset: Where to start.

        Returns:
            The bytes.
        """
        asked.append(offset)
        return data[offset : offset + 100]

    metadata = gguf.read_metadata(data[:100], more)
    assert "tokenizer.ggml.tokens" not in metadata
    assert metadata["qwen3.block_count"] == 36 and len(asked) > 100


def test_per_layer_kv_heads_count_only_layers_with_a_cache():
    """Models that list KV heads per layer have a cache only in the layers with heads."""
    metadata = QWEN3_8B | {"qwen3.attention.head_count_kv": [8, 0, 8, 0]}
    shape = gguf.shape_from_metadata(metadata)
    assert (shape.layers, shape.kv_heads) == (2, 8)


def test_hybrid_models_count_only_full_attention_layers():
    """Qwen3.5-9B: full attention in every 4th of 32 layers, so 8 layers have a KV cache."""
    metadata = {
        "general.architecture": "qwen35",
        "qwen35.block_count": 32,
        "qwen35.context_length": 262144,
        "qwen35.embedding_length": 4096,
        "qwen35.attention.head_count": 16,
        "qwen35.attention.head_count_kv": 4,
        "qwen35.attention.key_length": 256,
        "qwen35.full_attention_interval": 4,
    }
    shape = gguf.shape_from_metadata(metadata)
    assert shape.layers == 8 and shape.kv_per_token == 2 * 8 * 4 * 256 * 2


def test_qwen4_counts_the_index_of_its_sparse_attention():
    """Qwen4-35B-A3B: 10 of 41 layers have a KV cache, and each also caches 2 index keys."""
    metadata = {
        "general.architecture": "qwen4exp",
        "qwen4exp.block_count": 41,  # 40 layers and the prediction layer
        "qwen4exp.context_length": 1048576,
        "qwen4exp.embedding_length": 2048,
        "qwen4exp.attention.head_count": 16,
        "qwen4exp.attention.head_count_kv": 2,
        "qwen4exp.attention.key_length": 256,
        "qwen4exp.attention.value_length": 256,
        "qwen4exp.full_attention_interval": 4,
        "qwen4exp.attention.indexer.head_count": 4,
        "qwen4exp.attention.indexer.key_length": 128,
    }
    shape = gguf.shape_from_metadata(metadata)
    assert shape.layers == 10
    assert shape.kv_per_token == 10 * (2 * (256 + 256) + 2 * 128) * 2


def test_errors():
    """Other files and cut-off metadata raise GgufError; missing keys give no shape."""
    with pytest.raises(gguf.GgufError, match="not a GGUF"):
        gguf.read_metadata(b"PK\x03\x04" + bytes(20))
    with pytest.raises(gguf.GgufError, match="ends"):
        gguf.read_metadata(file_bytes(QWEN3_8B)[:60])
    assert gguf.shape_from_metadata({"general.architecture": "qwen3"}) is None


def test_files_are_grouped_by_quantisation():
    """Split parts form one model; vision projectors are left out; Q4_K_M is preferred."""
    files = [
        ("Q8_0/Big-Q8_0-00002-of-00002.gguf", 4),
        ("Q8_0/Big-Q8_0-00001-of-00002.gguf", 5),
        ("Big-Q4_K_M.gguf", 6),
        ("Big-Q2_K.gguf", 3),
        ("mmproj-F16.gguf", 1),
        ("MTP/mtp-Big-F16.gguf", 2),
        ("mtp-Big.gguf", 2),
        ("README.md", 1),
    ]
    models = gguf.group_files(files)
    assert [(m.quant, m.name, m.bytes) for m in models] == [
        ("Q2_K", "Big-Q2_K.gguf", 3),
        ("Q4_K_M", "Big-Q4_K_M.gguf", 6),
        ("Q8_0", "Q8_0/Big-Q8_0-00001-of-00002.gguf", 9),
    ]
    assert models[2].files == (
        "Q8_0/Big-Q8_0-00001-of-00002.gguf",
        "Q8_0/Big-Q8_0-00002-of-00002.gguf",
    )
    assert models[2].parts == [
        ("Q8_0/Big-Q8_0-00001-of-00002.gguf", 5),
        ("Q8_0/Big-Q8_0-00002-of-00002.gguf", 4),
    ]
    assert gguf.preferred(models).quant == "Q4_K_M"
    assert gguf.preferred([models[0], models[2]]).quant == "Q8_0"  # skips 2- and 3-bit


def test_shape_of_a_local_file(tmp_path):
    """A downloaded file's shape is read from disk; a broken file gives None."""
    good = tmp_path / "m.gguf"
    good.write_bytes(file_bytes(QWEN3_8B) + bytes(1000))
    assert gguf.shape_of_file(str(good)).layers == 36
    bad = tmp_path / "bad.gguf"
    bad.write_bytes(b"GGUF")
    assert gguf.shape_of_file(str(bad)) is None


# The metadata of unsloth/gpt-oss-20b-GGUF Q4_K_M (October 2026): a 128-token window in every
# other layer, set by llama.cpp's built-in pattern (the file has no sliding_window_pattern).
GPT_OSS_20B = {
    "general.architecture": "gpt-oss",
    "gpt-oss.block_count": 24,
    "gpt-oss.context_length": 131072,
    "gpt-oss.embedding_length": 2880,
    "gpt-oss.attention.head_count": 64,
    "gpt-oss.attention.head_count_kv": 8,
    "gpt-oss.attention.key_length": 64,
    "gpt-oss.attention.value_length": 64,
    "gpt-oss.attention.sliding_window": 128,
}


def test_gpt_oss_matches_llama_cpp():
    """llama.cpp at 131,072 tokens: 3,072 MiB for 12 full layers, 24 MiB (1,024 cells) for SWA."""
    shape = gguf.shape_from_metadata(GPT_OSS_20B)
    assert (shape.layers, shape.swa_tokens) == (12, 1024)
    assert shape.kv_per_token * 131072 == 3072 * 2**20
    assert shape.swa_bytes * shape.swa_tokens == 24 * 2**20
    assert shape.kv_cache(131072) == 3096 * 2**20
    assert shape.kv_cache(100) == (shape.kv_per_token + shape.swa_bytes) * 100  # inside the window


def test_gemma_4_pattern_and_layer_sizes():
    """Gemma 4: the file lists sliding layers; full and sliding layers differ in heads and size."""
    pattern = ([True] * 5 + [False]) * 8
    metadata = {
        "general.architecture": "gemma4",
        "gemma4.block_count": 48,
        "gemma4.context_length": 262144,
        "gemma4.embedding_length": 3840,
        "gemma4.attention.head_count": 16,
        "gemma4.attention.head_count_kv": [1 if not s else 8 for s in pattern],
        "gemma4.attention.key_length": 512,
        "gemma4.attention.value_length": 512,
        "gemma4.attention.key_length_swa": 256,
        "gemma4.attention.value_length_swa": 256,
        "gemma4.attention.sliding_window": 1024,
        "gemma4.attention.sliding_window_pattern": pattern,
        "gemma4.attention.shared_kv_layers": 0,
    }
    shape = gguf.shape_from_metadata(metadata)
    assert shape.layers == 8 and shape.kv_per_token == 8 * 1 * (512 + 512) * 2
    assert shape.swa_bytes == 40 * 8 * (256 + 256) * 2 and shape.swa_tokens == 1024 * 4 + 512


def test_without_a_window_every_layer_is_full():
    """Models without sliding_window keep the plain formula (Qwen3-8B)."""
    shape = gguf.shape_from_metadata(QWEN3_8B)
    assert (shape.layers, shape.swa_bytes, shape.swa_tokens) == (36, 0, 0)


def file_with_tensors(
    tensors: dict[str, int], alignment: int | None = None, extra: dict | None = None
) -> bytes:
    """Build a whole GGUF file with tensors of the given sizes (zeros, in the order given).

    Args:
        tensors: Bytes by tensor name.
        alignment: ``general.alignment``, or None for the default (32).
        extra: More metadata.

    Returns:
        The bytes.
    """
    metadata = ({"general.alignment": alignment} if alignment else {}) | (extra or {})
    align = alignment or gguf.DEFAULT_ALIGNMENT
    head = b"GGUF" + struct.pack("<IQQ", 3, len(tensors), len(metadata))
    for key, value in metadata.items():
        head += struct.pack("<Q", len(key)) + key.encode() + encode(value)
    offset, data = 0, b""
    for name, size in tensors.items():
        info = struct.pack("<IQIQ", 1, size, 0, offset)  # 1 dimension, its size, type, offset
        head += struct.pack("<Q", len(name)) + name.encode() + info
        padded = -(-size // align) * align
        data += bytes(padded)
        offset += padded
    head += bytes(-len(head) % align)
    return head + data


@pytest.mark.parametrize("alignment", [None, 64])
def test_tensor_sizes_come_from_the_offsets(alignment):
    """Each tensor ends where the next starts (with padding); the last at the end of the file."""
    tensors = {"token_embd.weight": 1000, "blk.0.ffn_up_exps.weight": 640, "output.weight": 96}
    data = file_with_tensors(tensors, alignment)
    sizes = gguf.read_tensors(data[:40], lambda offset: data[offset : offset + 40], len(data))
    pad = alignment or gguf.DEFAULT_ALIGNMENT
    assert sizes == {name: -(-size // pad) * pad for name, size in tensors.items()}
    assert gguf.read_tensors(file_bytes(QWEN3_8B), None, 100) == {}  # no tensors


def test_layout_of_qwen4_q4_k_m():
    """The sizes of unsloth/Qwen4-35B-A3B-GGUF UD-Q4_K_M (December 2026): routed experts, the
    shared expert, and the n-gram table in the second file, which llama.cpp reads from disk."""
    sizes = {
        "blk.0.ffn_gate_exps.weight": 220200960,
        "blk.0.ffn_up_exps.weight": 220200960,
        "blk.0.ffn_down_exps.weight": 220200960,
        "blk.0.ffn_gate_inp_shexp.weight": 4096,
        "blk.0.ffn_down_shexp.weight": 1376256,
        "output.weight": 540344320,
        "per_layer_token_embd.weight": 11520258048,
    }
    assert gguf.layout(sizes) == gguf.Layout(3 * 220200960, 11520258048)
    # The MTP layer of the same file (#141).
    assert gguf.layout(sizes | {"blk.40.nextn.eh_proj.weight": 4096}).mtp


def test_layout_of_local_split_files(tmp_path):
    """Both parts of a split model count; an unreadable file gives no layout."""
    first, second = tmp_path / "m-00001-of-00002.gguf", tmp_path / "m-00002-of-00002.gguf"
    first.write_bytes(file_with_tensors({"blk.0.ffn_down_exps.weight": 64, "output.weight": 32}))
    second.write_bytes(file_with_tensors({"blk.1.ffn_up_exps.weight": 128}))
    assert gguf.layout_of_files([str(first), str(second)]) == gguf.Layout(192, 0)
    assert gguf.layout_of_files([str(first), str(tmp_path / "missing.gguf")]) is None


# Qwen4-35B-A3B (UD-Q6_K, read from the file on amdai): 40 layers and one MTP layer; every
# fourth layer has full attention, the others are linear attention (a recurrent state).
QWEN4_35B = {
    "general.architecture": "qwen4exp",
    "qwen4exp.block_count": 41,
    "qwen4exp.context_length": 1048576,
    "qwen4exp.embedding_length": 2048,
    "qwen4exp.attention.head_count": 16,
    "qwen4exp.attention.head_count_kv": 2,
    "qwen4exp.attention.key_length": 256,
    "qwen4exp.attention.value_length": 256,
    "qwen4exp.attention.indexer.key_length": 128,
    "qwen4exp.full_attention_interval": 4,
    "qwen4exp.nextn_predict_layers": 1,
    "qwen4exp.ssm.conv_kernel": 4,
    "qwen4exp.ssm.state_size": 128,
    "qwen4exp.ssm.group_count": 16,
    "qwen4exp.ssm.inner_size": 4096,
}


def test_linear_attention_state_per_request():
    """Hybrid models keep a fixed state per request in their linear-attention layers (#98).

    llama.cpp's Mamba sizes, in float32: conv (4 - 1) × (4096 + 2 × 16 × 128) and SSM
    128 × 4096 values per layer, 30 linear layers (the MTP layer has none).
    """
    per_request = 30 * (3 * (4096 + 2 * 16 * 128) + 128 * 4096) * 4
    assert per_request == 65_863_680  # about 63 MiB
    four = gguf.shape_from_metadata(QWEN4_35B)
    twenty = gguf.shape_from_metadata(QWEN4_35B, seqs=20)
    assert four.layers == 10 and four.state_bytes == 4 * per_request
    assert twenty.state_bytes == 20 * per_request  # about 1.2 GiB
    assert twenty.kv_cache(1000) - four.kv_cache(1000) == 16 * per_request
    assert gguf.shape_from_metadata(QWEN3_8B, seqs=20).state_bytes == 0  # no linear layers


def test_sliding_windows_per_request():
    """Each request keeps its own sliding window (gpt-oss-20b: 128-token windows)."""
    assert gguf.shape_from_metadata(GPT_OSS_20B, seqs=10).swa_tokens == 1792  # 128 × 10 + 512
