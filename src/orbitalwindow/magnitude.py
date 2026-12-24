# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Magnitude as the engine of the AI session (#131, ADR 0055).

Magnitude loads GGUF files, like llama.cpp. It keeps the experts of a large MoE model in GPU memory,
system memory and on the disk, and loads them before the GPU needs them. It is a server that manages
its own models, so a session differs from the other engines in these points:

- its OpenAI-compatible API is under ``/inference/v1``, and it has no ``/completions``;
- it takes its settings from a file and from its command-line tool: ``START`` writes the file, finds
  the model, sets the context and loads the model;
- it offers fixed context sizes (``CONTEXT_STEPS``);
- it has no setting for the requests at the same time: it shares its memory between them.
"""

from typing import Any

from docker.types import DeviceRequest

API_PATH = "/inference/v1"
DATA_VOLUME = "ow-magnitude-data"  # measurements and compiled kernels: later starts are faster
DATA_MOUNT = "/data"
MODEL_MOUNT = "/models"
KIB = 1024
# The context sizes that Magnitude 0.3.50 accepts, next to the model's own maximum.
CONTEXT_STEPS = tuple(k * KIB for k in (4, 8, 12, 16, 24, 32, 48, 64, 96, 128, 192, 256, 384, 512,
                                        768, 1024))  # fmt: skip
READY_FILE = "/tmp/ow-ready"
# Only one model is mounted, so the first model that Magnitude finds is the session's. The file
# READY_FILE says that it is loaded: the health check of the image is true long before that.
START = f"""set -eu
rm -f {READY_FILE}
mkdir -p "$HOME/.magnitude"
printf '%s' '{{"models":{{"paths":["{MODEL_MOUNT}"]}},"modelIdleTimeoutMinutes":null,"autoDownloadUpdates":false}}' > "$HOME/.magnitude/config.json"
magnitude serve &
server=$!
trap 'kill -TERM $server' TERM INT
fail() {{
  echo "Magnitude cannot run this model:" >&2
  magnitude models list --all >&2 || true
  kill -TERM $server
  exit 1
}}
id=
while [ -z "$id" ]; do
  kill -0 $server
  sleep 1
  found=$(magnitude models list --json 2>/dev/null) || continue
  id=$(printf '%s' "$found" | sed -n 's/.*"modelId": "\\(local:[^"]*\\)".*/\\1/p' | head -n 1)
  if [ -z "$id" ] && printf '%s' "$found" | grep -q '"unsupported": \\[$'; then fail; fi
done
magnitude models context "$id" "$OW_CONTEXT" || fail
magnitude models load "$id" || fail
while [ ! -e {READY_FILE} ]; do
  kill -0 $server
  sleep 2
  found=$(magnitude models list --json 2>/dev/null) || continue
  if printf '%s' "$found" | grep -q '"_tag": "Ready"'; then touch {READY_FILE}; fi
  if printf '%s' "$found" | grep -q '"_tag": "Failed"'; then fail; fi
done
echo "The model is loaded."
wait $server
"""  # noqa: E501


def context_step(context: int, longest: int | None = None) -> int:
    """Return the context size that Magnitude uses for a wanted context.

    Args:
        context: The wanted tokens per session.
        longest: The model's own maximum, which Magnitude accepts too.

    Returns:
        The largest size that is not larger than ``context``, so the session never takes more memory
        than the fit check counted; 0 when ``context`` is below the smallest size.
    """
    if context == longest:
        return context
    return max((step for step in CONTEXT_STEPS if step <= context), default=0)


def spec(
    image: str,
    model_dir: str,
    files: tuple[str, ...],
    gpu_index: int,
    render_node: str,
    context: int,
    api_key: str,
    port: int,
    tz: str,
) -> dict[str, Any]:
    """Build the part of the ``containers.run`` arguments that is special for Magnitude.

    Args:
        image: The Magnitude image.
        model_dir: The model's folder on the host.
        files: The GGUF file, or every part of a split model.
        gpu_index: The NVIDIA GPU; ignored with a ``render_node``.
        render_node: The render device of an AMD GPU (Vulkan); empty for NVIDIA.
        context: Tokens per session, one of ``CONTEXT_STEPS`` or the model's maximum.
        api_key: The key clients must send.
        port: The port to listen on.
        tz: Time zone.

    Returns:
        Keyword arguments for ``client.containers.run``.
    """
    volumes = {
        f"{model_dir}/{name}": {"bind": f"{MODEL_MOUNT}/{name}", "mode": "ro"} for name in files
    }
    return {
        "image": image,
        "entrypoint": ["tini", "--", "sh", "-c", START],
        # The image's user is not in the group of the render device, whose number differs per
        # host. The other engines run as root too.
        "user": "0:0",
        "environment": {
            "MAGNITUDE_PORT": str(port),
            "MAGNITUDE_NETWORK_KEY": api_key,
            "OW_CONTEXT": str(context),
            # Without internet, each start warns about every model of its catalog.
            "RUST_LOG": "error",
            "TZ": tz,
        },
        "volumes": volumes | {DATA_VOLUME: {"bind": DATA_MOUNT, "mode": "rw"}},
        "devices": [f"{render_node}:{render_node}:rwm"] if render_node else [],
        "device_requests": []
        if render_node
        else [DeviceRequest(device_ids=[str(gpu_index)], capabilities=[["gpu"]])],
        "healthcheck": {
            "test": [
                "CMD-SHELL",
                f"test -e {READY_FILE} && curl -fsS -o /dev/null http://127.0.0.1:{port}/health",
            ],
            "interval": 10 * 10**9,
            "timeout": 5 * 10**9,
            # The first start measures the GPU and prepares the model: some minutes.
            "start_period": 30 * 60 * 10**9,
            "start_interval": 5 * 10**9,
            "retries": 3,
        },
    }
