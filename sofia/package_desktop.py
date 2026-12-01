"""Bundle the desktop application and the canonical Codex package for this host."""

import argparse
import hashlib
import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
from contextlib import nullcontext
from importlib.metadata import version
from pathlib import Path

import tomllib

PROJECT = Path(__file__).resolve().parent
WINDOWS_FTS_DLLS = (
    "libssl-3-x64.dll",
    "libcrypto-3-x64.dll",
    "msvcp140.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
)


def search_extension():
    import ladybug

    database = ladybug.Database(":memory:", buffer_pool_size=64 << 20)
    connection = ladybug.Connection(database)
    try:
        try:
            connection.execute("LOAD EXTENSION FTS").close()
        except RuntimeError as err:
            if "has not been installed" not in str(err):
                raise
            connection.execute("INSTALL FTS").close()
            connection.execute("LOAD EXTENSION FTS").close()
        result = connection.execute("CALL SHOW_LOADED_EXTENSIONS() RETURN *")
        try:
            return next(
                Path(path) for name, _, path in result.get_all() if name == "FTS"
            )
        finally:
            result.close()
    finally:
        connection.close()
        database.close()


def validate_runtime(runtime):
    windows = sys.platform == "win32"
    suffix = ".exe" if windows else ""
    files = [
        Path("bin") / (name + suffix)
        for name in ("codex", "codex-exec-server", "codex-code-mode-host")
    ]
    files += [Path("codex-path") / ("rg" + suffix), Path("codex-package.json")]
    if windows:
        files += [
            Path("codex-resources") / name
            for name in ("codex-command-runner.exe", "codex-windows-sandbox-setup.exe")
        ]
    if sys.platform == "linux":
        files.append(Path("codex-resources/bwrap"))
    for name in files:
        if not (runtime / name).is_file():
            raise ValueError(f"В пакете движка отсутствует {name}")
    reported = subprocess.check_output(
        [runtime / files[0], "--version"], text=True
    ).strip()
    binary_version = reported.removeprefix("codex-cli ")
    manifest_version = json.loads(
        (runtime / "codex-package.json").read_text(encoding="utf-8")
    )["version"]
    if binary_version.split("-", 1)[0].split("+", 1)[0] == "0.0.0":
        raise ValueError(
            "Codex собран с версией 0.0.0. Она меняет каталог моделей ChatGPT. Пересобери движок с версией форка."
        )
    with (PROJECT.parent / "codex-rs/Cargo.toml").open("rb") as source:
        expected_version = tomllib.load(source)["workspace"]["package"]["version"]
    if binary_version != manifest_version or binary_version != expected_version:
        raise ValueError(
            f"Версии движка ({reported}), манифеста ({manifest_version}) "
            f"и исходников ({expected_version}) должны совпадать."
        )


def build(runtime, output, windows_dll_dir=None):
    validate_runtime(runtime)
    binaries = []
    dll_context = nullcontext()
    if sys.platform == "win32":
        if windows_dll_dir is None:
            raise ValueError("Укажи папку с OpenSSL и MSVC через --windows-dll-dir.")
        binaries = [windows_dll_dir / name for name in WINDOWS_FTS_DLLS]
        for binary in binaries:
            if not binary.is_file():
                raise ValueError(f"Отсутствует библиотека {binary}")
        dll_context = os.add_dll_directory(str(windows_dll_dir))
    with dll_context:
        extension = search_extension()
    release = version("sofia")
    name = f"sofia-{release}-{sys.platform}-{platform.machine()}"
    output.mkdir(parents=True, exist_ok=True)
    suffix = {"linux": ".tar.gz", "win32": ".exe", "darwin": ".zip"}[sys.platform]
    if sys.platform == "win32":
        if platform.machine().lower() not in ("amd64", "x86_64"):
            raise ValueError("Установщик Windows нужно собирать в окружении x64.")
        name = f"Sofia-{release}-windows-x64-setup"
    target = output / (name + suffix)
    if target.exists():
        raise FileExistsError(target)
    with tempfile.TemporaryDirectory(prefix="sofia-package-", dir=output) as temp:
        staging = Path(temp)
        entry = staging / "desktop_launcher.py"
        entry.write_text("from sofia.__main__ import main\nmain()\n", encoding="utf-8")
        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noupx",
            "--onedir",
            "--name",
            "sofia",
            "--distpath",
            str(staging / "dist"),
            "--workpath",
            str(staging / "work"),
            "--specpath",
            str(staging),
            "--paths",
            str(PROJECT),
            "--collect-data",
            "sofia",
            "--copy-metadata",
            "sofia",
            "--collect-data",
            "tzdata",
            "--collect-submodules",
            "keyring.backends",
            "--copy-metadata",
            "keyring",
            "--hidden-import",
            "ladybug._lbug",
            "--hidden-import",
            "ladybug._lbug_capi",
            "--collect-binaries",
            "ladybug",
        ]
        if sys.platform == "darwin":
            cmd += [
                "--windowed",
                "--osx-bundle-identifier",
                "dev.sofia.desktop",
                "--icon",
                str(PROJECT / "icons/sofia.icns"),
            ]
        elif os.name == "nt":
            cmd += [
                "--console",
                "--hide-console",
                "hide-early",
                "--icon",
                str(PROJECT / "icons/sofia.ico"),
            ]
            for binary in binaries:
                cmd.extend(["--add-binary", f"{binary}:."])
        subprocess.run([*cmd, str(entry)], check=True, cwd=PROJECT)
        bundle = (
            staging / "dist" / ("sofia.app" if sys.platform == "darwin" else "sofia")
        )
        native = (
            bundle / "Contents/Resources/native"
            if sys.platform == "darwin"
            else bundle / "native"
        )
        (native / "fts").mkdir(parents=True)
        shutil.copytree(runtime, native / "runtime")
        shutil.copy2(extension, native / "fts/libfts.lbug_extension")
        for document in ("LICENSE", "NOTICE"):
            shutil.copy2(PROJECT.parent / document, native / document)
        archive = staging / ("product" + suffix)
        if sys.platform == "darwin":
            plist = bundle / "Contents/Info.plist"
            properties = plistlib.loads(plist.read_bytes())
            properties.update(
                CFBundleName="Соня",
                CFBundleDisplayName="Соня",
                LSUIElement=True,
                CFBundleShortVersionString=release,
                CFBundleVersion=release,
            )
            plist.write_bytes(plistlib.dumps(properties))
            subprocess.run(
                ["codesign", "--force", "--deep", "--sign", "-", str(bundle)],
                check=True,
            )
            subprocess.run(
                ["ditto", "-c", "-k", "--keepParent", str(bundle), str(archive)],
                check=True,
            )
        elif sys.platform == "linux":
            with tarfile.open(archive, "w:gz") as packed:
                packed.add(bundle, arcname="sofia")
        else:
            iscc = shutil.which("ISCC") or Path(
                os.environ["ProgramFiles(x86)"], "Inno Setup 6", "ISCC.exe"
            )
            subprocess.run(
                [
                    iscc,
                    f"/DBundleDir={bundle}",
                    f"/DOutputDir={staging}",
                    f"/DProductVersion={release}",
                    f"/DSetupIcon={PROJECT / 'icons/sofia.ico'}",
                    PROJECT / "windows.iss",
                ],
                check=True,
            )
        os.replace(archive, target)
    with target.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    (output / (target.name + ".sha256")).write_text(
        f"{checksum}  {target.name}\n", encoding="ascii"
    )
    print(json.dumps({"package": str(target), "sha256": checksum}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runtime",
        required=True,
        type=Path,
        help="Папка из scripts/build_codex_package.py",
    )
    parser.add_argument("--output", type=Path, default=PROJECT / "dist")
    parser.add_argument("--windows-dll-dir", type=Path)
    args = parser.parse_args()
    build(
        args.runtime.resolve(),
        args.output.resolve(),
        args.windows_dll_dir.resolve() if args.windows_dll_dir else None,
    )
