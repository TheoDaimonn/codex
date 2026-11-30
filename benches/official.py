"""Prepare, run and score paired LongMemEval Oracle evaluations."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

from install import CACHE, FILES, ROOT, checked_data, install_dataset
from run import invoke, provider_config, setting

AUTHORS = "9e0b455f4ef0e2ab8f2e582289761153549043fc"
BASELINE = "81425480f1e0a28939d3598da4e682ea1a37277b"
JUDGE = "gpt-4o-2024-08-06"
REPO = ROOT / ".tools" / "longmemeval-authors"
ENV = ROOT / ".tools" / "longmemeval-env"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
TRACK = "LongMemEval Oracle / full-history session / JSON / direct / all 500"
SIDES = ("codex", "sofia")
INPUT_DIGEST = "130f0c56bb25621359e027da2a46f75740afe800974501f1ad3297e876be3333"


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, encoding="utf-8", newline="\n", delete=False
    ) as dest:
        json.dump(data, dest, ensure_ascii=False, indent=2, allow_nan=False)
        dest.write("\n")
    os.replace(dest.name, path)


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def tool(command):
    result = shutil.which(str(command))
    if not result:
        raise ValueError(f"Исполняемый файл недоступен: {command}")
    return str(Path(result).resolve())


def verify_authors():
    if not REPO.is_dir():
        raise ValueError("Сначала выполните official.py install.")
    rev = subprocess.check_output(
        ["git", "-C", str(REPO), "rev-parse", "HEAD"], text=True
    ).strip()
    if (
        rev != AUTHORS
        or subprocess.run(
            [
                "git",
                "-C",
                str(REPO),
                "diff",
                "--quiet",
                AUTHORS,
                "--",
                "src",
                "requirements-lite.txt",
            ]
        ).returncode
    ):
        raise ValueError("Код оценщика или его ревизия отличаются от закреплённых.")


def install():
    install_dataset("longmemeval")
    if not REPO.exists():
        REPO.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "git",
                "clone",
                "--filter=blob:none",
                "--no-checkout",
                "https://github.com/xiaowu0162/LongMemEval.git",
                str(REPO),
            ],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(REPO), "checkout", "--detach", AUTHORS], check=True
        )
    verify_authors()
    uv = shutil.which("uv")
    if not PYTHON.is_file():
        if uv:
            subprocess.run([uv, "venv", "--python", "3.12", str(ENV)], check=True)
        elif (3, 10) <= sys.version_info[:2] <= (3, 12):
            subprocess.run([sys.executable, "-m", "venv", str(ENV)], check=True)
        else:
            raise ValueError("Для закреплённого NumPy установите Python 3.12 или uv.")
    pip = (
        [uv, "pip", "install", "--python", str(PYTHON)]
        if uv
        else [str(PYTHON), "-m", "pip", "install"]
    )
    subprocess.run(
        [
            *pip,
            "-r",
            str(REPO / "requirements-lite.txt"),
            "httpx==0.27.2",
            "tiktoken==0.12.0",
            "transformers==4.46.2",
        ],
        check=True,
    )


def prepare(out):
    verify_authors()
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
    import tiktoken

    gen = REPO / "src/generation/run_generation.py"
    spec = importlib.util.spec_from_file_location("longmemeval_generation", gen)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rows = json.loads(checked_data("longmemeval"))
    tokenizer = tiktoken.get_encoding("o200k_base")
    cases = []
    for row in rows:
        prompt = module.prepare_prompt(
            row,
            "orig-session",
            50,
            False,
            "json",
            False,
            tokenizer,
            "openai",
            126200,
            "none",
        )
        cases.append({"id": row["question_id"], "prompt": prompt})
    if len(cases) != 500 or len({c["id"] for c in cases}) != 500:
        raise ValueError("Неполный Oracle.")
    write(
        out,
        {
            "track": TRACK,
            "dataset": FILES["longmemeval"].sha256,
            "authors": AUTHORS,
            "cases": cases,
        },
    )
    print(f"{len(cases)} заданий без эталонов: {out}", flush=True)


def run_one(side, cmd, model, url, key, prompt, timeout, tools=None):
    with tempfile.TemporaryDirectory(prefix="sofia-paired-") as directory:
        root = Path(directory)
        work = root / "workspace"
        work.mkdir()
        home = root / "codex-home"
        home.mkdir()
        (home / "config.toml").write_text(provider_config(url), encoding="utf-8")
        if tools is not None:
            definitions = root / "functions.json"
            trace = root / "calls.jsonl"
            write(definitions, tools)
            with (home / "config.toml").open("a", encoding="utf-8") as config:
                config.write(
                    '\n[mcp_servers.bfcl]\ndefault_tools_approval_mode = "approve"\ncommand = '
                    + json.dumps(sys.executable)
                    + "\nargs = "
                    + json.dumps(
                        [str(ROOT / "bfcl_mcp.py"), str(definitions), str(trace)]
                    )
                    + "\n"
                )
        env = {**os.environ, "CODEX_HOME": str(home), "BENCH_PROVIDER_TOKEN": key}
        for variable in (
            "BENCH_API_KEY",
            "OPENAI_API_KEY",
            "OPENAI_ORGANIZATION",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_JOIN_PASSWORD",
        ):
            env.pop(variable, None)
        if side == "codex":
            command = [
                cmd["codex"],
                "exec",
                "--ephemeral",
                "--skip-git-repo-check",
                "--sandbox",
                "workspace-write",
                "--model",
                model,
                "--json",
                "-",
            ]
        else:
            command = [
                cmd["sofia"],
                "--prompt-stdin",
                "--state-dir",
                str(root / "owner"),
                "--workspace",
                str(work),
                "--codex",
                cmd["fork_codex"],
                "--model",
                model,
            ]
        started = time.monotonic()
        result = {"seconds": 0}
        try:
            code, stdout, stderr = invoke(command, work, env, prompt, timeout)
            if code:
                raise ValueError(stderr.strip()[-600:] or f"exit {code}")
            if side == "codex":
                events = [
                    json.loads(line) for line in stdout.splitlines() if line.strip()
                ]
                turns = [e for e in events if e.get("type") == "turn.completed"]
                answers = [
                    e["item"]["text"]
                    for e in events
                    if e.get("type") == "item.completed"
                    and e["item"].get("type") == "agent_message"
                    and e["item"].get("phase") != "commentary"
                ]
                if not turns or not answers:
                    raise ValueError("Codex не вернул завершённый текстовый ответ.")
                result.update(answer=answers[-1], usage=turns[-1].get("usage"))
            else:
                result["answer"] = json.loads(stdout)["answer"]
            if not isinstance(result["answer"], str) or not result["answer"].strip():
                raise ValueError("Пустой ответ.")
            if tools is not None:
                events = [
                    json.loads(line)
                    for line in trace.read_text(encoding="utf-8").splitlines()
                ]
                if not any(row.get("discovered") for row in events):
                    raise ValueError("Агент не получил каталог функций.")
                result["calls"] = [entry for entry in events if "name" in entry]
            result["status"] = "ok"
        except (ValueError, OSError, KeyError, subprocess.TimeoutExpired) as exc:
            result = {
                "status": "error",
                "error": str(exc).replace(key, "[redacted]")[-600:],
            }
        result["seconds"] = round(time.monotonic() - started, 3)
        return result


def collect(
    args,
    track=TRACK,
    authors=AUTHORS,
    dataset=FILES["longmemeval"].sha256,
    digest=INPUT_DIGEST,
    count=500,
):
    from build_pair import package_sha

    if sha(args.inputs) != digest:
        raise ValueError("Контрольная сумма публичных входов изменилась.")
    inputs = read(args.inputs)
    if (
        inputs["track"] != track
        or inputs["authors"] != authors
        or inputs["dataset"] != dataset
    ):
        raise ValueError("Неверный трек входных данных.")
    items = inputs["cases"]
    if len(items) != count or len({c["id"] for c in items}) != count:
        raise ValueError(f"Нужно {count} разных заданий.")
    if not 1 <= args.limit <= count:
        raise ValueError(f"Размер серии должен быть от 1 до {count}.")
    model = setting(args.model, "BENCH_MODEL", "Model")
    base = setting(args.base_url, "BENCH_BASE_URL", "Base URL")
    host = urlsplit(base)
    if (
        host.username
        or host.password
        or host.query
        or host.fragment
        or host.scheme not in ("http", "https")
        or not host.hostname
    ):
        raise ValueError("Укажите URL без реквизитов и query-параметров.")
    key = setting(None, "BENCH_API_KEY", "API key", True)
    receipt = read(args.builds)
    if (
        receipt.get("baseline_revision") != BASELINE
        or receipt.get("fork_revision") == BASELINE
    ):
        raise ValueError("Некорректная пара ревизий.")
    if (
        package_sha(Path(receipt["sofia"]["package_path"]))
        != receipt["sofia"]["package_sha256"]
    ):
        raise ValueError("Установленный координатор отличается от сборки.")
    paths = {k: tool(receipt[k]["path"]) for k in ("codex", "sofia", "fork_codex")}
    for k, path in paths.items():
        if sha(path) != receipt[k]["sha256"]:
            raise ValueError(f"Контрольная сумма {k} изменилась.")
    series = {
        "track": track,
        "input_sha256": sha(args.inputs),
        "model": model,
        "base_url": base,
        "builds": receipt,
        "timeout": args.timeout,
        "order": "alternating, codex first on even indices",
    }
    manifest = args.out / "conditions.json"
    if manifest.exists() and read(manifest) != series:
        raise ValueError("Эта папка содержит серию с другими условиями.")
    write(manifest, series)
    for index, item in enumerate(items[: args.limit]):
        for side in SIDES if index % 2 == 0 else reversed(SIDES):
            dest = args.out / side / (str(index).zfill(3) + ".json")
            if dest.exists():
                old = read(dest)
                if old["id"] != item["id"]:
                    raise ValueError("Изменился порядок вопросов.")
                if old["status"] == "ok":
                    continue
                if not args.retry_errors:
                    raise ValueError(
                        "Сохранена ошибка. Для повторной попытки есть --retry-errors."
                    )
            res = run_one(
                side,
                paths,
                model,
                base,
                key,
                item["prompt"],
                args.timeout,
                item.get("tools"),
            )
            write(dest, {"id": item["id"], **res})
            print(index + 1, side, res["status"], flush=True)
            if res["status"] != "ok":
                raise ValueError(res["error"])


def results_by_id(rows, key):
    result = {entry[key]: entry for entry in rows}
    if len(result) != len(rows):
        raise ValueError("Повтор ID в артефакте.")
    return result


def judge(out):
    verify_authors()
    data = json.loads(checked_data("longmemeval"))
    ids = [row["question_id"] for row in data]
    ref = CACHE / FILES["longmemeval"].revision / "longmemeval.json"
    pairs = {}
    for side in SIDES:
        rows = results_by_id(
            [read(f) for f in sorted((out / side).glob("*.json"))], "id"
        )
        if set(rows) != set(ids) or any(row["status"] != "ok" for row in rows.values()):
            raise ValueError(
                f"{side}: полная оценка требует 500 текстовых ответов. Собрано {sum(row['status'] == 'ok' for row in rows.values())}."
            )
        pairs[side] = rows
    if not os.getenv("OPENAI_API_KEY"):
        raise ValueError("Для официального судьи нужен OPENAI_API_KEY.")
    script = REPO / "src/evaluation/evaluate_qa.py"
    for side, rows in pairs.items():
        hyp = out / (side + ".hypotheses.jsonl")
        with hyp.open("w", encoding="utf-8") as f:
            for qid in ids:
                f.write(
                    json.dumps(
                        {"question_id": qid, "hypothesis": rows[qid]["answer"]},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        verdicts = Path(str(hyp) + ".eval-results-gpt-4o")
        # A partial author log may have been interrupted. Keep completed judgments.
        existing = (
            results_by_id(
                [
                    json.loads(l)
                    for l in verdicts.read_text(encoding="utf-8").splitlines()
                    if l.strip()
                ],
                "question_id",
            )
            if verdicts.is_file()
            else {}
        )
        for qid, entry in existing.items():
            if (
                qid not in rows
                or entry["hypothesis"] != rows[qid]["answer"]
                or entry["autoeval_label"]["model"] != JUDGE
            ):
                raise ValueError("Вердикт относится к другим данным.")
        for start in range(0, len(ids), 10):
            pending = [qid for qid in ids[start : start + 10] if qid not in existing]
            if not pending:
                continue
            chunk = out / (side + ".pending.jsonl")
            chunk.write_text(
                "".join(
                    json.dumps(
                        {"question_id": qid, "hypothesis": rows[qid]["answer"]},
                        ensure_ascii=False,
                    )
                    + "\n"
                    for qid in pending
                ),
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "PYTHONIOENCODING": "utf-8",
                "OPENAI_BASE_URL": "https://api.openai.com/v1",
            }
            with (out / (side + ".judge.log")).open("a", encoding="utf-8") as log:
                subprocess.run(
                    [str(PYTHON), str(script), "gpt-4o", str(chunk), str(ref)],
                    env=env,
                    stdout=log,
                    check=True,
                )
            scored = results_by_id(
                [
                    json.loads(l)
                    for l in Path(str(chunk) + ".eval-results-gpt-4o")
                    .read_text(encoding="utf-8")
                    .splitlines()
                ],
                "question_id",
            )
            if set(scored) != set(pending) or any(
                e["autoeval_label"]["model"] != JUDGE for e in scored.values()
            ):
                raise ValueError("Неполный ответ оценщика.")
            existing.update(scored)
            tmp = verdicts.with_suffix(".tmp")
            tmp.write_text(
                "".join(
                    json.dumps(existing[qid], ensure_ascii=False) + "\n"
                    for qid in ids
                    if qid in existing
                ),
                encoding="utf-8",
            )
            tmp.replace(verdicts)
        subprocess.run(
            [
                str(PYTHON),
                str(REPO / "src/evaluation/print_qa_metrics.py"),
                str(verdicts),
                str(ref),
            ],
            check=True,
        )
    report(out)


def report(out):
    manifest = read(out / "conditions.json")
    valid = results_by_id(json.loads(checked_data("longmemeval")), "question_id")
    scores = {}
    for side in SIDES:
        responses = results_by_id([read(f) for f in (out / side).glob("*.json")], "id")
        path = out / (side + ".hypotheses.jsonl.eval-results-gpt-4o")
        labels = (
            results_by_id(
                [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()],
                "question_id",
            )
            if path.exists()
            else {}
        )
        score = {
            "answered": sum(row["status"] == "ok" for row in responses.values()),
            "errors": sum(row["status"] == "error" for row in responses.values()),
            "judged": len(labels),
            "total": len(valid),
        }
        for key, row in labels.items():
            if (
                key not in valid
                or key not in responses
                or row["hypothesis"] != responses[key].get("answer")
                or row["autoeval_label"]["model"] != JUDGE
                or type(row["autoeval_label"]["label"]) is not bool
            ):
                raise ValueError("Вердикт не соответствует ответу или судье.")
        if set(labels) == set(valid) and score["answered"] == len(valid):
            correct = sum(row["autoeval_label"]["label"] for row in labels.values())
            score.update(correct=correct, overall_percent=100 * correct / len(valid))
        scores[side] = score
    result = {"track": TRACK, "conditions": manifest, "judge": JUDGE, "scores": scores}
    if all("overall_percent" in score for score in scores.values()):
        result["difference_pp"] = (
            scores["sofia"]["overall_percent"] - scores["codex"]["overall_percent"]
        )
    write(out / "report.json", result)
    print(json.dumps(scores, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("install")
    part = subs.add_parser("prepare")
    part.add_argument("--out", type=Path, required=True)
    run = subs.add_parser("collect")
    run.add_argument("--inputs", type=Path, required=True)
    run.add_argument("--builds", type=Path, required=True)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--limit", type=int, default=500)
    run.add_argument("--model")
    run.add_argument("--base-url")
    run.add_argument("--timeout", type=int, default=300)
    run.add_argument("--retry-errors", action="store_true")
    for action in ("judge", "report"):
        subs.add_parser(action).add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.action == "install":
        install()
    elif args.action == "prepare":
        prepare(args.out)
    elif args.action == "collect":
        collect(args)
    elif args.action == "judge":
        judge(args.out)
    else:
        report(args.out)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
