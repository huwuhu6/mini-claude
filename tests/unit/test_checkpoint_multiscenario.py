"""Repeated hard kills and real Shell partial execution, without an API key."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest


def prepare(tmp_path):
    (tmp_path / "workspace").mkdir()
    (tmp_path / "config.yaml").write_text("features:\n  skills: false\n", encoding="utf-8")
    return tmp_path


def effects(base):
    path = base / "effects.jsonl"
    return [json.loads(line)["label"] for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def run_worker(base, action, seam="none", kind="probe", ready=None):
    worker = Path(__file__).with_name("checkpoint_multiscenario_probe.py")
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
        PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    # File streams prevent a surviving Shell child from keeping parent pipes open.
    with (base / (action + ".log")).open("w", encoding="utf-8") as log:
        child = subprocess.Popen([sys.executable, "-B", str(worker), str(base), action, seam, kind],
            stdout=log, stderr=subprocess.STDOUT, env=env)
        try:
            if ready is not None or seam != "none":
                marker = ready or base / (action + "-ready.json")
                deadline = time.monotonic() + 35
                while not marker.exists():
                    if child.poll() is not None:
                        pytest.fail((base / (action + ".log")).read_text(encoding="utf-8"))
                    if time.monotonic() > deadline:
                        pytest.fail("kill boundary not reached: " + str(marker))
                    time.sleep(0.03)
                child.kill()
                child.wait(timeout=10)
                assert child.returncode != 0
                return None
            assert child.wait(timeout=35) == 0, (base / (action + ".log")).read_text(encoding="utf-8")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    return json.loads((base / (action + "-report.json")).read_text(encoding="utf-8"))


@pytest.mark.parametrize("repeat", range(3))
def test_two_committed_crashes_then_completion(tmp_path, repeat):
    base = prepare(tmp_path)
    run_worker(base, "start", "after:1")
    assert effects(base) == ["A"]
    run_worker(base, "resume1", "after:2")
    assert effects(base) == ["A", "B"]
    final = run_worker(base, "resume2")
    assert final["status"] == "completed" and effects(base) == ["A", "B", "C"]
    assert [row["call_id"] for row in final["journal"]] == ["call-0", "call-1", "call-2"]
    messages = final["snapshot"]["messages"]
    assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == ["call-0", "call-1", "call-2"]
    again = run_worker(base, "resume3")
    assert again["requests"] == 0 and effects(base) == ["A", "B", "C"]


@pytest.mark.parametrize("repeat", range(3))
@pytest.mark.parametrize("second_seam,expected", [("before:2", ["A", "B"]), ("running:2", ["A"])])
def test_second_crash_unknown_stays_blocked(tmp_path, repeat, second_seam, expected):
    base = prepare(tmp_path)
    run_worker(base, "start", "after:1")
    run_worker(base, "resume1", second_seam)
    assert effects(base) == expected
    first = run_worker(base, "resume2")
    again = run_worker(base, "resume3")
    for report in (first, again):
        assert report["status"] == "unknown" and "UNKNOWN" in report["error"]
        assert report["requests"] == 0
        assert [r["state"] for r in report["journal"]] == ["COMPLETED", "UNKNOWN", "PREPARED"]
    assert first["journal"] == again["journal"] and effects(base) == expected


def test_user_edit_between_crash_and_resume_is_preserved(tmp_path):
    base = prepare(tmp_path)
    target = base / "workspace/target.txt"
    target.write_text("original", encoding="utf-8")
    run_worker(base, "start", "after:1", "target")
    target.write_text("USER EDIT", encoding="utf-8")
    report = run_worker(base, "resume1", kind="target")
    assert report["error"] and report["requests"] == 0
    assert target.read_text(encoding="utf-8") == "USER EDIT"
    assert effects(base) == ["A"] and report["journal"][1]["state"] == "PREPARED"


def test_shell_child_can_continue_after_agent_death_without_unblocking_run(tmp_path):
    base = prepare(tmp_path)
    workspace = base / "workspace"
    # This child has a bounded lifetime and only writes inside the test workspace.
    (workspace / "partial.py").write_text('''from pathlib import Path
import os, time
p = Path(__file__).parent
(p / "child.pid").write_text(str(os.getpid()))
with (p / "starts.txt").open("a") as f:
    f.write("started\\n")
(p / "first.txt").write_text("first")
deadline = time.monotonic() + 45
while not (p / "release").exists() and time.monotonic() < deadline:
    time.sleep(0.03)
if (p / "release").exists():
    (p / "second.txt").write_text("second")
(p / "child.done").write_text("done")
''', encoding="utf-8")
    try:
        run_worker(base, "start", kind="shell", ready=workspace / "first.txt")
        assert not (workspace / "second.txt").exists()
        first = run_worker(base, "resume1", kind="shell")
        assert first["status"] == "unknown" and first["requests"] == 0
        (workspace / "release").touch()
        deadline = time.monotonic() + 10
        while not (workspace / "child.done").exists() and time.monotonic() < deadline:
            time.sleep(0.03)
        assert (workspace / "second.txt").read_text() == "second"
        again = run_worker(base, "resume2", kind="shell")
        assert again["status"] == "unknown" and again["requests"] == 0
        assert first["journal"] == again["journal"]
        assert effects(base) == []
        assert (workspace / "starts.txt").read_text().splitlines() == ["started"]
    finally:
        (workspace / "release").touch()
