# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Run approved autotune plans, one step at a time (#122, ADR 0053).

A worker thread looks at the database every few seconds, as the benchmark worker does. One run
is active at a time; its steps go in order:

- **download**: queue the quant's download and wait for it.
- **run**: start the AI session with the option's settings, wait until the model is ready, run
  the tests (``bench/load.py``: first word, load, speed), then HumanEval+ as a normal benchmark.
  A step whose load test fails is ``rejected``: it cannot win, and HumanEval+ is not run.
- **mtp**: when the best option so far is llama.cpp with a model that has MTP layers, become a
  run step with its settings and drafting (#141). Otherwise it is skipped, and says why.
- **finish**: choose the best step (``autotune.choose_best``), delete the GGUF quants that did not
  win, and start the best option with its settings, which become the AI settings.

A failed step does not stop the run: the next one starts. A cancelled run stops its current step,
skips the others and still finishes, so the results so far count and the losers are deleted.

The worker does its work through ``Ops``: the service gives the real one, tests a fake.
"""

import contextlib
import logging
import threading
from dataclasses import dataclass
from typing import Any, Protocol

from . import autotune
from .aisession import SessionState
from .db import Database
from .users import ValidationError

log = logging.getLogger(__name__)

POLL_SECONDS = 3.0
START_TIMEOUT_SECONDS = 45 * 60
OLD_RUN_ENDED = (
    "Autotune no longer starts the model of a benchmark. The downloaded files are kept: press Load "
    "on the benchmark."
)
ACTIVE_STEP = ("planned", "running")


class LoadTestError(Exception):
    """The tests of a run step could not run to the end."""


@dataclass(frozen=True)
class LoadTestResult:
    errors: int
    error: str
    first_word_seconds: float | None
    session_tokens_per_second: float | None
    total_tokens_per_second: float | None


class Ops(Protocol):
    """What the runner needs from the rest of OrbitalWindow."""

    def queue_download(self, repo: str, revision: str, model_file: str) -> int:
        """Queue the download of one GGUF quant; return the download id."""

    def download(self, download_id: int) -> dict[str, Any] | None:
        """Return the download's row."""

    def cancel_download(self, download_id: int) -> None:
        """Cancel a waiting or running download."""

    def start(self, run: dict[str, Any], step: dict[str, Any]) -> None:
        """Stop the AI session and start it with the step's settings (ValidationError if not)."""

    def session(self) -> SessionState:
        """Return the AI session's state."""

    def gpu_used(self) -> int | None:
        """Return the GPU memory in use now, in bytes."""

    def host_used(self) -> int | None:
        """Return the system memory that the AI session uses now, in bytes."""

    def launch_tests(self, run: dict[str, Any], step: dict[str, Any]) -> None:
        """Start the tests of a run step (``bench/load.py``)."""

    def tests(self, step: dict[str, Any]) -> LoadTestResult | None:
        """Return the tests' result; None while they run. LoadTestError when they failed."""

    def stop_tests(self) -> None:
        """Stop the tests if they run."""

    def mtp_problem(self, run: dict[str, Any], step: dict[str, Any]) -> str:
        """Say why a run step's option can't run with drafting (MTP); empty when it can."""

    def queue_humaneval(self, repo: str) -> int:
        """Queue HumanEval+ on the running session; return the benchmark id."""

    def benchmark(self, bench_id: int) -> dict[str, Any] | None:
        """Return the benchmark's row."""

    def cancel_benchmark(self, bench_id: int) -> None:
        """Cancel a waiting or running benchmark."""

    def keep_quant(self, repo: str, model_file: str, downloaded: list[str]) -> list[str]:
        """Delete the GGUF quants of a model folder except one; return the deleted files.

        With an empty ``model_file`` (no GGUF quant won), delete only the ``downloaded`` ones.
        """

    def apply(self, run: dict[str, Any], step: dict[str, Any]) -> None:
        """Save the step's settings as the AI settings and start the AI session with them."""


def _with_model(run: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    """Return a run with the model of one of its steps, which can have its own repository (#95).

    Args:
        run: The run.
        step: The step; an empty ``repo`` means the model of the run.

    Returns:
        The run, with the ``repo`` and the ``revision`` to use for the step.
    """
    if not step["repo"]:
        return run
    return run | {"repo": step["repo"], "revision": step["revision"]}


class Autotuner:
    def __init__(self, db: Database, ops: Ops) -> None:
        """Create the worker; call ``start`` to run it.

        Args:
            db: The database (``autotune_runs`` and ``autotune_steps``).
            ops: The operations on the rest of OrbitalWindow.
        """
        self._db = db
        self._ops = ops
        self._stop = threading.Event()
        self._wake = threading.Event()

    def start(self) -> None:
        """Start the worker thread."""
        threading.Thread(target=self._run, name="ow-autotune", daemon=True).start()

    def stop(self) -> None:
        """Ask the worker to stop; a running step goes on when the service starts again."""
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        """Look at the runs now (after an approval or a cancel)."""
        self._wake.set()

    def _run(self) -> None:
        """Do steps until stopped (the worker thread)."""
        while not self._stop.is_set():
            try:
                self.step()
            except Exception:
                log.exception("autotune worker failed")
            self._wake.wait(POLL_SECONDS)
            self._wake.clear()

    # --- the state machine -------------------------------------------------------------------

    def step(self) -> None:
        """Do one round of work on the active run, or start the next approved one."""
        run = self._db.one(
            "SELECT * FROM autotune_runs WHERE status IN ('running', 'cancelling') ORDER BY id "
            "LIMIT 1"
        ) or self._db.one("SELECT * FROM autotune_runs WHERE status = 'queued' ORDER BY id LIMIT 1")
        if run is None:
            return
        if run["status"] == "queued":
            self._db.execute(
                "UPDATE autotune_runs SET status = 'running', started_at = now() WHERE id = ?",
                [run["id"]],
            )
            run = run | {"status": "running"}
        if run["status"] == "cancelling":
            self._cancel(run)
        step = self._db.one(
            "SELECT * FROM autotune_steps WHERE run_id = ? AND status IN ('planned', 'running') "
            "ORDER BY position LIMIT 1",
            [run["id"]],
        )
        if step is not None and step["kind"] != "finish":
            run = _with_model(run, step)
        if step is None:  # a plan always ends with a finish step; this only guards
            self._end(run, None, "The run has no steps left.")
        elif step["kind"] == "download":
            self._download(run, step)
        elif step["kind"] == "run":
            self._run_step(run, step)
        elif step["kind"] == "mtp":
            self._choose_mtp(run, step)
        else:
            self._finish(run, step)

    def _download(self, run: dict[str, Any], step: dict[str, Any]) -> None:
        """Queue a download, or follow it."""
        if step["status"] == "planned":
            try:
                download_id = self._ops.queue_download(
                    run["repo"], run["revision"], step["model_file"]
                )
            except ValidationError as exc:
                self._fail_download(run, step, str(exc))
                return
            self._set(step, status="running", download_id=download_id, started_at="now")
            return
        row = self._ops.download(step["download_id"])
        status = row["status"] if row else "failed"
        if status == "done":
            self._set(step, status="done", finished_at="now")
        elif status in ("failed", "cancelled"):
            self._fail_download(run, step, (row or {}).get("error") or f"The download {status}.")

    def _fail_download(self, run: dict[str, Any], step: dict[str, Any], error: str) -> None:
        """Fail a download step and the run steps of its quant: they have nothing to load."""
        self._set(step, status="failed", error=error[-1500:], finished_at="now")
        self._db.execute(
            "UPDATE autotune_steps SET status = 'cancelled', error = 'The download failed.' "
            "WHERE run_id = ? AND kind = 'run' AND model_file = ? AND status = 'planned'",
            [run["id"], step["model_file"]],
        )

    def _run_step(self, run: dict[str, Any], step: dict[str, Any]) -> None:
        """Start an option, test it, then run HumanEval+ on it."""
        if step["status"] == "planned":
            self._set(step, status="running", phase="starting", started_at="now")
            try:
                self._ops.start(run, step)
            except ValidationError as exc:
                self._fail(step, f"The model could not start: {exc}")
            return
        if step["phase"] == "starting":
            state = self._ops.session()
            if state.status == "running" and state.repo == run["repo"]:
                used = self._ops.gpu_used()
                self._ops.launch_tests(run, step)
                self._set(step, phase="tests", gpu_bytes=used)
            elif state.status == "failed":
                self._fail(step, f"The model could not start: {state.error[-1000:]}")
            elif state.status == "stopped" or self._seconds(step) > START_TIMEOUT_SECONDS:
                self._fail(step, "The model did not become ready.")
            return
        if step["phase"] == "tests":
            try:
                result = self._ops.tests(step)
            except LoadTestError as exc:
                self._fail(step, f"The tests failed: {exc}")
                return
            if result is None:
                return
            values = {
                "errors": result.errors,
                "first_word_seconds": result.first_word_seconds,
                "session_tokens_per_second": result.session_tokens_per_second,
                "total_tokens_per_second": result.total_tokens_per_second,
                "host_used_bytes": self._ops.host_used(),  # after the load test: at its fullest
            }
            if result.errors:
                failed = f"{result.errors} requests failed in the load test: {result.error}"
                self._set(step, **values, status="rejected", error=failed, finished_at="now")
                return
            try:
                bench_id = self._ops.queue_humaneval(run["repo"])
            except ValidationError as exc:
                self._set(step, **values)
                self._fail(step, f"HumanEval+ could not start: {exc}")
                return
            self._set(step, **values, phase="humaneval", benchmark_id=bench_id)
            return
        bench = self._ops.benchmark(step["benchmark_id"])
        status = bench["status"] if bench else "failed"
        if status == "done":
            self._set(step, status="done", plus_score=bench["plus_score"], finished_at="now")
        elif status in ("failed", "cancelled"):
            self._fail(step, f"HumanEval+ {status}: {(bench or {}).get('error', '')}"[:1500])

    def _choose_mtp(self, run: dict[str, Any], step: dict[str, Any]) -> None:
        """Give the step the settings of the best option so far, with drafting; or skip it."""
        steps = self._db.all(
            "SELECT * FROM autotune_steps WHERE run_id = ? ORDER BY position", [run["id"]]
        )
        best = autotune.choose_best(steps, autotune.TASK_TYPES[run["task_type"]], run["priority"])
        if best is None:
            problem = "No option passed the tests."
        elif best["engine"] != "llamacpp":
            problem = "The best option is not llama.cpp."
        else:
            try:
                problem = self._ops.mtp_problem(_with_model(run, best), best)
            except ValidationError as exc:
                problem = str(exc)
        if best is None or problem:
            self._set(step, status="cancelled", error=problem[:1500], finished_at="now")
            return
        settings = (
            "quant",
            "model_file",
            "engine",
            "backend",
            "image",
            "tokens",
            "sessions",
            "host_bytes",
            "repo",
            "revision",
        )
        self._set(step, kind="run", mtp=True, **{name: best[name] for name in settings})

    def _finish(self, run: dict[str, Any], step: dict[str, Any]) -> None:
        """Choose the best step, delete the losing quants and start the best option."""
        self._set(step, status="running", started_at="now")
        if run["benchmark_id"]:
            # A run of the old Run button (#130) that an upgrade interrupted: it has no test
            # results, so to choose a best option would delete the files that it downloaded.
            self._set(step, status="done", finished_at="now")
            self._end(run, None, OLD_RUN_ENDED)
            return
        steps = self._db.all(
            "SELECT * FROM autotune_steps WHERE run_id = ? ORDER BY position", [run["id"]]
        )
        best = autotune.choose_best(steps, autotune.TASK_TYPES[run["task_type"]], run["priority"])
        # The files that the run downloaded, for each repository that it used.
        downloaded: dict[str, list[str]] = {}
        for item in steps:
            if item["kind"] == "download" and item["status"] == "done":
                repo = _with_model(run, item)["repo"]
                downloaded.setdefault(repo, []).append(item["model_file"])
        winner = _with_model(run, best) if best else None
        deleted: list[str] = []
        try:
            for repo, files in downloaded.items():
                keep = best["model_file"] if winner and winner["repo"] == repo else ""
                deleted += self._ops.keep_quant(repo, keep, files)
            if winner is not None:
                self._ops.apply(winner, best)
        except ValidationError as exc:
            self._set(step, status="failed", error=str(exc)[:1500], finished_at="now")
            self._end(run, best, f"The run could not finish: {exc}")
            return
        note = f"Deleted: {', '.join(deleted)}." if deleted else ""
        self._set(step, status="done", error=note, finished_at="now")
        self._end(run, best, "" if best else "No option passed the tests.")

    def _cancel(self, run: dict[str, Any]) -> None:
        """Stop the current step and skip the others; the finish step still runs."""
        current = self._db.one(
            "SELECT * FROM autotune_steps WHERE run_id = ? AND status = 'running' "
            "AND kind <> 'finish'",
            [run["id"]],
        )
        if current is not None:
            if current["kind"] == "download" and current["download_id"]:
                self._quietly(self._ops.cancel_download, current["download_id"])
            if current["phase"] == "tests":
                self._ops.stop_tests()
            if current["phase"] == "humaneval" and current["benchmark_id"]:
                self._quietly(self._ops.cancel_benchmark, current["benchmark_id"])
        self._db.execute(
            "UPDATE autotune_steps SET status = 'cancelled', finished_at = now() "
            "WHERE run_id = ? AND kind <> 'finish' AND status IN ('planned', 'running')",
            [run["id"]],
        )

    def _end(self, run: dict[str, Any], best: dict[str, Any] | None, error: str) -> None:
        """Mark the run finished: done, or cancelled when it was cancelled."""
        status = "cancelled" if run["status"] == "cancelling" else "done"
        self._db.execute(
            "UPDATE autotune_runs SET status = ?, best_step = ?, error = ?, finished_at = now() "
            "WHERE id = ?",
            [status, best["id"] if best else None, error, run["id"]],
        )

    # --- helpers -----------------------------------------------------------------------------

    def _fail(self, step: dict[str, Any], error: str) -> None:
        self._set(step, status="failed", error=error[:1500], finished_at="now")

    def _set(self, step: dict[str, Any], **values: Any) -> None:
        """Update a step; the value ``"now"`` of a time column means the database's now()."""
        parts, args = [], []
        for name, value in values.items():
            if value == "now" and name.endswith("_at"):
                parts.append(f"{name} = now()")
            else:
                parts.append(f"{name} = ?")
                args.append(value)
        self._db.execute(
            f"UPDATE autotune_steps SET {', '.join(parts)} WHERE id = ?", [*args, step["id"]]
        )

    def _seconds(self, step: dict[str, Any]) -> float:
        return float(
            self._db.scalar(
                "SELECT extract(epoch FROM localtimestamp - started_at) FROM autotune_steps "
                "WHERE id = ?",
                [step["id"]],
            )
            or 0
        )

    @staticmethod
    def _quietly(action: Any, *args: Any) -> None:
        with contextlib.suppress(ValidationError):  # already finished
            action(*args)
