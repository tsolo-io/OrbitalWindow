# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Magnitude as the engine of the AI session (#131)."""

import subprocess
from dataclasses import replace

import pytest
from test_ai_session import REQUEST, gguf_on_disk, model_on_disk  # noqa: F401

from orbitalwindow import aisession, magnitude
from orbitalwindow.aisession import session_spec
from orbitalwindow.chat import chat_spec
from orbitalwindow.config import Settings
from orbitalwindow.gateway import session_model
from orbitalwindow.users import ValidationError

SETTINGS = Settings(root="/srv/ow", hostname="h")
MAGNITUDE = replace(
    REQUEST,
    engine="magnitude",
    model_file="a-00001-of-00002.gguf",
    model_files=("a-00001-of-00002.gguf", "a-00002-of-00002.gguf"),
    context=65536,
)


def test_context_is_rounded_down_to_a_size_magnitude_has():
    """A session never gets more context than the fit check counted."""
    assert magnitude.context_step(65536) == 65536
    assert magnitude.context_step(100_000) == 96 * 1024
    assert magnitude.context_step(40960, longest=40960) == 40960  # the model's own maximum
    assert magnitude.context_step(4095) == 0


def test_spec_on_nvidia():
    """Only the session's files are mounted; the key is in the environment."""
    spec = session_spec(MAGNITUDE, SETTINGS, "secret-key", 7)
    assert spec["image"] == "magnitudedev/magnitude:0.3.50"
    assert spec["name"] == "ow-ai-model" and spec["network"] == "ow-ai"
    folder = "/srv/ow/shared/models/Qwen/Qwen3-0.6B"
    assert spec["volumes"] == {
        f"{folder}/a-00001-of-00002.gguf": {
            "bind": "/models/a-00001-of-00002.gguf",
            "mode": "ro",
        },
        f"{folder}/a-00002-of-00002.gguf": {
            "bind": "/models/a-00002-of-00002.gguf",
            "mode": "ro",
        },
        "ow-magnitude-data": {"bind": "/data", "mode": "rw"},
    }
    assert spec["environment"]["MAGNITUDE_NETWORK_KEY"] == "secret-key"
    assert spec["environment"]["OW_CONTEXT"] == "65536"
    assert not any("secret-key" in part for part in spec["entrypoint"])
    assert spec["device_requests"][0]["DeviceIDs"] == ["0"] and spec["devices"] == []
    assert not any(key.startswith("traefik") for key in spec["labels"])


def test_spec_on_amd_and_public():
    """AMD gets its render device; Traefik adds the path of Magnitude's API."""
    node = "/dev/dri/renderD128"
    request = replace(MAGNITUDE, gpu_vendor="amd", render_node=node, public=True)
    spec = session_spec(request, SETTINGS, "k", 7)
    assert spec["devices"] == [f"{node}:{node}:rwm"] and spec["device_requests"] == []
    labels = spec["labels"]
    assert labels["traefik.http.middlewares.ow-ai-api.addprefix.prefix"] == "/inference"
    assert labels["traefik.http.routers.ow-ai-api.middlewares"] == "ow-ai-api@docker"


def test_start_script_is_valid_shell():
    """The start script has no syntax error, and says that the model is loaded only at the end."""
    subprocess.run(["sh", "-n", "-c", magnitude.START], check=True)
    assert magnitude.START.index("models load") < magnitude.START.index("touch ")


def test_api_address_follows_the_engine():
    """The chat and the gateway use Magnitude's path, and the gateway replaces its entry."""
    base = "http://ow-ai-model:8000/inference/v1"
    assert aisession.api_base("magnitude") == base
    assert aisession.api_base("vllm") == aisession.api_base(None) == "http://ow-ai-model:8000/v1"
    chat = chat_spec(SETTINGS, "k", "s", "desk.test", engine="magnitude")
    assert chat["environment"]["OPENAI_API_BASE_URL"] == base
    entry, other = session_model("a/b", "k", "magnitude"), session_model("a/b", "k", "llamacpp")
    assert entry["litellm_params"]["api_base"] == base
    assert entry["model_info"]["id"] != other["model_info"]["id"]


def test_start_session(service, model_on_disk, gguf_on_disk, monkeypatch):  # noqa: F811
    """A start uses the GGUF file and a context that Magnitude has; the session keeps them."""
    service.update_settings("boss", {"ai_engine": "magnitude"})
    repo = next(m.repo for m in service.models.models() if m.gguf is not None)
    with pytest.raises(ValidationError, match=r"no GGUF file, which Magnitude needs"):
        service.start_ai_session("boss", "Qwen/Qwen3-0.6B", 0, 8192, 0.5)
    with pytest.raises(ValidationError, match=r"4,096 tokens or more"):
        service.start_ai_session("boss", repo, 0, 1000, 0.5)
    service.start_ai_session("boss", repo, 0, 10_000, 0.5)
    _, kwargs = service.ai._client.runs[0]
    assert kwargs["environment"]["OW_CONTEXT"] == "8192"
    row = service.db.one("SELECT * FROM ai_sessions ORDER BY id DESC LIMIT 1")
    assert (row["engine"], row["backend"], row["context"]) == ("magnitude", "magnitude", 8192)
    assert row["model_file"] and row["image"] == "magnitudedev/magnitude:0.3.50"
    assert service._model_tools(repo)
    assert service._session_fim(service.ai.state()).state == "none"  # no /completions


def test_not_on_intel(service, model_on_disk, gguf_on_disk):  # noqa: F811
    """Magnitude is refused on a GPU vendor that nobody tested."""
    service.update_settings("boss", {"ai_engine": "magnitude"})
    service.db.set_setting("gpu_vendor", "intel")
    repo = next(m.repo for m in service.models.models() if m.gguf is not None)
    with pytest.raises(ValidationError, match="NVIDIA or AMD"):
        service.start_ai_session("boss", repo, 0, 8192, 0.5)
