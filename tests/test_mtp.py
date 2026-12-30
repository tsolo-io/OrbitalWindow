# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Drafting with MTP layers in vLLM (#141)."""

import json

import httpx2
import pytest

from orbitalwindow import mtp
from orbitalwindow.models import HubClient, RepoInfo

QWEN = ["model.layers.0.mlp.up_proj.weight", "mtp.fc.weight", "mtp.layers.0.mlp.up_proj.weight"]
PLAIN = ["model.layers.0.mlp.up_proj.weight", "lm_head.weight"]


def safetensors(names: list[str]) -> bytes:
    """Return a safetensors file with empty tensors."""
    tensor = {"dtype": "F16", "shape": [0], "data_offsets": [0, 0]}
    header = json.dumps({"__metadata__": {"format": "pt"}} | dict.fromkeys(names, tensor)).encode()
    return len(header).to_bytes(8, "little") + header


@pytest.mark.parametrize(
    ("vendor", "family", "names", "can"),
    [
        ("nvidia", "qwen3_5", QWEN, True),
        ("nvidia", "deepseek_v3", ["model.layers.61.eh_proj.weight"], True),
        ("nvidia", "qwen3_5", PLAIN, False),  # a quantized version without the layers
        ("nvidia", "qwen3", QWEN, False),  # vLLM has no drafting for this family
        ("intel", "qwen3_5", QWEN, False),
    ],
)
def test_vllm_can_draft(vendor, family, names, can):
    """The GPU, the family and the weights must all allow it."""
    assert mtp.vllm_can_draft(vendor, {"model_type": family}, lambda: names) is can


def test_a_model_without_a_config_cannot_draft():
    """The weights are not read when the family is not known."""
    assert not mtp.vllm_can_draft("nvidia", None, lambda: pytest.fail("read the weights"))


def test_folder_tensors(tmp_path):
    """The names come from the files; a file that is not safetensors gives none."""
    (tmp_path / "model-1.safetensors").write_bytes(safetensors(QWEN))
    (tmp_path / "model-2.safetensors").write_bytes(b"not a model")
    assert list(mtp.folder_tensors(tmp_path)) == QWEN
    assert mtp.folder_tensors(tmp_path / "none") == ()


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("ranges", [True, False])
def test_tensors_on_the_hub(indexed, ranges):
    """The names come from the index, or from the header of a model in one file."""
    content = safetensors(QWEN)

    def answer(request: httpx2.Request) -> httpx2.Response:
        """Answer as the Hub."""
        if request.url.path.endswith(mtp.INDEX_FILE):
            return httpx2.Response(200, json={"weight_map": dict.fromkeys(QWEN, "a")})
        if not ranges:
            return httpx2.Response(200, content=content)
        start, end = request.headers["Range"].removeprefix("bytes=").split("-")
        return httpx2.Response(206, content=content[int(start) : int(end) + 1])

    client = httpx2.Client(transport=httpx2.MockTransport(answer), base_url="https://hub")
    files = [("model.safetensors", len(content))] + [(mtp.INDEX_FILE, 9)] * indexed
    info = RepoInfo("o/m", "abc", False, "", None, "", tuple(files))
    expected = QWEN if indexed or ranges else []
    assert HubClient(client=client).tensors(info, None) == expected
