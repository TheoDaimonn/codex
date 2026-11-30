"""Run Codex on isolated benchmark cases and write a JSON report."""

import argparse
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from getpass import getpass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from hf_benches import bfcl_cases, longmemeval_cases, matches_call
from install import (
    FILES,
    LOCAL_CLI,
    REVISION,
    ROOT,
    SUITES,
    checked_data,
    selected_suites,
)


def get_cases(suite, seed, limit):
    if suite == "workspace":
        return json.loads((ROOT / "workspace.json").read_text(encoding="utf-8"))[:limit]
    try:
        if suite == "bfcl":
            return bfcl_cases(seed, limit)
        if suite == "longmemeval":
            return longmemeval_cases(seed, limit)
        dataset = json.loads(checked_data(suite))
    except FileNotFoundError as error:
        raise ValueError(
            f"{suite}: dataset missing. Run install.py --suite {suite} first."
        ) from error
    indices = list(range(len(dataset["examples"])))
    random.Random(seed).shuffle(indices)
    cases = []
    for index in indices[:limit]:
        example = dataset["examples"][index]
        scores = example["target_scores"]
        choices = sorted(scores)
        random.Random(f"{seed}/{suite}/{index}").shuffle(choices)
        (answer,) = [choice for choice, score in scores.items() if score == 1]
        cases.append(
            {
                "id": str(index),
                "prompt": 'Read question.json and write answer.json with a single "answer" field '
                "containing the exact text of the best choice. Keep question.json unchanged.",
                "files": {
                    "question.json": {
                        "instructions": dataset.get("task_prefix", ""),
                        "question": example["input"],
                        "choices": choices,
                    }
                },
                "expected_changes": {"answer.json": {"answer": answer}},
            }
        )
    return cases


def codex_command(override):
    if not override and LOCAL_CLI.is_file():
        binary = LOCAL_CLI
    else:
        found = shutil.which(override or "codex")
        if not found:
            raise ValueError(
                "Codex CLI missing. Run install.py --with-codex or specify --codex PATH."
            )
        binary = Path(found).resolve()
    if os.name == "nt" and binary.suffix.lower() in {".cmd", ".bat", ".ps1"}:
        # Windows npm shims forward to this JS entry point. Invoke Node directly.
        binary = (
            binary.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        )
    if binary.suffix == ".js":
        node = shutil.which("node")
        if not node or not binary.is_file():
            raise ValueError(
                "Cannot load Codex via Node. Specify a native codex executable with --codex."
            )
        return [node, str(binary)]
    return [str(binary)]


def setting(value, env_name, label, secret=False):
    value = value or os.environ.get(env_name)
    if not value and sys.stdin.isatty():
        value = getpass(label + ": ") if secret else input(label + ": ")
    if not value or not value.strip():
        raise ValueError(f"Missing {label}. Set {env_name} or run interactively.")
    return value.strip()


def provider_config(base_url):
    return (
        'model_provider = "bench"\napproval_policy = "never"\n'
        '[model_providers.bench]\nname = "Benchmark endpoint"\n'
        f"base_url = {json.dumps(base_url, ensure_ascii=False)}\n"
        'wire_api = "responses"\nenv_key = "BENCH_PROVIDER_TOKEN"\n'
        '[shell_environment_policy]\ninherit = "core"\n'
        'exclude = ["BENCH_PROVIDER_TOKEN", "BENCH_API_KEY"]\n'
    )


def invoke(command, cwd, env, prompt, timeout):
    params = {"start_new_session": True} if os.name != "nt" else {}
    with subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        **params,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(prompt, timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    check=False,
                )
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            proc.kill()
            proc.communicate()
            raise
        return proc.returncode, stdout, stderr


def grade(case, workspace):
    expected = {**case["files"], **case["expected_changes"]}
    output_names = list(expected)
    if "call_reference" in case:
        output_names.append("answer.json")
    for name in output_names:
        path = workspace / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 256_000:
            return f"Missing or invalid file: {name}"
        try:
            actual = json.loads(path.read_text(encoding="utf-8-sig"))
        except (UnicodeError, ValueError):
            return f"Invalid JSON: {name}"
        if name == "answer.json" and "call_reference" in case:
            if not matches_call(case["call_reference"], actual):
                return "Incorrect function name or arguments: answer.json"
        elif json.dumps(actual, sort_keys=True) != json.dumps(
            expected[name], sort_keys=True
        ):
            return f"Unexpected content: {name}"
    return None


def run_case(cli, model, base_url, key, suite, case, timeout):
    result = {"suite": suite, "case": case["id"], "status": "error"}
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="agent-bench-") as tmp:
        workspace, home = Path(tmp) / "work", Path(tmp) / "codex"
        workspace.mkdir()
        home.mkdir()
        (home / "config.toml").write_text(provider_config(base_url), encoding="utf-8")
        for name, value in case["files"].items():
            (workspace / name).write_text(
                json.dumps(value, indent=2) + "\n", encoding="utf-8"
            )
        env = {**os.environ, "CODEX_HOME": str(home), "BENCH_PROVIDER_TOKEN": key}
        env.pop("BENCH_API_KEY", None)
        command = [
            *cli,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "workspace-write",
            "--json",
            "--model",
            model,
            "-",
        ]
        try:
            code, stdout, stderr = invoke(
                command, workspace, env, case["prompt"], timeout
            )
            events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
            completed = [e for e in events if e.get("type") == "turn.completed"]
            if code or not completed:
                messages = [
                    e.get("error", {}).get("message") or e.get("message")
                    for e in events
                    if e.get("type") in {"error", "turn.failed"}
                ]
                reason = next((msg for msg in reversed(messages) if msg), None)
                reason = (
                    reason
                    or stderr.strip()
                    or f"Codex exited {code} without turn.completed"
                )
                result["detail"] = reason.replace(key, "[redacted]")[-600:]
            else:
                result["usage"] = completed[-1].get("usage")
                failure = grade(case, workspace)
                result["status"] = "fail" if failure else "pass"
                if failure:
                    result["detail"] = failure
        except subprocess.TimeoutExpired:
            result["detail"] = f"Timeout after {timeout} seconds"
        except (ValueError, OSError) as error:
            result["detail"] = str(error).replace(key, "[redacted]")[-600:]
    result["seconds"] = round(time.monotonic() - started, 2)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model", help="Model identifier; default BENCH_MODEL or prompt"
    )
    parser.add_argument(
        "--base-url", help="Responses API base URL; default BENCH_BASE_URL or prompt"
    )
    parser.add_argument("--codex", help="Path to the Codex or fork executable")
    parser.add_argument("--suite", choices=["all", "hf", *SUITES], default="all")
    parser.add_argument(
        "--limit", type=int, default=1, help="Maximum cases per suite (default 1)"
    )
    parser.add_argument(
        "--seed", type=int, default=42, help="Deterministic sample of public datasets"
    )
    parser.add_argument("--timeout", type=int, default=180, help="Seconds per case")
    args = parser.parse_args()
    if args.limit < 1 or args.timeout < 1:
        parser.error("--limit and --timeout must be positive")
    suites = selected_suites(args.suite)
    cases = [(s, c) for s in suites for c in get_cases(s, args.seed, args.limit)]
    cli = codex_command(args.codex)
    version = subprocess.check_output(
        [*cli, "--version"], encoding="utf-8", timeout=15
    ).strip()
    model = setting(args.model, "BENCH_MODEL", "Model")
    base_url = setting(args.base_url, "BENCH_BASE_URL", "Base URL").rstrip("/")
    url = urlsplit(base_url)
    if (
        url.scheme not in {"https", "http"}
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
    ):
        parser.error(
            "--base-url must be an HTTP(S) base URL without credentials, query, or fragment"
        )
    key = setting(None, "BENCH_API_KEY", "API key", secret=True)

    now = datetime.now(timezone.utc)
    path = (
        ROOT
        / "results"
        / (now.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8] + ".json")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "started_utc": now.isoformat(),
        "model": model,
        "base_url": base_url,
        "codex": version,
        "seed": args.seed,
        "limit_per_suite": args.limit,
        "suites": suites,
        "timeout_seconds": args.timeout,
        "bigbench_revision": REVISION,
        "dataset_revisions": {
            suite: FILES[SUITES[suite][0]].revision for suite in suites if SUITES[suite]
        },
        "planned": len(cases),
        "results": [],
        "counts": {"pass": 0, "fail": 0, "error": 0},
    }
    print(f"{model} | {version} | {len(cases)} cases\nReport: {path}", flush=True)
    for suite, case in cases:
        row = run_case(cli, model, base_url, key, suite, case, args.timeout)
        report["results"].append(row)
        report["counts"][row["status"]] += 1
        pending = path.with_suffix(".tmp")
        pending.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        pending.replace(path)
        print(
            f"{suite}/{case['id']}: {row['status']} ({row['seconds']}s) {row.get('detail', '')}",
            flush=True,
        )
        if row["status"] == "error":
            return 2
    return int(report["counts"]["fail"] > 0)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        sys.exit(2)
