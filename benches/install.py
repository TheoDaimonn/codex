"""Install or verify the pinned benchmark data. Uses Python's standard library."""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / ".data"
REVISION = "092b196c1f8f14a54bbc62f24759d43bde46dd3b"
SOURCE = f"https://raw.githubusercontent.com/google/BIG-bench/{REVISION}/bigbench/benchmark_tasks"
DATASETS = {
    "deduction": (
        "logical_deduction",
        "5e3f4a7569cb70bb1469374d3d34fb7883445a9d5743e1a81fd8dcdaf6fcb40f",
    ),
    "tracking": (
        "tracking_shuffled_objects",
        "74b74d3c8827c0387a3f24ee9efa7edd90b2d53af3daacb9961341af66f750a0",
    ),
}
CLI_VERSION = "0.172.0"
TOOLS = ROOT / ".tools"
LOCAL_CLI = TOOLS / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"


def dataset_path(name):
    return CACHE / REVISION / (name + ".json")


def checked_data(name):
    data = dataset_path(name).read_bytes()
    if hashlib.sha256(data).hexdigest() != DATASETS[name][1]:
        raise ValueError(
            f"{name}: checksum mismatch. Run install.py to repair the dataset."
        )
    return data


def install_dataset(name):
    path = dataset_path(name)
    try:
        checked_data(name)
        return
    except (FileNotFoundError, ValueError):
        pass
    task, digest = DATASETS[name]
    with urlopen(f"{SOURCE}/{task}/three_objects/task.json", timeout=45) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"{name}: downloaded checksum mismatch")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    try:
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--with-codex",
        action="store_true",
        help="Install a pinned CLI locally with npm",
    )
    args = parser.parse_args()
    for name in DATASETS:
        install_dataset(name)
        print(f"{name}: verified")
    if args.with_codex:
        npm = shutil.which("npm")
        if not npm:
            raise ValueError("Install Node.js with npm, or use an existing Codex CLI.")
        subprocess.run(
            [
                npm,
                "install",
                "--prefix",
                str(TOOLS),
                "--no-audit",
                "--no-fund",
                f"@openai/codex@{CLI_VERSION}",
            ],
            check=True,
        )


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
