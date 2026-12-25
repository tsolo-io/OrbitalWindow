# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Basalt as the engine of the AI session (#95)."""

import io
import json
import subprocess
import tarfile
from dataclasses import replace

import httpx2
import pytest
from test_ai_session import REQUEST, model_on_disk  # noqa: F401

from orbitalwindow import basalt
from orbitalwindow.aisession import session_spec
from orbitalwindow.config import Settings
from orbitalwindow.metrics import GpuStat
from orbitalwindow.models import HubClient, parse_repo_info
from orbitalwindow.users import ValidationError

SETTINGS = Settings(root="/srv/ow", hostname="h")
GIB = 1 << 30
METADATA = {
    "general.architecture": "qwen4exp",
    "qwen4exp.block_count": 40,
    "qwen4exp.context_length": 1048576,
    "qwen4exp.embedding_length": 2048,
    "qwen4exp.attention.head_count": 16,
    "qwen4exp.attention.head_count_kv": 2,
    "qwen4exp.attention.key_length": 256,
    "qwen4exp.attention.value_length": 256,
    "qwen4exp.full_attention_interval": 4,
}


def pack_bytes(metadata=METADATA, meta=None) -> bytes:
    """Make a pack with only its header and its metadata; the large sections are only listed."""
    if meta is None:
        tensors = {
            "token_embd.weight": {"bytes": 540344320},
            "per_layer_token_embd.weight": {"bytes": 11 * GIB},
        }
        meta = json.dumps({"gguf_kv": metadata, "tensors": tensors}).encode()
    sections = [
        ("tokenizer/vocab.json", 0, GIB),
        ("experts", 0, 17 * GIB),
        ("gguf", 0, 12 * GIB),
        ("vision/mmproj", 0, GIB),
        ("meta", basalt.HEADER_BYTES, len(meta)),
    ]
    header = basalt.MAGIC + (2).to_bytes(4, "little") + len(sections).to_bytes(4, "little")
    header = header.ljust(64, b"\0")
    for name, offset, size in sections:
        header += basalt.ENTRY.pack(name.encode(), offset, size, b"", 0)
    return header.ljust(basalt.HEADER_BYTES, b"\0") + meta


@pytest.fixture
def pack_on_disk(service):
    """Put a Basalt model in the library."""
    folder = service.models.root / "jesdga" / "Qwen4-Basalt"
    folder.mkdir(parents=True)
    (folder / "Qwen4-NVFP4.basalt").write_bytes(pack_bytes())
    return "jesdga/Qwen4-Basalt"


@pytest.fixture
def blackwell(service, monkeypatch):
    """Give the server an RTX 5080."""
    gpu = GpuStat(0, "NVIDIA GeForce RTX 5080", 0, 0, 16 * GIB)
    monkeypatch.setattr(service.gpus, "stats", lambda: [gpu])


def test_packs_groups_the_parts():
    """The parts of a large pack are one model, which loads from part 1."""
    found = basalt.packs(
        [("a-NVFP4-02.basalt", 1), ("a-NVFP4-01.basalt", 9), ("b-F8.basalt", 5), ("c.gguf", 1)]
    )
    assert [(m.name, m.quant, m.bytes) for m in found] == [
        ("b-F8.basalt", "F8", 5),
        ("a-NVFP4-01.basalt", "NVFP4", 10),
    ]
    assert found[1].files == ("a-NVFP4-01.basalt", "a-NVFP4-02.basalt")


@pytest.mark.parametrize(
    ("name", "quant"),
    [
        ("Qwen4-35B-A3B-NVFP4", "NVFP4"),
        ("Qwen3.8-FN-NVFP4-DQ6_K", "NVFP4-DQ6_K"),
        ("Qwen3.8-FN-UD-IQ4_XS", "UD-IQ4_XS"),
        ("Qwen3.8-FN-Q8_0", "Q8_0"),
        ("Qwen3.8-27B-QUASAR-NVFP4", "NVFP4"),
        ("Gemma-4-12B-it-F8", "F8"),
        ("DeepSeek-V4.1-Flash-1214-01", ""),
    ],
)
def test_quant(name, quant):
    """Two files of one repository get different names on the download page."""
    assert basalt.packs([(f"{name}.basalt", 1)])[0].quant == quant


@pytest.mark.parametrize(
    ("gpu", "ok"),
    [
        ("NVIDIA GeForce RTX 5080", True),
        ("NVIDIA GeForce RTX 5070 Ti Laptop GPU", True),
        ("NVIDIA RTX PRO 6000 Blackwell Server Edition", True),
        ("NVIDIA RTX 5000 Ada Generation", False),
        ("Quadro RTX 5000", False),
        ("NVIDIA GeForce RTX 4090", False),
    ],
)
def test_blackwell(gpu, ok):
    """Only Blackwell GPUs are accepted; two older GPUs have a name that is almost the same."""
    assert bool(basalt.BLACKWELL_RE.search(gpu)) is ok


def test_read_pack(tmp_path):
    """The header gives the sizes and the shape; the tokenizer and the vision tower don't count."""
    file = tmp_path / "m.basalt"
    file.write_bytes(pack_bytes())
    pack = basalt.read_file(str(file), 2)
    assert (pack.weights, pack.experts, pack.lazy) == (29 * GIB, 17 * GIB, 11 * GIB)
    assert pack.architecture == "qwen4exp" and pack.shape.max_context == 1048576


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"GGUF".ljust(basalt.HEADER_BYTES, b"\0"),
        pack_bytes()[: basalt.HEADER_BYTES + 5],
        pack_bytes(meta=b"[]"),
        pack_bytes(meta=b"{}"),
        basalt.MAGIC + b"\xff" * basalt.HEADER_BYTES,
    ],
)
def test_read_pack_refuses_other_files(tmp_path, data):
    """A file that is not a complete pack gives no facts, and no error."""
    file = tmp_path / "m.basalt"
    file.write_bytes(data)
    assert basalt.read_file(str(file)) is None


def test_read_pack_from_the_hub():
    """The fit check reads two small ranges, and never takes a whole pack."""
    data, ranges = pack_bytes(), []

    def answer(request):
        """Serve a range of the pack."""
        first, last = request.headers["Range"].removeprefix("bytes=").split("-")
        ranges.append((int(first), int(last)))
        return httpx2.Response(206, content=data[int(first) : int(last) + 1])

    transport = httpx2.MockTransport(answer)
    hub = HubClient(client=httpx2.Client(base_url="https://hub.test", transport=transport))
    assert hub.basalt_pack("a/b", "c", "m.basalt", None, 2).experts == 17 * GIB
    assert ranges == [(0, 65535), (65536, len(data) - 1)]
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, content=data))
    hub = HubClient(client=httpx2.Client(base_url="https://hub.test", transport=transport))
    assert hub.basalt_pack("a/b", "c", "m.basalt", None, 2) is None


def test_spec():
    """The session mounts only its pack; the key is not in an argument or the settings file."""
    request = replace(
        REQUEST,
        engine="basalt",
        model_file="x/a-01.basalt",
        model_files=("x/a-01.basalt", "x/a-02.basalt"),
        context=65536,
        users=4,
    )
    spec = session_spec(request, SETTINGS, "secret-key", 7)
    assert spec["image"] == "ow-basalt:v0.9.0"
    assert spec["name"] == "ow-ai-model" and spec["network"] == "ow-ai"
    folder = "/srv/ow/shared/models/Qwen/Qwen3-0.6B/x"
    assert spec["volumes"] == {
        f"{folder}/a-01.basalt": {"bind": "/models/a-01.basalt", "mode": "ro"},
        f"{folder}/a-02.basalt": {"bind": "/models/a-02.basalt", "mode": "ro"},
        "ow-basalt-data": {"bind": "/data", "mode": "rw"},
    }
    settings = json.loads(spec["environment"]["OW_CONFIG"])
    assert settings["models"] == [
        {
            "model": "/models/a-01.basalt",
            "alias": "Qwen/Qwen3-0.6B",
            "gpu": 0,
            "max-context": 65536,
            "max-running": 4,
        }
    ]
    assert "secret-key" not in spec["environment"]["OW_CONFIG"]
    assert not any("secret-key" in part for part in spec["entrypoint"])
    one = session_spec(replace(request, one_slot=True), SETTINGS, "k", 7)
    assert "max-running" not in json.loads(one["environment"]["OW_CONFIG"])["models"][0]


def test_start_script_is_valid_shell():
    """The start script has no syntax error."""
    subprocess.run(["sh", "-n", "-c", basalt.START], check=True)


def test_start_session(service, pack_on_disk, blackwell, model_on_disk):  # noqa: F811
    """A start uses the pack; a model without one is refused, and vLLM refuses the pack."""
    with pytest.raises(ValidationError, match="Choose Basalt as the AI engine"):
        service.start_ai_session("boss", pack_on_disk, 0, 8192, 0.5)
    service.update_settings("boss", {"ai_engine": "basalt"})
    with pytest.raises(ValidationError, match=r"no \.basalt file"):
        service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0, 8192, 0.5)
    service.start_ai_session("boss", pack_on_disk, 0, 8192, 0.5)
    _, kwargs = service.ai._client.runs[0]
    path = f"{service.models.root}/{pack_on_disk}/Qwen4-NVFP4.basalt"
    assert kwargs["volumes"][path] == {"bind": "/models/Qwen4-NVFP4.basalt", "mode": "ro"}
    settings = json.loads(kwargs["environment"]["OW_CONFIG"])
    assert settings["models"][0]["max-running"] == service.ai_users()
    row = service.db.one("SELECT * FROM ai_sessions ORDER BY id DESC LIMIT 1")
    assert (row["engine"], row["backend"]) == ("basalt", "basalt")
    assert (row["model_file"], row["image"]) == ("Qwen4-NVFP4.basalt", "ow-basalt:v0.9.0")
    assert service.fim_support(pack_on_disk).state == "none"  # the vocabulary is not read


def test_needs_blackwell(service, pack_on_disk, monkeypatch):
    """Another GPU is refused before a long image build."""
    gpu = GpuStat(0, "NVIDIA GeForce RTX 4090", 0, 0, 24 * GIB)
    monkeypatch.setattr(service.gpus, "stats", lambda: [gpu])
    service.update_settings("boss", {"ai_engine": "basalt"})
    with pytest.raises(ValidationError, match="Blackwell"):
        service.start_ai_session("boss", pack_on_disk, 0, 8192, 0.5)


def test_fit(service, pack_on_disk, blackwell, monkeypatch):
    """The experts that do not fit on the GPU go to system memory; the table stays on the disk."""
    monkeypatch.setattr(service, "host_free", lambda: 60.0 * GIB)
    service.update_settings("boss", {"ai_engine": "basalt"})
    model = next(m for m in service.models.models() if m.repo == pack_on_disk)
    estimate = service._estimate(model)
    assert (estimate.weights, estimate.lazy) == (18 * GIB, 11 * GIB)
    siblings = [{"rfilename": "Qwen4-NVFP4.basalt", "size": 30 * GIB}]
    info = parse_repo_info({"id": pack_on_disk, "sha": "c", "siblings": siblings})
    pack = basalt.read_file(str(model.path / model.pack.name))
    monkeypatch.setattr(service.hub, "basalt_pack", lambda *args: pack)
    estimate, verdict = service.fit_for_download(info, "Qwen4-NVFP4.basalt")
    assert estimate.experts == 17 * GIB and verdict.level == "host"


@pytest.mark.parametrize(
    ("quant", "bits"),
    [("NVFP4", 4), ("NVFP4-DQ6_K", 4), ("MXFP8", 8), ("F8", 8), ("UD-IQ1_M", 1), ("", None)],
)
def test_bits(quant, bits):
    """The name says the bits; autotune leaves out the files with fewer than 4."""
    assert basalt.bits(quant) == bits


@pytest.mark.parametrize(
    ("repo", "found"),
    [
        ("Qwen/Qwen4-35B-A3B", "jesdga/Qwen4-35B-A3B-Basalt"),
        ("unsloth/Qwen4-35B-A3B-GGUF", "jesdga/Qwen4-35B-A3B-Basalt"),
        ("bartowski/Qwen_Qwen4-35B-A3B-GGUF", "jesdga/Qwen4-35B-A3B-Basalt"),
        ("google/gemma-4-12B-it", "jesdga/Gemma-4-Basalt"),
        ("someone/Qwen4-35B-A3B-Uncensored-GGUF", None),
        ("Qwen/Qwen3-8B", None),
    ],
)
def test_known_packs(repo, found):
    """The same model in another format is found; a changed model is not."""
    known = basalt.known_packs(repo)
    assert (known and known[0]) == found


def test_build_context():
    """The files of the release move to the top of the build context."""
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        folder = tarfile.TarInfo("basalt-0.9.0")
        folder.type = tarfile.DIRTYPE
        tar.addfile(folder)
        for name in ("Dockerfile", "src/main.cpp"):
            entry = tarfile.TarInfo(f"basalt-0.9.0/{name}")
            entry.size = 4
            tar.addfile(entry, io.BytesIO(b"FROM"))
    with tarfile.open(fileobj=basalt.build_context(archive.getvalue())) as tar:
        assert tar.getnames() == ["Dockerfile", "src/main.cpp"]
        assert tar.extractfile("Dockerfile").read() == b"FROM"


def test_build_when_the_image_is_missing(service, monkeypatch):
    """A failed download or build is an error that the AI page can show."""

    def fail(*args, **kwargs):
        """Refuse the connection."""
        raise httpx2.ConnectError("no route")

    monkeypatch.setattr("orbitalwindow.aisession.httpx2.get", fail)
    with pytest.raises(ValidationError, match="source of Basalt: no route"):
        service.ai._build_basalt("ow-basalt:v0.9.0")
