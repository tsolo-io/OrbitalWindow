# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""The autotune runner's steps, with fake operations (#122, ADR 0053)."""

from typing import Any

import pytest

from orbitalwindow import autotune
from orbitalwindow.aisession import SessionState
from orbitalwindow.autotune_runner import Autotuner, LoadTestError, LoadTestResult
from orbitalwindow.users import ValidationError

REPO = "u/M-GGUF"


class FakeOps:
    """Records what the runner asks; downloads, sessions, tests and benchmarks end on demand."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.downloads: dict[int, dict[str, Any]] = {}
        self.state = SessionState("stopped")
        self.results: dict[int, Any] = {}  # step id -> LoadTestResult or LoadTestError
        self.benchmarks: dict[int, dict[str, Any]] = {}
        self.start_error = ""
        self.files = ["m-Q4_K_M.gguf"]  # GGUF quants in the model folder
        self.no_mtp = ""  # why the best option can't draft

    def queue_download(self, repo, revision, model_file):
        download_id = len(self.downloads) + 1
        self.downloads[download_id] = {"status": "running", "error": "", "file": model_file}
        self.calls.append(("download", model_file))
        return download_id

    def download(self, download_id):
        return self.downloads[download_id]

    def cancel_download(self, download_id):
        self.calls.append(("cancel_download", download_id))
        self.downloads[download_id]["status"] = "cancelled"

    def start(self, run, step):
        if self.start_error:
            raise ValidationError(self.start_error)
        self.calls.append(("start", step["backend"], step["model_file"], step["tokens"]))
        self.state = SessionState("starting", repo=run["repo"])

    def session(self):
        return self.state

    def gpu_used(self):
        return 20 * 1024**3

    def host_used(self):
        return 6 * 1024**3

    def launch_tests(self, run, step):
        self.calls.append(("tests", step["id"]))

    def tests(self, step):
        result = self.results.get(step["id"])
        if isinstance(result, Exception):
            raise result
        return result

    def stop_tests(self):
        self.calls.append(("stop_tests",))

    def mtp_problem(self, run, step):
        self.calls.append(("mtp", step["backend"], step["model_file"]))
        return self.no_mtp

    def queue_humaneval(self, repo):
        bench_id = len(self.benchmarks) + 1
        self.benchmarks[bench_id] = {"status": "generating", "plus_score": None, "error": ""}
        return bench_id

    def benchmark(self, bench_id):
        return self.benchmarks[bench_id]

    def cancel_benchmark(self, bench_id):
        self.calls.append(("cancel_benchmark", bench_id))

    def keep_quant(self, repo, model_file, downloaded):
        gone = [f for f in self.files if f != model_file and f in downloaded]
        self.files = [f for f in self.files if f not in gone]
        self.calls.append(("keep", model_file))
        return gone

    def apply(self, run, step):
        self.calls.append(("apply", step["backend"], step["model_file"]))


@pytest.fixture
def run(service):
    """An approved plan like the office server's: Q4_K_M on the server, Q6_K to download."""
    service.settings.models_dir.mkdir(parents=True, exist_ok=True)
    plan = autotune.Plan(
        "coding",
        2,
        REPO,
        "abc",
        (
            autotune.Step("run", "a", 60, option=option("rocm", "Q4_K_M")),
            autotune.Step("run", "b", 60, option=option("vulkan", "Q4_K_M")),
            autotune.Step("download", "c", 60, 27, "Q6_K", "m-Q6_K.gguf"),
            autotune.Step("run", "d", 60, option=option("rocm", "Q6_K")),
            autotune.Step("finish", "e", 60),
        ),
    )
    run_id = service.db.scalar(
        "INSERT INTO autotune_runs (repo, revision, task_type, sessions, status, created_by) "
        "VALUES (?, 'abc', 'coding', 2, 'queued', 'boss') RETURNING id",
        [REPO],
    )
    for position, step in enumerate(plan.steps):
        o = step.option
        service.db.execute(
            "INSERT INTO autotune_steps (run_id, position, kind, text, quant, model_file, engine, "
            "backend, tokens, sessions) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                run_id,
                position,
                step.kind,
                step.text,
                o.quant if o else step.quant,
                o.model_file if o else step.model_file,
                o.engine if o else "",
                o.backend if o else "",
                o.tokens if o else None,
                o.sessions if o else None,
            ],
        )
    return run_id


def option(backend: str, quant: str) -> autotune.Option:
    return autotune.Option("llamacpp", backend, quant, f"m-{quant}.gguf", 20 * 1024**3, 131_072, 2)


def steps(service, run_id):
    return service.db.all(
        "SELECT * FROM autotune_steps WHERE run_id = ? ORDER BY position", [run_id]
    )


def result(tps: float, errors: int = 0) -> LoadTestResult:
    error = "Context size has been exceeded" if errors else ""
    return LoadTestResult(errors, error, 3.0, tps, tps * 2)


def pass_run_step(tuner, ops, step_id, tps, plus, errors=0):
    """Drive one run step: the model starts, the tests end, HumanEval+ ends."""
    tuner.step()  # start
    ops.state = SessionState("running", repo=REPO)
    tuner.step()  # ready: tests start
    ops.results[step_id] = result(tps, errors)
    tuner.step()  # tests done: HumanEval+ queued (or rejected)
    if errors:
        return
    bench_id = max(ops.benchmarks)
    ops.benchmarks[bench_id] |= {"status": "done", "plus_score": plus}
    tuner.step()  # HumanEval+ done


def test_full_run(service, run):
    """Each step in order; the best passes the limits, the loser's quant goes, the best starts."""
    ops = FakeOps()
    tuner = Autotuner(service.db, ops)
    ids = [step["id"] for step in steps(service, run)]
    pass_run_step(tuner, ops, ids[0], tps=40.0, plus=0.85)  # ROCm Q4
    pass_run_step(tuner, ops, ids[1], tps=55.0, plus=0.875)  # Vulkan Q4: fastest
    tuner.step()  # queue the download
    ops.downloads[1]["status"] = "done"
    ops.files.append("m-Q6_K.gguf")
    tuner.step()
    pass_run_step(tuner, ops, ids[3], tps=45.0, plus=0.88)  # Q6: best quality, within 1 point
    tuner.step()  # finish
    done = steps(service, run)
    assert [s["status"] for s in done] == ["done"] * 5
    assert done[0]["gpu_bytes"] == 20 * 1024**3 and done[0]["first_word_seconds"] == 3.0
    assert done[1]["plus_score"] == 0.875 and done[1]["benchmark_id"] == 2
    row = service.db.one("SELECT * FROM autotune_runs WHERE id = ?", [run])
    # 0.875 is within 1 point of 0.88, and Vulkan Q4 is the fastest.
    assert (row["status"], row["best_step"], row["error"]) == ("done", ids[1], "")
    assert ops.files == ["m-Q4_K_M.gguf"]
    assert done[4]["error"] == "Deleted: m-Q6_K.gguf."
    assert ops.calls[-1] == ("apply", "vulkan", "m-Q4_K_M.gguf")
    assert ("start", "rocm", "m-Q4_K_M.gguf", 131_072) in ops.calls


def test_an_old_run_of_a_benchmark_keeps_its_files(service, run):
    """An upgrade interrupted a run of the old Run button: it ends, and deletes nothing (#130)."""
    service.db.execute("UPDATE autotune_runs SET benchmark_id = 1 WHERE id = ?", [run])
    service.db.execute(
        "UPDATE autotune_steps SET status = 'done' WHERE run_id = ? AND kind = 'run'", [run]
    )
    ops = FakeOps()
    tuner = Autotuner(service.db, ops)
    tuner.step()  # queue the download
    ops.downloads[1]["status"] = "done"
    ops.files.append("m-Q6_K.gguf")
    tuner.step()
    tuner.step()  # finish
    row = service.db.one("SELECT * FROM autotune_runs WHERE id = ?", [run])
    assert (row["status"], row["best_step"]) == ("done", None)
    assert "press Load" in row["error"]
    assert ops.files == ["m-Q4_K_M.gguf", "m-Q6_K.gguf"]
    assert ops.calls == [("download", "m-Q6_K.gguf")]


@pytest.mark.parametrize("basalt_wins", [True, False])
def test_a_step_with_its_own_repository(service, run, basalt_wins):
    """A Basalt step downloads, runs and starts its own repository; losers go from both."""
    ops = FakeOps()
    seen = []
    monitor = {
        "queue_download": lambda repo, revision, file: seen.append((repo, revision, file)),
        "launch_tests": lambda run, step: seen.append(("tests", run["repo"])),
        "queue_humaneval": lambda repo: seen.append(("humaneval", repo)),
        "keep_quant": lambda repo, file, files: seen.append(("keep", repo, file, files)),
        "apply": lambda run, step: seen.append(("apply", run["repo"], run["revision"])),
    }
    for name, record in monitor.items():
        original = getattr(ops, name)
        setattr(ops, name, lambda *a, o=original, r=record: (r(*a), o(*a))[1])
    ids = [step["id"] for step in steps(service, run)]
    # The download and the last run become Basalt's; the first runs passed before.
    service.db.execute(
        "UPDATE autotune_steps SET repo = 'j/M-Basalt', revision = 'def', "
        "model_file = 'M-NVFP4.basalt', backend = 'basalt' WHERE id IN (?, ?)",
        [ids[2], ids[3]],
    )
    service.db.execute(
        "UPDATE autotune_steps SET status = 'done', errors = 0, plus_score = 0.85, "
        "session_tokens_per_second = 40 WHERE id IN (?, ?)",
        [ids[0], ids[1]],
    )
    tuner = Autotuner(service.db, ops)
    tuner.step()
    ops.downloads[1]["status"] = "done"
    tuner.step()
    tuner.step()  # start
    assert ops.state.repo == "j/M-Basalt"
    ops.state = SessionState("running", repo="j/M-Basalt")
    tuner.step()
    ops.results[ids[3]] = result(90.0 if basalt_wins else 20.0)
    tuner.step()
    ops.benchmarks[1] |= {"status": "done", "plus_score": 0.85}
    tuner.step()
    tuner.step()  # finish
    basalt = ("j/M-Basalt", "def")
    assert seen == [
        (*basalt, "M-NVFP4.basalt"),
        ("tests", "j/M-Basalt"),
        ("humaneval", "j/M-Basalt"),
        ("keep", "j/M-Basalt", "M-NVFP4.basalt" if basalt_wins else "", ["M-NVFP4.basalt"]),
        ("apply", *(basalt if basalt_wins else (REPO, "abc"))),
    ]


def test_quality_beats_speed_beyond_one_point(service, run):
    """The fastest option loses when its HumanEval+ is more than 1 point below the best."""
    ops = FakeOps()
    tuner = Autotuner(service.db, ops)
    ids = [step["id"] for step in steps(service, run)]
    pass_run_step(tuner, ops, ids[0], tps=40.0, plus=0.80)
    pass_run_step(tuner, ops, ids[1], tps=55.0, plus=0.80)
    tuner.step()
    ops.downloads[1]["status"] = "done"
    tuner.step()
    pass_run_step(tuner, ops, ids[3], tps=30.0, plus=0.88)
    tuner.step()
    row = service.db.one("SELECT * FROM autotune_runs WHERE id = ?", [run])
    assert row["best_step"] == ids[3]
    assert ops.calls[-1] == ("apply", "rocm", "m-Q6_K.gguf")


def test_load_test_errors_reject_the_option(service, run):
    """An option whose sessions fail cannot win, and its HumanEval+ does not run (#120)."""
    ops = FakeOps()
    tuner = Autotuner(service.db, ops)
    ids = [step["id"] for step in steps(service, run)]
    pass_run_step(tuner, ops, ids[0], tps=99.0, plus=0.9, errors=2)
    first = steps(service, run)[0]
    assert first["status"] == "rejected" and first["errors"] == 2
    assert first["error"].startswith("2 requests failed in the load test: Context size")
    assert not ops.benchmarks


def test_failures_do_not_stop_the_run(service, run):
    """A model that does not start, failed tests and a failed download each fail one step only."""
    ops = FakeOps()
    tuner = Autotuner(service.db, ops)
    ids = [step["id"] for step in steps(service, run)]
    ops.start_error = "Unknown GPU."
    tuner.step()
    ops.start_error = ""
    tuner.step()  # second run step starts
    ops.state = SessionState("running", repo=REPO)
    tuner.step()
    ops.results[ids[1]] = LoadTestError("exit code 1")
    tuner.step()
    tuner.step()  # download
    ops.downloads[1] |= {"status": "failed", "error": "No space left on device"}
    tuner.step()
    tuner.step()  # finish: nothing passed
    status = [(s["status"], s["error"][:30]) for s in steps(service, run)]
    assert status[0] == ("failed", "The model could not start: Unk")
    assert status[1] == ("failed", "The tests failed: exit code 1")
    assert status[2] == ("failed", "No space left on device")
    assert status[3] == ("cancelled", "The download failed.")
    row = service.db.one("SELECT * FROM autotune_runs WHERE id = ?", [run])
    assert (row["status"], row["best_step"]) == ("done", None)
    assert row["error"] == "No option passed the tests."
    assert not any(c[0] in ("keep", "apply") for c in ops.calls)  # nothing came, nothing goes


def test_cancel_keeps_the_results_so_far(service, run):
    """A cancel stops the current step, skips the rest, and finishes with what was tested."""
    ops = FakeOps()
    tuner = Autotuner(service.db, ops)
    ids = [step["id"] for step in steps(service, run)]
    pass_run_step(tuner, ops, ids[0], tps=40.0, plus=0.85)
    tuner.step()  # second step starts
    ops.state = SessionState("running", repo=REPO)
    tuner.step()  # its tests run
    service.cancel_autotune("boss", run)
    tuner.step()
    assert ("stop_tests",) in ops.calls
    row = service.db.one("SELECT * FROM autotune_runs WHERE id = ?", [run])
    assert (row["status"], row["best_step"]) == ("cancelled", ids[0])
    assert [s["status"] for s in steps(service, run)] == [
        "done",
        "cancelled",
        "cancelled",
        "cancelled",
        "done",
    ]
    assert ops.calls[-1] == ("apply", "rocm", "m-Q4_K_M.gguf")


def test_a_model_that_never_gets_ready(service, run):
    ops = FakeOps()
    tuner = Autotuner(service.db, ops)
    tuner.step()
    ops.state = SessionState("failed", repo=REPO, error="out of memory")
    tuner.step()
    first = steps(service, run)[0]
    assert first["status"] == "failed"
    assert first["error"] == "The model could not start: out of memory"


def test_choose_best_limits():
    """Unfinished, failing, too short or untested steps never win."""
    task = autotune.TASK_TYPES["coding"]
    base = {
        "kind": "run",
        "status": "done",
        "errors": 0,
        "tokens": 131_072,
        "plus_score": 0.8,
        "session_tokens_per_second": 10.0,
    }
    assert autotune.choose_best([], task) is None
    for change in (
        {"status": "rejected"},
        {"errors": 1},
        {"tokens": 32_768},
        {"plus_score": None},
        {"session_tokens_per_second": None},
    ):
        assert autotune.choose_best([base | change], task) is None
    assert autotune.choose_best([base], task) == base


def test_choose_best_by_priority():
    """Quick takes the fastest within 1 point; Quality the highest score, then the fastest."""
    task = autotune.TASK_TYPES["coding"]
    small, large, large_slow = (
        {
            "kind": "run",
            "status": "done",
            "errors": 0,
            "tokens": 131_072,
            "plus_score": score,
            "session_tokens_per_second": speed,
        }
        for score, speed in ((0.875, 50.0), (0.88, 9.0), (0.88, 4.0))
    )
    options = [large_slow, small, large]
    assert autotune.choose_best(options, task) is small
    assert autotune.choose_best(options, task, "quality") is large


def test_a_quality_run_keeps_the_slow_winner(service, run):
    """The runner uses the priority of the run, and stores the system memory that was used."""
    service.db.execute("UPDATE autotune_runs SET priority = 'quality' WHERE id = ?", [run])
    ops = FakeOps()
    tuner = Autotuner(service.db, ops)
    ids = [step["id"] for step in steps(service, run)]
    pass_run_step(tuner, ops, ids[0], tps=4.0, plus=0.805)
    pass_run_step(tuner, ops, ids[1], tps=55.0, plus=0.80)
    tuner.step()
    ops.downloads[1]["status"] = "failed"
    tuner.step()
    tuner.step()
    row = service.db.one("SELECT * FROM autotune_runs WHERE id = ?", [run])
    assert row["best_step"] == ids[0]
    assert steps(service, run)[0]["host_used_bytes"] == 6 * 1024**3


def add_mtp_step(service, run_id) -> int:
    """Put an MTP step before the finish step, as a plan does; return its id."""
    service.db.execute(
        "UPDATE autotune_steps SET position = 5 WHERE run_id = ? AND kind = 'finish'", [run_id]
    )
    return service.db.scalar(
        "INSERT INTO autotune_steps (run_id, position, kind, text) VALUES (?, 4, 'mtp', 'm') "
        "RETURNING id",
        [run_id],
    )


def run_to_mtp(service, run_id, ops):
    """Drive the run steps of the plan; Vulkan Q4_K_M is the best of them."""
    tuner = Autotuner(service.db, ops)
    ids = [step["id"] for step in steps(service, run_id)]
    pass_run_step(tuner, ops, ids[0], tps=40.0, plus=0.875)
    pass_run_step(tuner, ops, ids[1], tps=55.0, plus=0.875)
    tuner.step()
    ops.downloads[1]["status"] = "done"
    tuner.step()
    pass_run_step(tuner, ops, ids[3], tps=45.0, plus=0.875)
    return tuner


@pytest.mark.parametrize(("tps", "wins"), [(70.0, True), (47.0, False)])
def test_the_best_option_runs_again_with_drafting(service, run, tps, wins):
    """Only the best option is tested with MTP; it wins only when it is faster (#141)."""
    mtp_id = add_mtp_step(service, run)
    ops = FakeOps()
    tuner = run_to_mtp(service, run, ops)
    tuner.step()  # choose the option
    step = service.db.one("SELECT * FROM autotune_steps WHERE id = ?", [mtp_id])
    assert (step["kind"], step["mtp"], step["status"]) == ("run", True, "planned")
    assert (step["backend"], step["model_file"], step["tokens"]) == (
        "vulkan",
        "m-Q4_K_M.gguf",
        131_072,
    )
    pass_run_step(tuner, ops, mtp_id, tps=tps, plus=0.875)
    tuner.step()  # finish
    row = service.db.one("SELECT * FROM autotune_runs WHERE id = ?", [run])
    assert row["status"] == "done"
    assert (row["best_step"] == mtp_id) is wins
    assert ops.calls[-1] == ("apply", "vulkan", "m-Q4_K_M.gguf")


@pytest.mark.parametrize("best", ["other engine", "no room", "none"])
def test_drafting_is_skipped_with_a_reason(service, run, best):
    """Without a llama.cpp winner that can draft, the step is skipped and the run finishes."""
    mtp_id = add_mtp_step(service, run)
    ops = FakeOps()
    ops.no_mtp = "no room" if best == "no room" else ""
    tuner = run_to_mtp(service, run, ops)
    if best == "other engine":
        service.db.execute("UPDATE autotune_steps SET engine = 'magnitude' WHERE kind = 'run'")
    if best == "none":
        service.db.execute("UPDATE autotune_steps SET status = 'failed' WHERE kind = 'run'")
    tuner.step()
    step = service.db.one("SELECT * FROM autotune_steps WHERE id = ?", [mtp_id])
    assert (step["kind"], step["status"]) == ("mtp", "cancelled")
    expected = {"other engine": "not llama.cpp", "no room": "no room", "none": "No option passed"}
    assert expected[best] in step["error"]
    tuner.step()  # finish
    assert service.db.scalar("SELECT status FROM autotune_runs WHERE id = ?", [run]) == "done"
