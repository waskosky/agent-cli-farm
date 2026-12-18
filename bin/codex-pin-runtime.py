#!/usr/bin/env python3
"""Keep a farm pane's npm Codex launcher and late-started host on one release."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import platform
import shutil
import stat
import sys
import tempfile
from pathlib import Path


def file_id(path: Path) -> tuple[int, int, int, int]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"expected a regular file at {path}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def link_file(source: str, target: str) -> None:
    # Keep the same bytes when npm renames and removes an installation.
    # Never chmod a linked file: it is also part of the original package.
    file_id(Path(source))
    try:
        os.link(source, target)
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM):
            raise
        shutil.copy2(source, target)


def pin(command: str) -> str:
    executable = shutil.which(command)
    if not executable or sys.platform != "linux":
        return command
    entry = Path(executable).resolve()
    if entry.parts[-5:] != ("node_modules", "@openai", "codex", "bin", "codex.js"):
        return command
    arch = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine())
    if not arch:
        return command
    root = entry.parents[1]
    package = Path("node_modules/@openai") / f"codex-linux-{arch}"
    bundle = package / "vendor" / f"{platform.machine()}-unknown-linux-musl"
    metadata = bundle / "codex-package.json"
    if not (root / metadata).is_file():
        return command  # Older CLI or a different package layout.
    cli, host = (bundle / "bin" / name for name in ("codex", "codex-code-mode-host"))
    if not (root / host).is_file():
        raise ValueError("missing code-mode host in npm Codex bundle; check installation")
    files = (
        Path("package.json"),
        Path("bin/codex.js"),
        package / "package.json",
        metadata,
        cli,
        host,
    )
    before = [file_id(root / path) for path in files]
    manifest = json.loads((root / "package.json").read_text())
    native = json.loads((root / metadata).read_text())
    if manifest.get("name") != "@openai/codex" or native.get("entrypoint") != "bin/codex":
        return command
    if not native.get("version") or manifest.get("version") != native["version"]:
        raise ValueError("npm Codex launcher and native release disagree; retry after the update")

    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    store = base.absolute() / "codexfarm" / "npm-runtimes"
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = store.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"expected a private user-owned directory at {store}")
    # A reinstall at the same version also needs its own entry. Never mutate
    # a published tree or prune one while another pane could still need it.
    key = hashlib.sha256(repr(before).encode()).hexdigest()[:24]
    dest = store / key
    if not dest.exists():
        with tempfile.TemporaryDirectory(dir=store) as tmp:
            stage = Path(tmp) / "release"
            for part in files[:3]:
                (stage / part).parent.mkdir(parents=True, exist_ok=True)
                link_file(str(root / part), str(stage / part))
            shutil.copytree(root / bundle, stage / bundle, copy_function=link_file)
            (stage / "bin/codex").symlink_to("codex.js")
            if [file_id(root / path) for path in files] != before:
                raise ValueError("npm Codex changed during launch; retry after the update")
            try:
                stage.rename(dest)
            except OSError as exc:
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
    # Publish the npm entry point so signals, package flags and argv retain
    # their usual meaning. Its relative module resolution now stays pinned.
    launcher = dest / "bin/codex"
    if (
        dest.is_symlink()
        or launcher.resolve() != (dest / "bin/codex.js").resolve()
        or not all(os.access(dest / part, os.X_OK) for part in (cli, host, launcher))
    ):
        raise ValueError("incomplete pinned Codex runtime")
    return str(launcher)


if __name__ == "__main__":
    try:
        print(pin(sys.argv[1]))
    except (OSError, ValueError) as error:
        sys.exit(f"Cannot pin Codex runtime: {error}")
