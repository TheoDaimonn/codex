"""Install or verify the pinned benchmark data. Uses Python's standard library."""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / ".data"
REVISION = "092b196c1f8f14a54bbc62f24759d43bde46dd3b"
SOURCE = f"https://raw.githubusercontent.com/google/BIG-bench/{REVISION}/bigbench/benchmark_tasks"
BFCL_REVISION = "61fc0608cfd831fcfbbaa676ebdfef0ed963eeda"
MEMORY_REVISION = "98d7416c24c778c2fee6e6f3006e7a073259d48f"
BFCL_URL = f"https://huggingface.co/datasets/gorilla-llm/Berkeley-Function-Calling-Leaderboard/resolve/{BFCL_REVISION}"
MEMORY_URL = f"https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/{MEMORY_REVISION}"


class DatasetFile(NamedTuple):
    revision: str
    url: str
    sha256: str


FILES = {
    "deduction": DatasetFile(
        REVISION,
        f"{SOURCE}/logical_deduction/three_objects/task.json",
        "5e3f4a7569cb70bb1469374d3d34fb7883445a9d5743e1a81fd8dcdaf6fcb40f",
    ),
    "tracking": DatasetFile(
        REVISION,
        f"{SOURCE}/tracking_shuffled_objects/three_objects/task.json",
        "74b74d3c8827c0387a3f24ee9efa7edd90b2d53af3daacb9961341af66f750a0",
    ),
    "bfcl": DatasetFile(
        BFCL_REVISION,
        f"{BFCL_URL}/BFCL_v3_multiple.json",
        "aef168155ebd74b7ac2401198b201343bc7d16d7a3d7e0d4e6d8ee82c6969b2a",
    ),
    "bfcl-answers": DatasetFile(
        BFCL_REVISION,
        f"{BFCL_URL}/possible_answer/BFCL_v3_multiple.json",
        "244e00ce9395df948bcafc7bee64e8f9c87ef70887587d83cae45b13699f3047",
    ),
    "longmemeval": DatasetFile(
        MEMORY_REVISION,
        f"{MEMORY_URL}/longmemeval_oracle.json",
        "821a2034d219ab45846873dd14c14f12cfe7776e73527a483f9dac095d38620c",
    ),
}
SUITES = {
    "workspace": (),
    "deduction": ("deduction",),
    "tracking": ("tracking",),
    "bfcl": ("bfcl", "bfcl-answers"),
    "longmemeval": ("longmemeval",),
}


def selected_suites(name):
    if name == "all":
        return list(SUITES)
    if name == "hf":
        return ["bfcl", "longmemeval"]
    return [name]


CLI_VERSION = "0.172.0"
TOOLS = ROOT / ".tools"
LOCAL_CLI = TOOLS / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"


def dataset_path(name):
    return CACHE / FILES[name].revision / (name + ".json")


def checked_data(name):
    data = dataset_path(name).read_bytes()
    if hashlib.sha256(data).hexdigest() != FILES[name].sha256:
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
    source = FILES[name]
    with urlopen(source.url, timeout=60) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != source.sha256:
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
    parser.add_argument("--suite", choices=["all", "hf", *SUITES], default="all")
    args = parser.parse_args()
    for suite in selected_suites(args.suite):
        for name in SUITES[suite]:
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
