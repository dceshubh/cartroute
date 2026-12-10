"""Run the deploy-mode stack as local processes (no Docker): tool server, MCP gateway, LLM gateway and the app
in CARTROUTE_DEPLOY_MODE=aws, wired exactly like deploy/compose.yaml but on 127.0.0.1.

    make stack-local          # app at http://localhost:8502 ; Ctrl+C stops everything
    python deploy/local_stack.py --check             # start, run `cartroute platform-check`, stop
    python deploy/local_stack.py --run script.py     # start, run a script with the app's environment, stop

State goes to .cartroute/stack/<service>/ so it never touches the local-mode data in .cartroute/.
Every child gets an explicit environment: secrets a service must not hold are set to "" so the root .env
cannot leak into it (load_settings never overrides variables that are already set).
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from dotenv import dotenv_values

sys.path.insert(0, str(Path(__file__).resolve().parent))
from make_env import build  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".cartroute" / "stack"
SENSITIVE = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "KROGER_CLIENT_ID",
    "KROGER_CLIENT_SECRET",
    "LANGSMITH_API_KEY",
    "LANGSMITH_PROJECT",
    "CARTROUTE_MCP_TOKEN",
    "CARTROUTE_MCP_GATEWAY_URL",
    "CARTROUTE_MCP_SIGNING_KEY",
    "CARTROUTE_LLM_KEY_APP",
    "CARTROUTE_LLM_KEY_SCHEDULER",
    "CARTROUTE_MCP_TOKEN_APP",
    "CARTROUTE_MCP_TOKEN_SCHEDULER",
)
LOCAL = {
    "llm-gateway:8820": "127.0.0.1:8820",
    "mcp-gateway:8810": "127.0.0.1:8810",
    "mcp-tools:8811": "127.0.0.1:8811",
}
SERVICES = [  # (name, command, health URL), started in dependency order
    ("mcp-tools", ["serve", "mcp-tools", "--host", "127.0.0.1"], "http://127.0.0.1:8811/healthz"),
    ("mcp-gateway", ["serve", "mcp-gateway", "--host", "127.0.0.1"], "http://127.0.0.1:8810/healthz"),
    ("llm-gateway", ["serve", "llm-gateway", "--host", "127.0.0.1"], "http://127.0.0.1:8820/healthz"),
    ("app", ["app", "--port", "8502"], "http://127.0.0.1:8502/_stcore/health"),
]


def env_for(service: str, values: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in SENSITIVE}
    env.update(dict.fromkeys(SENSITIVE, ""))
    for k, v in values.items():
        for a, b in LOCAL.items():
            v = v.replace(a, b)
        env[k] = v
    env["CARTROUTE_STATE_DIR"] = str(STATE / service)
    if "CARTROUTE_MCP_AUDIT" in values:
        env["CARTROUTE_MCP_AUDIT"] = str(STATE / service / "mcp_audit.jsonl")
    env["LANGSMITH_AGENT_ENVIRONMENT"] = "local-stack"
    return env


def wait(url: str, proc: subprocess.Popen, seconds: float = 60) -> None:
    end = time.time() + seconds
    while time.time() < end:
        if proc.poll() is not None:
            raise SystemExit(f"{url}: process exited with {proc.returncode}")
        try:
            urllib.request.urlopen(url, timeout=2)
            return
        except OSError:
            time.sleep(0.5)
    raise SystemExit(f"{url}: not healthy after {seconds:.0f}s")


def _terminate(signum: int, frame: object) -> None:
    raise KeyboardInterrupt  # SIGTERM (kill, CI) stops the children too, not only Ctrl+C


def main() -> int:
    signal.signal(signal.SIGTERM, _terminate)
    files = build(dotenv_values(ROOT / ".env"), ci="--ci" in sys.argv)
    procs: list[subprocess.Popen] = []
    try:
        for name, args, health in SERVICES:
            (STATE / name).mkdir(parents=True, exist_ok=True)
            cmd = [sys.executable, "-m", "cartroute.cli", *args]
            procs.append(subprocess.Popen(cmd, cwd=ROOT, env=env_for(name, files[name])))
            wait(health, procs[-1])
            print(f"✓ {name:12s} {health}", flush=True)
        print(
            "CartRoute (deploy mode, local processes) at http://localhost:8502 — Ctrl+C to stop", flush=True
        )
        run = None
        if "--check" in sys.argv:
            run = [sys.executable, "-m", "cartroute.cli", "platform-check"]
        elif (
            "--run" in sys.argv
        ):  # --run <script.py> [args]: a one-off command as the app container would run it
            run = [sys.executable, *sys.argv[sys.argv.index("--run") + 1 :]]
        if run:
            return subprocess.run(run, cwd=ROOT, env=env_for("app", files["app"])).returncode
        while all(p.poll() is None for p in procs):
            time.sleep(1)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        for p in reversed(procs):
            p.send_signal(signal.SIGINT)
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    sys.exit(main())
