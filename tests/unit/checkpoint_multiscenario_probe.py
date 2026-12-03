"""Fresh-process driver for repeated checkpoint crashes; no paid model."""
import json
import os
from pathlib import Path
import sys
import time

from agent import mini_claude_agent as module
from core.features import FeatureDefinition
from core.runtime_context.preflight import PreflightResult
from core.tools.base_tools import ToolResult
from core.tools.registry import ToolSpec
from test_run_snapshot import MockProvider, calls


def main():
    base, action, seam, kind = Path(sys.argv[1]), *sys.argv[2:5]
    workspace = base / "workspace"
    module.run_preflight = lambda root: PreflightResult("OFFLINE", workspace_root=str(root), workspace_read_write=True)
    module.MiniClaudeAgent._setup_logging = lambda self: None
    module.BackgroundProcessor.start = lambda self: None
    module.configure_primary_provider = lambda *args: None
    agent = module.MiniClaudeAgent(config_path=base / "config.yaml", workspace_root=workspace,
        workspace_confirmed=True, runtime_data_root=base / "runtime")

    def probe(label):
        with (base / "effects.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"label": label, "pid": os.getpid()}) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return ToolResult("actual " + label, effect="APPLIED")

    agent.tool_registry.register(ToolSpec("probe", "Deterministic probe",
        {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}, probe))
    agent.feature_manager.register_feature(FeatureDefinition("probe_feature"))
    agent.feature_manager.register_tool_for_feature("probe", "probe_feature")
    batch = calls("A", "B", "C")
    if kind == "target":
        batch[1] = {"id": "call-1", "type": "function", "function": {
            "name": "write_file", "arguments": json.dumps({"path": "target.txt", "content": "stale overwrite"})}}
    elif kind == "shell":
        import shlex
        import subprocess
        command = subprocess.list2cmdline([sys.executable, str(workspace / "partial.py")]) if os.name == "nt" else shlex.join([sys.executable, str(workspace / "partial.py")])
        batch = [{"id": "shell-1", "type": "function", "function": {
            "name": "bash", "arguments": json.dumps({"command": command})}}, calls("C")[0]]
    provider = MockProvider([{"content": "batch", "tool_calls": batch}, {}] if action == "start" else [{}])
    agent.provider_manager.register_provider("mock", provider, is_primary=True)
    agent.compressor.set_provider(provider)
    agent.enable_checkpoints(base / "checkpoint.sqlite3")
    store = agent._checkpoint_store
    real_commit = store._commit

    def hold(connection):
        run = connection.execute("SELECT run_id FROM runs").fetchone()
        if run:
            (base / "run_id").write_text(run[0], encoding="utf-8")
        rows = list(connection.execute("SELECT state FROM calls ORDER BY turn,ordinal"))
        completed = sum(row[0] == "COMPLETED" for row in rows)
        phase, _, count = seam.partition(":")
        reached = bool(count) and (
            phase in {"before", "after"} and completed == int(count)
            or phase == "running" and len(rows) >= int(count) and rows[int(count) - 1][0] == "RUNNING")
        if reached:
            if phase != "before":
                real_commit(connection)
            (base / (action + "-ready.json")).write_text(json.dumps({
                "pid": os.getpid(), "seam": seam, "states": [r[0] for r in rows]}), encoding="utf-8")
            while True:
                time.sleep(0.1)  # Parent kills the process; no exception cleanup.
        real_commit(connection)

    store._commit = hold
    try:
        try:
            if action == "start":
                result = agent.run("execute original batch", require_tool_call=True)
                run_id = agent._run_state.run_id
            else:
                run_id = (base / "run_id").read_text(encoding="utf-8")
                result = agent.resume_checkpoint(run_id)
            error = None
        except (module.CheckpointError, ValueError) as exc:
            result, error = None, str(exc)
            run_id = (base / "run_id").read_text(encoding="utf-8")
        record = store.load(run_id)
        report = dict(status=record["status"], journal=record["journal"], snapshot=record["snapshot"],
            error=error, result=result, requests=len(provider.requests), pid=os.getpid())
        (base / (action + "-report.json")).write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"status": report["status"], "error": error, "requests": len(provider.requests)}), flush=True)
    finally:
        agent.shutdown()


if __name__ == "__main__":
    main()
