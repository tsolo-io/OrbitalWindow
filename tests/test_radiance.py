# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Radiance as the engine of the AI session (#115)."""

import json
import struct
import subprocess
from dataclasses import replace

import httpx2
import pytest
from test_ai_session import REQUEST, model_on_disk  # noqa: F401

from orbitalwindow import basalt, radiance
from orbitalwindow.aisession import session_spec
from orbitalwindow.config import Settings
from orbitalwindow.metrics import GpuStat
from orbitalwindow.models import HubClient, parse_repo_info
from orbitalwindow.users import ValidationError

SETTINGS = Settings(root="/srv/ow", hostname="h")
GIB = 1 << 30
MODEL = "StillDeadcode/qwen4-35b-a3b-iqr-v4"
FILE = "qwen4-35b-a3b-iq4r-v4-df2-1215.rad"
METADATA = {
    "num_hidden_layers": 40,
    "num_attention_heads": 16,
    "num_key_value_heads": 2,
    "head_dim": 256,
    "hidden_size": 2048,
    "max_position_embeddings": 1048576,
    "layer_types": " ".join((["linear_attention"] * 3 + ["full_attention"]) * 10),
    "rms_norm_eps": 1e-6,
}
WEIGHTS = [
    ("blk.0.ffn_experts", 0, 10 * GIB),
    ("blk.0.ffn_experts", 1, 7 * GIB),
    ("blk.1.ple_ngram.weight", -1, 19 * GIB),
    ("blk.0.attn.weight", -1, 3 * GIB),
    ("output.weight", -1, GIB),
]


def rad_bytes(metadata=METADATA, weights=WEIGHTS, version=2) -> bytes:
    """Make the start of a Radiance file: the header, the texts, the metadata and the list."""
    texts = bytearray(b"\0")

    def text(value: str) -> int:
        """Add a text; return its offset."""
        texts.extend(value.encode() + b"\0")
        return len(texts) - len(value.encode()) - 1

    arch = text("qwen4exp")
    pairs = b""
    for key, value in metadata.items():
        if isinstance(value, float):
            pairs += struct.pack("<QIId", text(key), 100, 0, value)
        else:
            is_text = isinstance(value, str)
            number = text(value) if is_text else value
            pairs += struct.pack("<QIIq", text(key), 2 if is_text else 1, 0, number)
    entries = b"".join(
        struct.pack("<Q72xiiiIQQQ16x", text(name), -1, expert, 0, 1, 0, 0, size)
        for name, expert, size in weights
    )
    texts.extend(bytes(-len(texts) % 8))
    at = 248  # the size of the whole header
    pairs_at, entries_at = at + len(texts), at + len(texts) + len(pairs)
    header = struct.pack("<II6Q", radiance.MAGIC, version, 43 * GIB, arch, 0, 0, 0, 0)
    header += struct.pack("<6Q", at, len(texts), pairs_at, len(metadata), entries_at, len(weights))
    return header.ljust(at, b"\0") + texts + pairs + entries


@pytest.fixture
def rad_on_disk(service):
    """Put a Radiance model in the library."""
    folder = service.models.root / MODEL
    folder.mkdir(parents=True)
    (folder / FILE).write_bytes(rad_bytes())
    return MODEL


@pytest.fixture
def radeon(service, monkeypatch):
    """Give the server a Radeon AI PRO R9700."""
    service.db.set_setting("gpu_vendor", "amd")
    gpu = GpuStat(0, "AMD Radeon AI PRO R9700", 0, 0, 32 * GIB)
    monkeypatch.setattr(service.gpus, "stats", lambda: [gpu])
    monkeypatch.setattr(service.gpus, "amd_target", lambda index: "gfx1201")
    monkeypatch.setattr(service.gpus, "amd_render_node", lambda index: "/dev/dri/renderD128")


@pytest.mark.parametrize(
    ("name", "quant", "bits"),
    [
        ("qwen4-35b-a3b-iq4r-v4-df2-1215", "iq4r-v4-df2-1215", 4),
        ("qwen3.8-27b-iq5r-s-v4", "iq5r-s-v4", 5),
        ("gemma4-26b-a4b-dflash-fp8", "fp8", 8),
        ("qwen3.8-27b-mxfp4", "mxfp4", 4),
        ("some-model", "", None),
    ],
)
def test_quant(name, quant, bits):
    """The end of the name says the number format, and not the drafter or the size."""
    assert radiance.packs([(f"{name}.rad", 1), ("a.recipe", 1)])[0].quant == quant
    assert basalt.bits(quant) == bits


def test_read_pack(tmp_path):
    """The start of the file gives the sizes and the shape, with one byte for each value."""
    file = tmp_path / "m.rad"
    file.write_bytes(rad_bytes())
    pack = radiance.read_file(str(file), 2)
    assert (pack.weights, pack.experts, pack.lazy) == (40 * GIB, 17 * GIB, 19 * GIB)
    assert pack.architecture == "qwen4exp"
    assert (pack.shape.layers, pack.shape.max_context) == (10, 1048576)
    assert pack.shape.kv_per_token == 2 * 10 * 2 * 256


def test_read_pack_sliding_window(tmp_path):
    """The layers with a sliding window keep only their window."""
    kinds = {"layer_types": "sliding_attention full_attention", "sliding_window": 1024}
    file = tmp_path / "m.rad"
    file.write_bytes(rad_bytes(METADATA | kinds))
    shape = radiance.read_file(str(file), 2).shape
    assert (shape.layers, shape.swa_bytes, shape.swa_tokens) == (1, 2 * 2 * 256, 2048)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"GGUF".ljust(4096, b"\0"),
        rad_bytes(version=3),
        rad_bytes()[:-1],
        struct.pack("<II", radiance.MAGIC, 2) + b"\xff" * 4096,
    ],
)
def test_read_pack_refuses_other_files(tmp_path, data):
    """A file of another format, or with a part missing, gives no facts and no error."""
    file = tmp_path / "m.rad"
    file.write_bytes(data)
    assert radiance.read_file(str(file)) is None


def test_no_shape_without_a_language_model(tmp_path):
    """A model for images has no attention shape: the fit check uses the size only."""
    file = tmp_path / "m.rad"
    file.write_bytes(rad_bytes({"model_type": "image"}))
    assert radiance.read_file(str(file)).shape is None


def test_read_pack_from_the_hub():
    """The fit check reads only the start of the file."""
    data, ranges = rad_bytes(), []

    def answer(request):
        """Serve a range of the file."""
        first, last = request.headers["Range"].removeprefix("bytes=").split("-")
        ranges.append((int(first), int(last)))
        return httpx2.Response(206, content=data[int(first) : int(last) + 1])

    transport = httpx2.MockTransport(answer)
    hub = HubClient(client=httpx2.Client(base_url="https://hub.test", transport=transport))
    assert hub.pack_facts("a/b", "c", "m.rad", None, 2).experts == 17 * GIB
    assert ranges == [(0, 103), (0, len(data) - 1)]


def test_spec():
    """The session sees one GPU and one file; the key is not in the settings or an argument."""
    request = replace(
        REQUEST,
        engine="radiance",
        gpu_vendor="amd",
        model_file=f"x/{FILE}",
        render_node="/dev/dri/renderD129",
        context=65536,
        users=4,
    )
    spec = session_spec(request, SETTINGS, "secret-key", 7)
    assert spec["image"].startswith("stilldeadcode/radiance:2.14.0@sha256:")
    assert spec["name"] == "ow-ai-model" and spec["network"] == "ow-ai"
    source = f"/srv/ow/shared/models/Qwen/Qwen3-0.6B/x/{FILE}"
    assert spec["volumes"] == {source: {"bind": f"/models/{FILE}", "mode": "ro"}}
    assert spec["devices"] == [
        "/dev/kfd:/dev/kfd:rwm",
        "/dev/dri/renderD129:/dev/dri/renderD129:rwm",
    ]
    settings = json.loads(spec["environment"]["OW_CONFIG"])
    model = settings["models"]["Qwen/Qwen3-0.6B"]
    assert (model["model"], model["max-model-len"]) == (f"/models/{FILE}", 65536)
    assert (model["max-num-seqs"], model["ngram-placement"]) == (4, "disk")
    assert settings["server"]["api-key-env"] == "OW_API_KEY"
    assert spec["environment"]["OW_API_KEY"] == "secret-key"
    assert "secret-key" not in spec["environment"]["OW_CONFIG"]
    assert not any("secret-key" in part for part in spec["entrypoint"])


def test_start_script_is_valid_shell():
    """The start script has no syntax error."""
    subprocess.run(["sh", "-n", "-c", radiance.START], check=True)


def test_start_session(service, rad_on_disk, radeon, model_on_disk):  # noqa: F811
    """A start uses the .rad file; a model without one is refused."""
    service.update_settings("boss", {"ai_engine": "radiance"})
    with pytest.raises(ValidationError, match=r"no \.rad file"):
        service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0, 8192, 0.5)
    service.start_ai_session("boss", rad_on_disk, 0, 8192, 0.5)
    _, kwargs = service.ai._client.runs[0]
    path = f"{service.models.root}/{rad_on_disk}/{FILE}"
    assert kwargs["volumes"][path] == {"bind": f"/models/{FILE}", "mode": "ro"}
    row = service.db.one("SELECT * FROM ai_sessions ORDER BY id DESC LIMIT 1")
    assert (row["engine"], row["backend"], row["model_file"]) == ("radiance", "radiance", FILE)
    assert service.fim_support(rad_on_disk).state == "none"  # the vocabulary is not read


def test_other_engines_refuse_the_file(service, rad_on_disk, monkeypatch):
    """vLLM names the engine that can run the model; Basalt does not take the file."""
    gpu = GpuStat(0, "NVIDIA GeForce RTX 5080", 0, 0, 16 * GIB)
    monkeypatch.setattr(service.gpus, "stats", lambda: [gpu])
    with pytest.raises(ValidationError, match="Choose Radiance as the AI engine"):
        service.start_ai_session("boss", rad_on_disk, 0, 8192, 0.5)
    service.update_settings("boss", {"ai_engine": "basalt"})
    with pytest.raises(ValidationError, match=r"no \.basalt file"):
        service.start_ai_session("boss", rad_on_disk, 0, 8192, 0.5)


def test_a_folder_without_weights(service, monkeypatch):
    """A folder with only a ``config.json`` gets a clear message with each engine."""
    folder = service.models.root / "a" / "b"
    folder.mkdir(parents=True)
    (folder / "config.json").write_text("{}")
    gpu = GpuStat(0, "NVIDIA GeForce RTX 5080", 0, 0, 16 * GIB)
    monkeypatch.setattr(service.gpus, "stats", lambda: [gpu])
    for engine, text in (
        ("vllm", "no weights on the server"),
        ("llamacpp", "no GGUF file"),
        ("basalt", r"no \.basalt file"),
        ("radiance", r"no \.rad file"),
    ):
        service.update_settings("boss", {"ai_engine": engine})
        with pytest.raises(ValidationError, match=text):
            service.start_ai_session("boss", "a/b", 0, 8192, 0.5)


def test_needs_a_new_radeon(service, rad_on_disk, radeon, monkeypatch):
    """An NVIDIA GPU and an older AMD GPU are refused before the image is downloaded."""
    service.update_settings("boss", {"ai_engine": "radiance"})
    monkeypatch.setattr(service.gpus, "amd_target", lambda index: "gfx1030")
    with pytest.raises(ValidationError, match="RX 7000"):
        service.start_ai_session("boss", rad_on_disk, 0, 8192, 0.5)
    service.db.set_setting("gpu_vendor", "nvidia")
    with pytest.raises(ValidationError, match="Radiance needs an AMD GPU"):
        service.start_ai_session("boss", rad_on_disk, 0, 8192, 0.5)


def test_fit(service, rad_on_disk, radeon, monkeypatch):
    """The table stays on the disk, so the model fits on a GPU that is smaller than its file."""
    monkeypatch.setattr(service, "host_free", lambda: 28.0 * GIB)
    service.update_settings("boss", {"ai_engine": "radiance"})
    model = next(m for m in service.models.models() if m.repo == rad_on_disk)
    estimate, verdict = service.fit_for_local(model)
    assert (estimate.weights, estimate.lazy) == (21 * GIB, 19 * GIB)
    assert verdict.level == "fits"
    siblings = [{"rfilename": FILE, "size": 43 * GIB}]
    info = parse_repo_info({"id": rad_on_disk, "sha": "c", "siblings": siblings})
    pack = radiance.read_file(str(model.path / FILE))
    monkeypatch.setattr(service.hub, "pack_facts", lambda *args: pack)
    assert service.fit_for_download(info, FILE)[0].experts == 17 * GIB
    assert [c.engine for c in service._autotune_candidates(info)] == ["radiance"]


def test_experts_in_system_memory(service, rad_on_disk, radeon):
    """On a smaller GPU the session gets system memory for the experts that do not fit."""
    service.update_settings("boss", {"ai_engine": "radiance"})
    model = next(m for m in service.models.models() if m.repo == rad_on_disk)
    assert service._host_pool(model, 8192, 32 * GIB) == 0
    needed = service._estimate(model, 8192).total - 0.95 * 16 * GIB
    assert service._host_pool(model, 8192, 16 * GIB) == int((needed + GIB) / 2**20)
    assert service._host_pool(model, 8192, 4 * GIB) == 17 * 1024  # not more than all experts
    request = replace(REQUEST, engine="radiance", model_file=FILE, host_pool_mib=5000)
    settings = json.loads(session_spec(request, SETTINGS, "k", 7)["environment"]["OW_CONFIG"])
    assert settings["models"][request.repo]["host-pool-mib"] == 5000


def test_a_folder_with_files_for_two_engines(service, rad_on_disk):
    """Each engine takes the file in its own format."""
    folder = service.models.root / rad_on_disk
    (folder / "a-NVFP4.basalt").write_bytes(b"x")
    model = next(m for m in service.models.models() if m.repo == rad_on_disk)
    assert model.file_for("radiance").name == FILE
    assert model.file_for("basalt").name == "a-NVFP4.basalt"
    assert model.file_for("llamacpp") is None and len(model.packs) == 2


@pytest.mark.parametrize(
    ("repo", "found"),
    [
        ("unsloth/Qwen4-35B-A3B-GGUF", "StillDeadcode/qwen4-35b-a3b-iqr-v4"),
        ("Qwen/Qwen3.8-27B", "StillDeadcode/qwen3.8-27b-iqr-v4"),
        ("someone/Qwen4-35B-A3B-Uncensored-GGUF", None),
    ],
)
def test_known_packs(repo, found):
    """The same model in another format is found; a changed model is not."""
    known = radiance.known_packs(repo)
    assert (known and known[0]) == found
