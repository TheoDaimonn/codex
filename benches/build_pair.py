"""Build both pinned native binaries and install the fork's coordinator for paired runs."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from official import BASELINE, ROOT, sha, write


def package_sha(folder):
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            digest.update(
                path.relative_to(folder).as_posix().encode()
                + b"\0"
                + bytes.fromhex(sha(path))
            )
    return digest.hexdigest()


def build(src, revision, cache, out):
    src = src.resolve()
    cache = cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    fork = subprocess.check_output(
        ["git", "-C", str(src), "rev-parse", "--verify", revision + "^{commit}"],
        text=True,
    ).strip()
    if fork == BASELINE:
        raise ValueError("Для sofia нужна зафиксированная ревизия форка.")
    result = {
        "baseline_revision": BASELINE,
        "fork_revision": fork,
        "profile": "release",
        "rustc": None,
    }
    compiled = cache / ("codex.exe" if os.name == "nt" else "codex")
    for role, commit in (("codex", BASELINE), ("fork_codex", fork)):
        checkout = cache / ("src-" + commit)
        if not checkout.exists():
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(src),
                    "worktree",
                    "add",
                    "--detach",
                    str(checkout),
                    commit,
                ],
                check=True,
            )
        if subprocess.check_output(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True
        ).strip() != commit or subprocess.check_output(
            ["git", "-C", str(checkout), "status", "--porcelain"], text=True
        ):
            raise ValueError(f"Исходники сборки изменились: {checkout}")
        workspace = checkout / "codex-rs"
        version = subprocess.check_output(
            ["rustc", "--version"], cwd=workspace, text=True
        ).strip()
        if result["rustc"] not in (None, version):
            raise ValueError("Ревизии требуют разных версий rustc.")
        result["rustc"] = version
        target = cache / "cargo-target"
        subprocess.run(
            [
                "cargo",
                "build",
                "--locked",
                "--release",
                "-p",
                "codex-cli",
                "--bin",
                "codex",
                "--target-dir",
                str(target),
            ],
            cwd=workspace,
            check=True,
        )
        dest = cache / (role + compiled.suffix)
        shutil.copy2(target / "release" / compiled.name, dest)
        result[role] = {"path": str(dest), "sha256": sha(dest)}
    project = checkout / "sofia"
    subprocess.run(
        [
            "uv",
            "sync",
            "--directory",
            str(project),
            "--locked",
            "--no-editable",
            "--python",
            "3.12",
        ],
        check=True,
    )
    bindir = project / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    launcher = bindir / ("sofia.exe" if os.name == "nt" else "sofia")
    package = Path(
        subprocess.check_output(
            [
                str(bindir / ("python.exe" if os.name == "nt" else "python")),
                "-I",
                "-c",
                "import sofia;print(sofia.__path__[0])",
            ],
            text=True,
        ).strip()
    )
    result["sofia"] = {
        "path": str(launcher),
        "sha256": sha(launcher),
        "package_path": str(package),
        "package_sha256": package_sha(package),
    }
    write(out, result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT.parent)
    parser.add_argument("--fork-revision", default="HEAD")
    parser.add_argument("--cache", type=Path, default=ROOT / ".tools" / "paired-builds")
    parser.add_argument("--out", type=Path, default=ROOT / ".tools" / "builds.json")
    args = parser.parse_args()
    try:
        build(args.source, args.fork_revision, args.cache, args.out)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
