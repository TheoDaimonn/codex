"""BFCL V4 Multiple non-live AST track using the native MCP interface of each agent."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from install import FILES, ROOT, checked_data, install_dataset
from official import collect, read, results_by_id, sha, write

AUTHORS = "6ea57973c7a6097fd7c5915698c54c17c5b1b6c8"
TRACK = "BFCL V4 / Non-Live / Multiple / AST"
DIGEST = "c84def898e84f7981b94b9e798fafb9ca700353868fd5de84b6263a84d75798c"
CODEC = "gpt-4o-2024-11-20-FC"
REPO = ROOT / ".tools" / "bfcl-authors"
PROJECT = REPO / "berkeley-function-call-leaderboard"
ENV = ROOT / ".tools" / "bfcl-env"
BIN = ENV / ("Scripts" if os.name == "nt" else "bin")
PYTHON = BIN / ("python.exe" if os.name == "nt" else "python")


def verify():
    if (
        subprocess.check_output(
            ["git", "-C", str(REPO), "rev-parse", "HEAD"], text=True
        ).strip()
        != AUTHORS
        or subprocess.run(
            [
                "git",
                "-C",
                str(REPO),
                "diff",
                "--quiet",
                AUTHORS,
                "--",
                "berkeley-function-call-leaderboard",
            ]
        ).returncode
    ):
        raise ValueError("Ревизия оценщика BFCL изменилась.")
    data = PROJECT / "bfcl_eval/data"
    for path, key in (
        (data / "BFCL_v4_multiple.json", "bfcl"),
        (data / "possible_answer/BFCL_v4_multiple.json", "bfcl-answers"),
    ):
        if sha(path) != FILES[key].sha256:
            raise ValueError("Ревизии HF и авторского оценщика не совпадают.")


def install():
    for key in ("bfcl", "bfcl-answers"):
        install_dataset(key)
    if not REPO.exists():
        REPO.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "git",
                "clone",
                "--filter=blob:none",
                "--no-checkout",
                "--sparse",
                "https://github.com/ShishirPatil/gorilla.git",
                str(REPO),
            ],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(REPO),
                "sparse-checkout",
                "set",
                "berkeley-function-call-leaderboard",
            ],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(REPO), "checkout", "--detach", AUTHORS], check=True
        )
    verify()
    uv = shutil.which("uv")
    if not PYTHON.is_file():
        if uv:
            subprocess.run([uv, "venv", "--python", "3.12", str(ENV)], check=True)
        else:
            subprocess.run([sys.executable, "-m", "venv", str(ENV)], check=True)
    pip = (
        [uv, "pip", "install", "--python", str(PYTHON)]
        if uv
        else [str(PYTHON), "-m", "pip", "install"]
    )
    subprocess.run([*pip, str(PROJECT), "soundfile==0.13.1"], check=True)


def prepare(out):
    verify()
    if Path(sys.prefix).resolve() != ENV.resolve():
        subprocess.run(
            [
                str(PYTHON),
                str(Path(__file__).resolve()),
                "prepare",
                "--out",
                str(out.resolve()),
            ],
            check=True,
        )
        return
    from bfcl_eval.constants.enums import ModelStyle
    from bfcl_eval.constants.type_mappings import GORILLA_TO_OPENAPI
    from bfcl_eval.model_handler.utils import convert_to_tool

    rows = [json.loads(line) for line in checked_data("bfcl").splitlines()]
    cases = []
    for row in rows:
        functions = convert_to_tool(
            row["function"], GORILLA_TO_OPENAPI, ModelStyle.OPENAI_RESPONSES
        )
        if len({f["name"] for f in functions}) != len(functions):
            raise ValueError("Неоднозначное имя функции.")
        cases.append(
            {
                "id": row["id"],
                "prompt": row["question"][0][0]["content"],
                "tools": functions,
            }
        )
    write(
        out,
        {
            "track": TRACK,
            "dataset": FILES["bfcl"].sha256,
            "authors": AUTHORS,
            "cases": cases,
        },
    )
    print(f"{len(cases)} заданий, {sha(out)}")


def score(out):
    verify()
    manifest = read(out / "conditions.json")
    if manifest["track"] != TRACK or manifest["input_sha256"] != DIGEST:
        raise ValueError("Протокол серии не совпадает с BFCL Multiple.")
    expected = [json.loads(line)["id"] for line in checked_data("bfcl").splitlines()]
    scores = {}
    for side in ("codex", "sofia"):
        rows = results_by_id([read(f) for f in (out / side).glob("*.json")], "id")
        ok = sum(r["status"] == "ok" for r in rows.values())
        scores[side] = {
            "answered": ok,
            "total": len(expected),
            "errors": len(rows) - ok,
        }
        if set(rows) != set(expected) or ok != len(expected):
            continue
        results = (out / (side + "-bfcl-results")).resolve()
        target = results / CODEC / "non_live" / "BFCL_v4_multiple_result.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8") as file:
            for qid in expected:
                calls = [
                    {c["name"]: json.dumps(c["arguments"])} for c in rows[qid]["calls"]
                ]
                file.write(json.dumps({"id": qid, "result": calls}) + "\n")
        graded = (out / (side + "-bfcl-scores")).resolve()
        subprocess.run(
            [
                str(BIN / ("bfcl.exe" if os.name == "nt" else "bfcl")),
                "evaluate",
                "--model",
                CODEC,
                "--test-category",
                "multiple",
                "--result-dir",
                str(results),
                "--score-dir",
                str(graded),
            ],
            env={
                **os.environ,
                "BFCL_PROJECT_ROOT": str(PROJECT),
                "OPENAI_API_KEY": "unused-offline-evaluation",
            },
            check=True,
        )
        score_file = next(graded.rglob("BFCL_v4_multiple_score.json"))
        with score_file.open(encoding="utf-8") as fp:
            summary = json.loads(fp.readline())
        if summary["total_count"] != len(expected):
            raise ValueError("Знаменатель оценщика не совпадает с входами.")
        scores[side].update(
            correct=summary["correct_count"], percent=100 * summary["accuracy"]
        )
    report = {
        "track": TRACK,
        "conditions": manifest,
        "decoder": CODEC,
        "scores": scores,
    }
    if all("percent" in s for s in scores.values()):
        report["difference_pp"] = (
            scores["sofia"]["percent"] - scores["codex"]["percent"]
        )
    write(out / "report.json", report)
    print(json.dumps(scores, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("install")
    for action in ("prepare", "collect", "score"):
        sub = commands.add_parser(action)
        sub.add_argument("--out", type=Path, required=True)
        if action == "collect":
            sub.add_argument("--inputs", type=Path, required=True)
            sub.add_argument("--builds", type=Path, required=True)
            sub.add_argument("--limit", type=int, default=200)
            sub.add_argument("--timeout", type=int, default=300)
            sub.add_argument("--model")
            sub.add_argument("--base-url")
            sub.add_argument("--subscription", action="store_true")
            sub.add_argument("--quota-floor", type=int, default=20)
            sub.add_argument("--retry-errors", action="store_true")
    args = parser.parse_args()
    if args.action == "install":
        install()
    elif args.action == "prepare":
        prepare(args.out)
    elif args.action == "collect":
        collect(args, TRACK, AUTHORS, FILES["bfcl"].sha256, DIGEST, 200)
    else:
        score(args.out)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
