# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""The autotune runner's operations on OrbitalWindow (#122, ADR 0053): ``autotune_runner.Ops``.

The tests of a run step run in the benchmark image (``bench/load.py``) on the AI session's
network, as HumanEval+ does, so OrbitalWindow itself never joins that network. Their results are in
``$OW_ROOT/state/autotune/<run>/<step>/results.json``.
"""

import contextlib
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import docker

from . import aisession, benchmarks
from .aisession import SessionChoice, SessionState
from .autotune_runner import LoadTestError, LoadTestResult
from .models import HF_META_DIR
from .users import ValidationError

if TYPE_CHECKING:
    from .service import Service

log = logging.getLogger(__name__)

TESTS = "ow-autotune-tests"
ACTOR = "autotune"
MOUNT = "/out"


class AutotuneOps:
    def __init__(self, service: Service, client: docker.DockerClient) -> None:
        """Create the operations.

        Args:
            service: The service (models, downloads, AI session, benchmarks, settings).
            client: Docker client, for the tests' container.
        """
        self._svc = service
        self._client = client

    # --- downloads ---------------------------------------------------------------------------

    def queue_download(self, repo: str, revision: str, model_file: str) -> int:
        """Queue the download of one GGUF quant, at the commit the plan was made for.

        Args:
            repo: The model.
            revision: The plan's commit.
            model_file: The quant's GGUF file.

        Returns:
            The download id.

        Raises:
            ValidationError: When the quant can't be found or does not fit on the disk.
        """
        info = self._svc.hub.inspect(repo, revision, self._svc.hf_token())
        chosen = info.gguf_model(model_file)
        free = self._svc.models.space().free
        if chosen.bytes > free:
            raise ValidationError(
                f"{model_file} needs {chosen.bytes / 1024**3:.1f} GB, {free / 1024**3:.1f} GB is "
                "free."
            )
        download_id = self._svc.downloads.queue(info, ACTOR, chosen)
        self._svc.db.audit(ACTOR, "ai.download", repo, f"{info.revision} {chosen.name}")
        return download_id

    def download(self, download_id: int) -> dict[str, Any] | None:
        return self._svc.db.one("SELECT * FROM model_downloads WHERE id = ?", [download_id])

    def cancel_download(self, download_id: int) -> None:
        self._svc.downloads.cancel(download_id)

    # --- the AI session ----------------------------------------------------------------------

    def _gpu(self) -> Any:
        """Return the GPU the session runs on: the one with the most memory, as the plan used."""
        gpus = self._svc.gpus.stats()
        if not gpus:
            raise ValidationError("The GPU's numbers are missing.")
        return max(gpus, key=lambda gpu: gpu.mem_total)

    def start(self, run: dict[str, Any], step: dict[str, Any]) -> None:
        """Stop the AI session and start it with the step's settings.

        Args:
            run: The run (its model).
            step: The run step (engine, backend, GGUF file, tokens per session, sessions).
        """
        svc = self._svc
        if svc.ai.state().status in ("starting", "running", "failed"):
            svc.ai.stop()
        choice = SessionChoice(
            step["engine"], step["backend"], step["model_file"], step["sessions"]
        )
        gpu = self._gpu()
        share = 0.0
        if step["engine"] == "vllm":
            model = svc._local_model(run["repo"])
            estimate = svc._estimate(model, step["tokens"], choice)
            share = min(max(round((estimate.total / gpu.mem_total + 0.1) * 20) / 20, 0.3), 0.9)
        svc.start_ai_session(ACTOR, run["repo"], gpu.index, step["tokens"], share, choice)

    def session(self) -> SessionState:
        return self._svc.ai.state()

    def gpu_used(self) -> int | None:
        try:
            return int(self._gpu().mem_used)
        except ValidationError:
            return None

    # --- the tests ---------------------------------------------------------------------------

    def folder(self, run_id: int, step_id: int) -> Path:
        """Return the folder of a run step's test results.

        Args:
            run_id: The run.
            step_id: The step.

        Returns:
            ``state/autotune/<run>/<step>``.
        """
        return self._svc.settings.state_dir / "autotune" / str(run_id) / str(step_id)

    def launch_tests(self, run: dict[str, Any], step: dict[str, Any]) -> None:
        """Start ``bench/load.py`` against the running session.

        Args:
            run: The run (its model).
            step: The run step (tokens per session, sessions).
        """
        folder = self.folder(run["id"], step["id"])
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "results.json").unlink(missing_ok=True)
        self.stop_tests()
        self._svc.benchmarks.ensure_image()
        base_url = f"http://{aisession.CONTAINER}:{aisession.PORT}/v1"
        self._client.containers.run(
            benchmarks.BENCH_IMAGE,
            [
                "python",
                "/opt/bench/load.py",
                run["repo"],
                base_url,
                str(step["sessions"]),
                str(step["tokens"]),
                MOUNT,
            ],
            name=TESTS,
            detach=True,
            user=f"{os.getuid()}:{os.getuid()}",
            environment={"OPENAI_API_KEY": self._svc.ai_api_key(), "HOME": "/tmp"},
            volumes={str(folder): {"bind": MOUNT, "mode": "rw"}},
            network=aisession.NETWORK,
            labels={"ow.managed": "true", "ow.role": "autotune", "ow.autotune": str(run["id"])},
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            pids_limit=256,
            mem_limit="2g",
        )

    def tests(self, step: dict[str, Any]) -> LoadTestResult | None:
        """Return the tests' result once their container has stopped.

        Args:
            step: The run step.

        Returns:
            The result, or None while the tests run.

        Raises:
            LoadTestError: When the container is gone or ended without a result.
        """
        try:
            container = self._client.containers.get(TESTS)
        except docker.errors.NotFound:
            raise LoadTestError("The tests stopped unexpectedly.") from None
        container.reload()
        if container.status in ("created", "running"):
            return None
        code = container.attrs.get("State", {}).get("ExitCode", -1)
        output = container.logs(tail=20).decode(errors="replace").strip()
        container.remove(force=True)
        path = self.folder(step["run_id"], step["id"]) / "results.json"
        try:
            data = json.loads(path.read_text())
        except OSError, ValueError:
            raise LoadTestError(output[-1000:] or f"exit code {code}") from None
        return LoadTestResult(
            errors=int(data.get("errors", 0)),
            error=str(data.get("error", "")),
            first_word_seconds=data.get("first_word_seconds"),
            session_tokens_per_second=data.get("session_tokens_per_second"),
            total_tokens_per_second=data.get("total_tokens_per_second"),
        )

    def stop_tests(self) -> None:
        with contextlib.suppress(docker.errors.NotFound):
            self._client.containers.get(TESTS).remove(force=True)

    # --- HumanEval+ --------------------------------------------------------------------------

    def queue_humaneval(self, repo: str) -> int:
        return self._svc.benchmarks.queue(repo, "humaneval", ACTOR)

    def benchmark(self, bench_id: int) -> dict[str, Any] | None:
        return self._svc.db.one("SELECT * FROM benchmarks WHERE id = ?", [bench_id])

    def cancel_benchmark(self, bench_id: int) -> None:
        self._svc.benchmarks.cancel(bench_id)

    # --- the end -----------------------------------------------------------------------------

    def keep_quant(self, repo: str, model_file: str, downloaded: list[str]) -> list[str]:
        """Delete the quants that the run downloaded and that did not win.

        A quant that was on the server before the run always stays (#122).

        Args:
            repo: The model.
            model_file: The winning quant's GGUF file; "" when no GGUF quant won.
            downloaded: The files the run downloaded.

        Returns:
            The deleted quants' files (the first file of each).
        """
        model = self._svc._local_model(repo)
        deleted = []
        for quant in model.ggufs:
            if quant.name == model_file or quant.name not in downloaded:
                continue
            for name in quant.files:
                (model.path / name).unlink(missing_ok=True)
                meta = model.path / HF_META_DIR / "huggingface" / "download"
                for suffix in (".metadata", ".lock"):
                    (meta / f"{name}{suffix}").unlink(missing_ok=True)
                parent = (model.path / name).parent
                if parent != model.path:  # a split model's folder, when it is now empty
                    with contextlib.suppress(OSError):
                        parent.rmdir()
            deleted.append(quant.name)
            self._svc.db.audit(ACTOR, "ai.model.delete", repo, quant.name)
        return deleted

    def apply(self, run: dict[str, Any], step: dict[str, Any]) -> None:
        """Make the best step's settings the AI settings, and start the AI session with them.

        Args:
            run: The run.
            step: The best run step.
        """
        svc = self._svc
        values: dict[str, Any] = {"ai_engine": step["engine"]}
        if svc.desktops.gpu_vendor().value == "amd" and step["backend"] in aisession.AMD_BACKENDS:
            values["amd_backend"] = step["backend"]
        svc.update_settings(ACTOR, values)
        svc.db.set_setting("ai_users", str(step["sessions"]))
        svc.db.audit(ACTOR, "ai.users", detail=str(step["sessions"]))
        if step["engine"] == "llamacpp" and step["model_file"]:
            # The folder can keep other quants: a start from the AI page loads this one.
            svc._local_model(run["repo"]).choose_gguf(step["model_file"])
        self.start(run, step)
