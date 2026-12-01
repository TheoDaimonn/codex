"""Use the pinned rusty_v8 source archive with Codex's prebuilt V8 libraries."""

import hashlib
import json
import os
import re
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlretrieve

import tomllib

root = Path(__file__).resolve().parents[1]
cargo_config = root / "codex-rs/.cargo/config.toml"
with (root / "codex-rs/Cargo.lock").open("rb") as lockfile:
    lock = tomllib.load(lockfile)

crate = next(package for package in lock["package"] if package["name"] == "v8")
git_url, revision = re.fullmatch(
    r"git\+(https://github\.com/openai-oss-forks/rusty_v8(?:\.git)?)\?rev=([0-9a-f]{40})#\2",
    crate["source"],
).groups()
version_suffix = crate["version"].replace(".", "_")
prefix = f"rusty_v8-{revision}"
bazel = (root / "MODULE.bazel").read_text(encoding="utf-8")
checksum = re.search(
    rf'name = "v8_crate_{version_suffix}",[^)]*?sha256 = "([0-9a-f]{{64}})"'
    rf',\s*strip_prefix = "{prefix}"',
    bazel,
).group(1)

with tempfile.TemporaryDirectory() as work:
    archive = Path(work) / "rusty_v8.tar.gz"
    urlretrieve(
        f"https://codeload.github.com/openai-oss-forks/rusty_v8/tar.gz/{revision}",
        archive,
    )
    if hashlib.sha256(archive.read_bytes()).hexdigest() != checksum:
        raise ValueError(f"Unexpected SHA-256 for rusty_v8 {revision}")
    vendor = Path(os.environ["RUNNER_TEMP"]) / "sofia-v8-vendor"
    vendor.mkdir()
    with tarfile.open(archive, "r:gz") as source:
        source.extractall(vendor, filter="data")
    crate_path = vendor / prefix
    files = {
        path.relative_to(crate_path).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in crate_path.rglob("*")
        if path.is_file()
    }
    (crate_path / ".cargo-checksum.json").write_text(
        json.dumps({"files": files, "package": None})
    )

with cargo_config.open("a", encoding="utf-8") as config:
    config.write(
        "\n[source.sofia-v8-git]\n"
        f'git = "{git_url}"\nrev = "{revision}"\nreplace-with = "sofia-v8-vendor"\n'
        f'[source.sofia-v8-vendor]\ndirectory = "{vendor.as_posix()}"\n'
    )
