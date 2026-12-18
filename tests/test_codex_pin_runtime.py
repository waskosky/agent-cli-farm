import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HELPER = Path(__file__).resolve().parents[1] / "bin/codex-pin-runtime.py"
ARCH = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine())


@unittest.skipUnless(sys.platform == "linux" and ARCH, "Linux npm layout")
class CodexRuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "user home"
        self.env = {**os.environ, "HOME": str(self.home), "XDG_DATA_HOME": str(self.home / "data")}
        self.package = self.home / "node_modules/@openai/codex"
        self.native = (
            Path(f"node_modules/@openai/codex-linux-{ARCH}/vendor")
            / f"{platform.machine()}-unknown-linux-musl"
        )
        self.entry = self.home / "codex"
        self.entry.parent.mkdir()
        self.entry.symlink_to(self.package / "bin/codex.js")
        self.install("one")

    def install(self, version):
        (self.package / "bin").mkdir(parents=True)
        native = self.package / self.native
        (native / "bin").mkdir(parents=True)
        (native.parents[1] / "package.json").write_text("{}")
        (self.package / "package.json").write_text(
            json.dumps({"name": "@openai/codex", "version": version})
        )
        (native / "codex-package.json").write_text(
            json.dumps({"entrypoint": "bin/codex", "version": version})
        )
        for path, text in [
            (
                self.entry.resolve(),
                f'#!/bin/sh\nexec "$(dirname "$0")/../{self.native}/bin/codex" "$@"\n',
            ),
            (
                native / "bin/codex",
                f'#!/bin/sh\necho {version}\nread -r go\nexec "$(dirname "$0")/codex-code-mode-host" "$@"\n',
            ),
            (
                native / "bin/codex-code-mode-host",
                f'#!/bin/sh\necho {version}\nprintf "%s\\n" "$@"\n',
            ),
        ]:
            path.write_text(text)
            path.chmod(0o755)

    def pin(self):
        return Path(subprocess.check_output([HELPER, self.entry], text=True, env=self.env).strip())

    def test_host_started_after_upgrade_matches_its_running_cli(self):
        first = self.pin()
        self.assertNotEqual(first, self.entry)
        self.assertEqual(self.pin(), first)
        with subprocess.Popen(
            [first, "a b", "$literal"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        ) as proc:
            self.assertEqual(proc.stdout.readline().strip(), "one")
            # npm replaces a package tree while the prior CLI still runs.
            shutil.rmtree(self.package)
            self.install("two")
            second = self.pin()
            self.assertNotEqual(first, second)
            self.assertEqual(proc.communicate("go\n", timeout=5)[0], "one\na b\n$literal\n")
        self.assertEqual(
            subprocess.check_output([second, "ok"], input="go\n", text=True), "two\ntwo\nok\n"
        )

    def test_concurrent_panes_share_one_complete_install(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            paths = list(pool.map(lambda _: self.pin(), range(10)))
        self.assertEqual(len(set(paths)), 1)
        self.assertEqual(paths[0].parents[1].parent.stat().st_mode & 0o077, 0)

    def test_farm_launch_uses_pinned_command_with_literal_arguments(self):
        capture = self.home / "launch"
        tmux = self.home / "tmux"
        tmux.write_text(
            '#!/bin/bash\nif [[ "$1" == new-window ]]; then\n'
            '  printf "%s" "${@: -1}" > "$CAPTURE"\n  echo 1\nfi\n'
        )
        tmux.chmod(0o755)
        expected = self.pin()
        env = {
            **self.env,
            "PATH": str(self.home) + os.pathsep + self.env["PATH"],
            "CODEX_CMD": "codex",
            "CODEX_ARGS": "",
            "CAPTURE": str(capture),
            "CODEX_ANNOTATOR_AUTOSTART": "0",
            "CODEX_REMAIN_ON_EXIT": "0",
            "CODEXFARM_HISTORY_BACKEND": "legacy",
            "CODEXFARM_RESOURCE_PROTECTION": "0",
            "XDG_STATE_HOME": str(self.home / "state"),
            "XDG_CONFIG_HOME": str(self.home / "config"),
        }
        env.pop("TMUX", None)
        arg = "$value; literal with spaces"
        result = subprocess.run(
            [HELPER.with_name("codex-add"), "-d", str(self.home), "--", arg],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(shlex.split(capture.read_text())[-2:], [str(expected), arg])

    def test_mismatched_or_missing_host_prevents_launch(self):
        (self.package / "package.json").write_text('{"name":"@openai/codex","version":"other"}')
        for phase in ("disagree", "missing"):
            result = subprocess.run(
                [HELPER, self.entry], text=True, capture_output=True, env=self.env
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(phase, result.stderr)
            (self.package / self.native / "bin/codex-code-mode-host").unlink(missing_ok=True)

    def test_custom_wrapper_is_not_executed_or_replaced(self):
        self.entry.unlink()
        self.entry.write_text("#!/bin/sh\nexit 2\n")
        self.entry.chmod(0o755)
        self.assertEqual(self.pin(), self.entry)
        self.assertFalse(Path(self.env["XDG_DATA_HOME"]).exists())
