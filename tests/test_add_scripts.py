import json
import os
import plistlib
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - the farm currently targets tmux hosts
    fcntl = None

REPO_ROOT = Path(__file__).resolve().parent.parent


def make_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class AddScriptsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="add-script-test-"))
        self.tmux_log = self.tmpdir / "tmux.log"

        tmux_stub = """#!/usr/bin/env bash
set -euo pipefail
log="${TMUX_LOG}"
echo "$*" >> "$log"
case "$1" in
  has-session)
    # trigger new-session path
    exit 1
    ;;
  new-window)
    echo "1"
    exit 0
    ;;
  list-panes)
    if [[ -n "${TMUX_LIST_PANES_OUTPUT:-}" ]]; then
      printf '%b\n' "$TMUX_LIST_PANES_OUTPUT"
    fi
    exit 0
    ;;
  show-options)
    case "$*" in
      *"@deep-history-root"*)
        printf '%s\n' "${TMUX_DEEP_HISTORY_ROOT_OUTPUT:-}"
        ;;
      *"@codexfarm-deep-history-integration"*)
        if [[ -n "${TMUX_DEEP_HISTORY_INTEGRATION_STATE_FILE:-}" ]]; then
          cat "$TMUX_DEEP_HISTORY_INTEGRATION_STATE_FILE"
        else
          printf '%s\n' "${TMUX_DEEP_HISTORY_INTEGRATION_OUTPUT:-}"
        fi
        ;;
    esac
    exit 0
    ;;
  set-option)
    if [[ -n "${TMUX_DEEP_HISTORY_INTEGRATION_STATE_FILE:-}" ]]; then
      if [[ "${2:-}" == "-gu" && "${3:-}" == "@codexfarm-deep-history-integration" ]]; then
        : > "$TMUX_DEEP_HISTORY_INTEGRATION_STATE_FILE"
      elif [[ "${3:-}" == "@codexfarm-deep-history-integration" ]]; then
        printf '%s\n' "${4:-}" > "$TMUX_DEEP_HISTORY_INTEGRATION_STATE_FILE"
      fi
    fi
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
"""
        make_executable(self.tmpdir / "tmux", tmux_stub)
        make_executable(self.tmpdir / "codex", "#!/usr/bin/env bash\nexit 0\n")
        make_executable(self.tmpdir / "claude", "#!/usr/bin/env bash\nexit 0\n")
        make_executable(self.tmpdir / "gemini", "#!/usr/bin/env bash\nexit 0\n")

        self.env = os.environ.copy()
        self.env["PATH"] = f"{self.tmpdir}:{self.env.get('PATH', '')}"
        self.env["TMUX_LOG"] = str(self.tmux_log)
        self.env.pop("TMUX", None)
        self.env["XDG_STATE_HOME"] = str(self.tmpdir / "state")
        self.env["XDG_CONFIG_HOME"] = str(self.tmpdir / "config")
        self.env["XDG_DATA_HOME"] = str(self.tmpdir / "data")
        self.env.pop("CODEXFARM_DEEP_HISTORY_BIN", None)
        self.env["HOME"] = str(self.tmpdir)
        # Platform-specific tests must never reach the real launchctl on Macs.
        make_executable(self.tmpdir / "uname", "#!/bin/sh\nprintf 'Linux\\n'\n")
        # Unit tests stub tmux and must not leave a real annotator daemon
        # running after the short-lived codex-add process exits.
        self.env["CODEX_ANNOTATOR_AUTOSTART"] = "0"
        self.env["CODEXFARM_RESTORE_DIAGNOSTICS"] = "0"

    def read_tmux_commands(self) -> list[list[str]]:
        lines = self.tmux_log.read_text(encoding="utf-8").splitlines()
        return [line.split() for line in lines]

    def test_resource_agent_wrapper_preserves_once_interpreted_fragment_and_literal_args(self):
        capture = self.tmpdir / "window-command"
        argv_file = self.tmpdir / "argv.json"
        count = self.tmpdir / "fragment-count"
        target = self.tmpdir / "project"
        target.mkdir()
        tmux = self.tmpdir / "tmux"
        script = tmux.read_text().replace(
            "  new-window)\n", '  new-window)\n    printf %s "${@: -1}" > "$TMUX_CAPTURE_WINDOW"\n'
        )
        tmux.write_text(script)
        provider = self.tmpdir / "provider"
        make_executable(
            provider,
            "#!/usr/bin/env python3\nimport os,sys,json\n"
            + 'if "--help" not in sys.argv: open(os.environ["ARGV_FILE"],"w").write(json.dumps(sys.argv[1:]))\n',
        )
        make_executable(self.tmpdir / "systemctl", "#!/usr/bin/env bash\nexit 1\n")
        env = {
            **self.env,
            "CODEXFARM_RESOURCE_PROTECTION": "1",
            "CODEX_REMAIN_ON_EXIT": "0",
            "CODEX_CMD": str(provider),
            "TMUX_CAPTURE_WINDOW": str(capture),
            "ARGV_FILE": str(argv_file),
            "CODEX_ARGS": '"$(printf x >> ' + str(count) + '; printf trusted)"',
        }
        literal = "$value; `data`"
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-add", "-d", str(target), "--", literal],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        command = capture.read_text()
        self.assertIn("codex-job run --role agent --", command)
        execute = subprocess.run(
            ["bash", "-c", command], cwd=target, env=env, text=True, capture_output=True, timeout=8
        )
        self.assertEqual(execute.returncode, 0, execute.stderr)
        self.assertEqual(json.loads(argv_file.read_text()), ["trusted", literal])
        self.assertEqual(count.read_text(), "x")

    def test_resource_private_settings_optin_and_inaccessible_lookup_failopen(self):
        from unittest.mock import patch

        from codex_looper.resource_config import ResourceSettings, write_settings

        with patch.dict(os.environ, self.env, clear=True):
            path = write_settings(ResourceSettings(protect_agents=True))
        for private, expected in [(True, True), (False, False)]:
            path.chmod(0o600 if private else 0o644)
            capture = self.tmpdir / "capture"
            tmux = self.tmpdir / "tmux"
            script = tmux.read_text()
            if "TMUX_CAPTURE_WINDOW" not in script:
                tmux.write_text(
                    script.replace(
                        "  new-window)\n",
                        '  new-window)\n    printf %s "${@: -1}" > "$TMUX_CAPTURE_WINDOW"\n',
                    )
                )
            env = {**self.env, "TMUX_CAPTURE_WINDOW": str(capture)}
            result = subprocess.run(
                [REPO_ROOT / "bin/codex-add", "-d", str(self.tmpdir)],
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual("codex-job run --role agent --" in capture.read_text(), expected)
            if not private:
                self.assertIn("optional resource settings unavailable", result.stderr)

    def test_background_annotator_does_not_hold_launcher_output_open(self):
        ready = self.tmpdir / "annotator-ready"
        release = self.tmpdir / "annotator-release"
        annotator = self.tmpdir / "annotator"
        make_executable(
            annotator,
            f"""#!/bin/sh
: > "{ready}"
while [ ! -e "{release}" ]; do sleep 0.02; done
""",
        )
        process = subprocess.Popen(
            [REPO_ROOT / "bin/codex-add", "-d", str(self.tmpdir)],
            env={
                **self.env,
                "CODEX_ANNOTATOR_AUTOSTART": "1",
                "CODEX_ANNOTATOR_BIN": str(annotator),
                "CODEXFARM_HISTORY_BACKEND": "legacy",
            },
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertIn("Started codex", stdout)
            deadline = time.monotonic() + 2
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready.exists(), "annotator must start while launcher output closes")
        finally:
            release.touch()
            process.communicate(timeout=5)

    def test_help_does_not_require_tmux_or_agent(self):
        env = self.env.copy()
        sparse_path = self.tmpdir / "sparse-path"
        sparse_path.mkdir()
        for command in ["bash", "basename", "cat", "tr"]:
            system_path = shutil.which(command)
            if not system_path:
                raise RuntimeError(f"Missing required test command: {command}")
            (sparse_path / command).symlink_to(system_path)
        env["PATH"] = str(sparse_path)

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "--help"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0)
        self.assertIn("Usage:", result.stdout)
        normalized_stdout = " ".join(result.stdout.split())
        self.assertIn("CODEX_ARGS, CLAUDE_ARGS, and GEMINI_ARGS", normalized_stdout)
        self.assertNotIn("not found", result.stderr)

    def test_claude_add_passthrough_and_shorthand(self):
        target_dir = self.tmpdir / "proj"
        target_dir.mkdir(parents=True, exist_ok=True)

        subprocess.run(
            [REPO_ROOT / "bin" / "claude-add", "-d", "-dsp", str(target_dir)],
            check=True,
            env=self.env,
        )

        commands = self.read_tmux_commands()
        new_window = [cmd for cmd in commands if cmd and cmd[0] == "new-window"]
        self.assertEqual(len(new_window), 1, f"Unexpected tmux commands: {commands}")
        self.assertIn("-t", new_window[0])
        self.assertIn("codexfarm", new_window[0], "Session should default to codexfarm")
        self.assertIn(
            "claude --dangerously-skip-permissions",
            " ".join(new_window[0]),
            "claude command should receive expanded -dsp flag",
        )

    def test_restore_launch_overrides_inherited_provider_settings(self):
        target_dir = self.tmpdir / "restored"
        target_dir.mkdir()
        session_id = "54f5b65c-a31c-4aa1-b91b-896b35e2a759"
        for provider in ("claude", "gemini"):
            with self.subTest(provider=provider):
                self.tmux_log.unlink(missing_ok=True)
                env = {
                    **self.env,
                    "CODEXFARM_RESTORE_PID": str(os.getpid()),
                    "CODEX_TOOL_NAME": provider,
                    "CODEX_SESSION": "restored-farm",
                    "CODEX_NAME": "saved-name",
                    "CODEX_CMD": provider,
                    "CODEX_ARGS": f"--resume {session_id}",
                    f"{provider.upper()}_SESSION": "wrong-farm",
                    f"{provider.upper()}_NAME": "wrong-name",
                    f"{provider.upper()}_CMD": "wrong-command",
                    f"{provider.upper()}_ARGS": "--resume latest",
                }
                result = subprocess.run(
                    [REPO_ROOT / "bin/codex-add", "-d", str(target_dir)],
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                commands = self.read_tmux_commands()
                new_window = next(cmd for cmd in commands if cmd[0] == "new-window")
                self.assertIn("restored-farm", new_window)
                self.assertIn("saved-name", new_window)
                command_text = " ".join(new_window)
                self.assertIn(f"{provider} --resume {session_id}", command_text)
                self.assertNotIn("latest", command_text)

    def test_codex_add_passes_unknown_flags_to_tool(self):
        target_dir = self.tmpdir / "proj2"
        target_dir.mkdir(parents=True, exist_ok=True)

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", "--some-flag", str(target_dir)],
            check=True,
            env=self.env,
        )

        commands = self.read_tmux_commands()
        new_window = [cmd for cmd in commands if cmd and cmd[0] == "new-window"]
        self.assertEqual(len(new_window), 1)
        self.assertIn("codex --some-flag", " ".join(new_window[0]))

    def test_supported_codex_tui_uses_its_own_server(self):
        make_executable(
            self.tmpdir / "codex",
            '#!/usr/bin/env bash\n[ "${1:-}" != --help ] || echo "  --no-daemon"\n',
        )
        target = self.tmpdir / "project"
        target.mkdir()
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-add", "-d", str(target)],
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        launch = next(cmd for cmd in self.read_tmux_commands() if cmd[0] == "new-window")
        self.assertIn("codex --no-daemon", " ".join(launch))

    def test_supported_codex_exact_resume_keeps_config_and_session_id(self):
        make_executable(
            self.tmpdir / "codex",
            '#!/usr/bin/env bash\n[ "${1:-}" != --help ] || echo "  --no-daemon"\n',
        )
        target = self.tmpdir / "project"
        target.mkdir()
        session_id = "123e4567-e89b-42d3-a456-426614174001"
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-add", "-d", str(target)],
            env={
                **self.env,
                "CODEX_ARGS": f"-c check_for_update_on_startup=false resume {session_id}",
            },
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        launch = " ".join(next(cmd for cmd in self.read_tmux_commands() if cmd[0] == "new-window"))
        self.assertIn("codex --no-daemon -c check_for_update_on_startup=false resume", launch)
        self.assertIn(session_id, launch)
        self.assertEqual(launch.count("--no-daemon"), 1)

    def test_codex_daemon_flag_is_not_added_to_remote_or_noninteractive_commands(self):
        make_executable(
            self.tmpdir / "codex",
            '#!/usr/bin/env bash\n[ "${1:-}" != --help ] || echo "  --no-daemon"\n',
        )
        target = self.tmpdir / "project"
        target.mkdir()
        cases = [
            (["--remote", "unix:///tmp/server"], ""),
            (["resume", "--remote=unix:///tmp/server"], ""),
            (["exec", "inspect the workspace"], ""),
            ([], "-c model=example exec 'inspect the workspace'"),
            ([], "app-server --listen stdio://"),
            ([], "--remote unix:///tmp/server resume --last"),
        ]
        for arguments, trusted_args in cases:
            with self.subTest(arguments=arguments, trusted_args=trusted_args):
                self.tmux_log.unlink(missing_ok=True)
                result = subprocess.run(
                    [REPO_ROOT / "bin/codex-add", "-d", str(target), "--", *arguments],
                    env={**self.env, "CODEX_ARGS": trusted_args},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                launch = " ".join(
                    next(cmd for cmd in self.read_tmux_commands() if cmd[0] == "new-window")
                )
                self.assertNotIn("--no-daemon", launch)

    def test_local_codex_option_values_and_literal_prompts_keep_individual_server_mode(self):
        make_executable(
            self.tmpdir / "codex",
            '#!/usr/bin/env bash\n[ "${1:-}" != --help ] || echo "  --no-daemon"\n',
        )
        target = self.tmpdir / "project"
        target.mkdir()
        session_id = "123e4567-e89b-42d3-a456-426614174001"
        for arguments, trusted_args in (
            (["--profile", "review"], ""),
            (["resume", session_id, "review"], ""),
            (["compare X & Y"], ""),
            ([], "--profile review resume " + session_id + " 'compare X & Y'"),
        ):
            with self.subTest(arguments=arguments, trusted_args=trusted_args):
                self.tmux_log.unlink(missing_ok=True)
                result = subprocess.run(
                    [REPO_ROOT / "bin/codex-add", "-d", str(target), "--", *arguments],
                    env={**self.env, "CODEX_ARGS": trusted_args},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                launch = " ".join(
                    next(cmd for cmd in self.read_tmux_commands() if cmd[0] == "new-window")
                )
                self.assertIn("codex --no-daemon", launch)

    def test_explicit_codex_daemon_flag_is_not_duplicated(self):
        make_executable(
            self.tmpdir / "codex",
            '#!/usr/bin/env bash\n[ "${1:-}" != --help ] || echo "  --no-daemon"\n',
        )
        target = self.tmpdir / "project"
        target.mkdir()
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-add", "-d", str(target), "--", "--no-daemon"],
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        launch = " ".join(next(cmd for cmd in self.read_tmux_commands() if cmd[0] == "new-window"))
        self.assertEqual(launch.count("--no-daemon"), 1)

    def test_older_codex_and_failed_help_probe_preserve_supported_invocation(self):
        target = self.tmpdir / "project"
        target.mkdir()
        for help_status in (0, 1):
            with self.subTest(help_status=help_status):
                self.tmux_log.unlink(missing_ok=True)
                make_executable(
                    self.tmpdir / "codex",
                    f'#!/usr/bin/env bash\n[ "${{1:-}}" != --help ] || exit {help_status}\n',
                )
                result = subprocess.run(
                    [REPO_ROOT / "bin/codex-add", "-d", str(target)],
                    env=self.env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                launch = " ".join(
                    next(cmd for cmd in self.read_tmux_commands() if cmd[0] == "new-window")
                )
                self.assertNotIn("--no-daemon", launch)

    def test_codex_help_probe_cannot_stall_window_creation(self):
        # Bound a genuinely stuck probe, without assuming a particular host's
        # total process-startup speed (notably different on macOS).
        make_executable(self.tmpdir / "codex", "#!/usr/bin/env bash\nexec sleep 30\n")
        target = self.tmpdir / "project"
        target.mkdir()
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-add", "-d", str(target)],
            env=self.env,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        launch = " ".join(next(cmd for cmd in self.read_tmux_commands() if cmd[0] == "new-window"))
        self.assertNotIn("--no-daemon", launch)

    def test_codex_add_allows_native_title_updates_by_default(self):
        target_dir = self.tmpdir / "proj-native-title"
        target_dir.mkdir(parents=True, exist_ok=True)
        env = self.env.copy()
        env["CODEX_ANNOTATOR_AUTOSTART"] = "0"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            check=True,
            env=env,
        )

        commands = self.read_tmux_commands()
        title_lock_commands = [
            cmd
            for cmd in commands
            if cmd
            and cmd[0] in {"set-option", "set-window-option", "rename-window"}
            and any(value in cmd for value in ["allow-rename", "automatic-rename"])
        ]
        self.assertEqual(title_lock_commands, [], f"Unexpected title locks: {commands}")

    def test_codex_add_sets_stable_managed_pane_identity(self):
        target_dir = self.tmpdir / "proj-stable-identity"
        target_dir.mkdir(parents=True, exist_ok=True)
        env = self.env.copy()
        env["CODEX_ANNOTATOR_AUTOSTART"] = "0"
        env["CODEX_NAME"] = "stable-api"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        commands = self.read_tmux_commands()
        new_window = next(command for command in commands if command[0] == "new-window")
        self.assertIn("CODEXFARM_MANAGED=1", new_window)
        self.assertIn("CODEXFARM_PROVIDER=codex", new_window)
        self.assertIn("CODEXFARM_WINDOW_NAME=stable-api", new_window)
        self.assertIn(
            [
                "set-option",
                "-p",
                "-t",
                "codexfarm:1.0",
                "@codexfarm_name",
                "stable-api",
            ],
            commands,
        )
        self.assertIn(
            [
                "set-option",
                "-p",
                "-t",
                "codexfarm:1.0",
                "@codexfarm_provider",
                "codex",
            ],
            commands,
        )

    def test_wrapped_shell_records_original_executable_and_literal_arguments(self):
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-add", "-d", str(self.tmpdir), "--", "literal $value"],
            env={
                **self.env,
                "CODEX_CMD": "bash",
                "CODEX_ARGS": "-l",
                "CODEXFARM_RESOURCE_PROTECTION": "1",
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.tmux_log.read_text().splitlines()
        self.assertTrue(any(line.endswith("@codexfarm_launch_command bash") for line in lines))
        self.assertTrue(
            any(line.endswith(r"@codexfarm_launch_args -l literal\ \$value") for line in lines)
        )
        self.assertTrue(any("codex-job run --role agent -- bash" in line for line in lines))

    def test_codex_add_does_not_label_a_custom_command_as_a_provider(self):
        target_dir = self.tmpdir / "proj-custom-command"
        target_dir.mkdir(parents=True, exist_ok=True)
        make_executable(self.tmpdir / "custom-agent", "#!/usr/bin/env bash\nexit 0\n")
        env = self.env.copy()
        env["CODEX_ANNOTATOR_AUTOSTART"] = "0"
        env["CODEX_CMD"] = "custom-agent"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        commands = self.read_tmux_commands()
        provider_options = [
            command
            for command in commands
            if command and command[0] == "set-option" and "@codexfarm_provider" in command
        ]
        self.assertEqual(provider_options, [])

    def test_codex_add_hook_environment_follows_an_explicit_provider_command(self):
        target_dir = self.tmpdir / "proj-explicit-claude"
        target_dir.mkdir(parents=True, exist_ok=True)
        env = self.env.copy()
        env["CODEX_ANNOTATOR_AUTOSTART"] = "0"
        env["CODEX_CMD"] = "claude"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        commands = self.read_tmux_commands()
        new_window = next(command for command in commands if command[0] == "new-window")
        self.assertIn("CODEXFARM_PROVIDER=claude", new_window)
        self.assertIn(
            [
                "set-option",
                "-p",
                "-t",
                "codexfarm:1.0",
                "@codexfarm_provider",
                "claude",
            ],
            commands,
        )

    def test_codex_add_uses_unique_logs_for_same_name_and_second(self):
        target_dir = self.tmpdir / "same-name"
        target_dir.mkdir(parents=True, exist_ok=True)
        make_executable(
            self.tmpdir / "date",
            "#!/usr/bin/env bash\nprintf '20260715-120000\\n'\n",
        )
        env = self.env.copy()
        env["CODEX_ANNOTATOR_AUTOSTART"] = "0"

        for _ in range(2):
            subprocess.run(
                [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
                check=True,
                env=env,
            )

        log_files = list((Path(env["XDG_STATE_HOME"]) / "codexfarm" / "logs").glob("*.log"))
        self.assertEqual(len(log_files), 2)
        self.assertEqual(len({path.name for path in log_files}), 2)
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in log_files))

    def test_codex_add_returns_to_shell_after_command_exit_by_default(self):
        target_dir = self.tmpdir / "proj-remain"
        target_dir.mkdir(parents=True, exist_ok=True)

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            check=True,
            env=self.env,
        )

        commands = self.read_tmux_commands()
        launch = next(cmd for cmd in commands if cmd[0] == "new-window")
        self.assertIn(f"CODEXFARM_PANE_RUNNER={REPO_ROOT}/bin/codex-pane-shell", launch)
        self.assertIn('exec "$CODEXFARM_PANE_RUNNER" codex', " ".join(launch))

    def test_codex_add_can_disable_remain_on_exit(self):
        target_dir = self.tmpdir / "proj-close-on-exit"
        target_dir.mkdir(parents=True, exist_ok=True)
        env = self.env.copy()
        env["CODEX_REMAIN_ON_EXIT"] = "0"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            check=True,
            env=env,
        )

        commands = self.read_tmux_commands()
        launch = " ".join(next(cmd for cmd in commands if cmd[0] == "new-window"))
        self.assertIn("remain-on-exit off", launch)
        self.assertNotIn('exec "$CODEXFARM_PANE_RUNNER"', launch)

    def test_codex_add_survives_log_pipe_race_after_fast_exit(self):
        target_dir = self.tmpdir / "proj-fast-exit"
        target_dir.mkdir(parents=True, exist_ok=True)

        tmux_stub = """#!/usr/bin/env bash
set -euo pipefail
log="${TMUX_LOG}"
echo "$*" >> "$log"
case "$1" in
  has-session)
    exit 1
    ;;
  new-window)
    echo "1"
    exit 0
    ;;
  pipe-pane)
    echo "target pane has exited" >&2
    exit 1
    ;;
  *)
    exit 0
    ;;
esac
"""
        make_executable(self.tmpdir / "tmux", tmux_stub)

        env = self.env.copy()
        env["CODEX_ANNOTATOR_AUTOSTART"] = "0"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Started codex in codexfarm:1", result.stdout)
        self.assertIn("warning: unable to attach log pipe", result.stderr)

    def test_codex_add_auto_backend_reports_missing_deep_history(self):
        target_dir = self.tmpdir / "proj-auto-history-fallback"
        target_dir.mkdir(parents=True, exist_ok=True)
        env = self.env.copy()
        env["CODEX_ANNOTATOR_AUTOSTART"] = "0"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("tmux-deep-history is not installed", result.stderr)
        self.assertIn("setup.sh --with-deep-history", result.stderr)
        self.assertIn("History backend: legacy", result.stdout)

    def test_codex_add_auto_uses_deep_history_as_single_pipe_owner(self):
        target_dir = self.tmpdir / "proj-deep-history"
        target_dir.mkdir(parents=True, exist_ok=True)
        deep_history_log = self.tmpdir / "deep-history.log"
        deep_history = self.tmpdir / "tmux-deep-history"
        make_executable(
            deep_history,
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = codexfarm-integration-version ]; then\n'
            "  printf '%s\\n' 4\n"
            "  exit 0\n"
            "fi\n"
            f'printf \'python=%s command=%s\\n\' "${{TMUX_DEEP_HISTORY_PYTHON:-}}" "$*" >> {deep_history_log}\n'
            "exit 0\n",
        )
        env = self.env.copy()
        env["CODEXFARM_DEEP_HISTORY_BIN"] = str(deep_history)
        env["CODEXFARM_DEEP_HISTORY_PYTHON_BIN"] = sys.executable
        env["TMUX_LIST_PANES_OUTPUT"] = "0:"
        env["CODEX_ANNOTATOR_AUTOSTART"] = "0"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        tmux_commands = self.read_tmux_commands()
        self.assertFalse(any(command[0] == "pipe-pane" for command in tmux_commands))
        self.assertTrue(
            any("@deep-history-auto-start off" in " ".join(command) for command in tmux_commands)
        )
        self.assertTrue(
            any(
                "@deep-history-seamless-pageup on" in " ".join(command) for command in tmux_commands
            )
        )
        self.assertTrue(
            any(
                "@codexfarm-deep-history-integration 4:on" in " ".join(command)
                for command in tmux_commands
            )
        )
        deep_commands = []
        for _ in range(100):
            deep_commands = deep_history_log.read_text(encoding="utf-8").splitlines()
            if len(deep_commands) >= 3:
                break
            time.sleep(0.01)
        self.assertEqual(deep_commands[0], f"python={sys.executable} command=install")
        self.assertIn(
            f"python={sys.executable} command=start -t codexfarm:1 --mirror-output",
            deep_commands[1],
        )
        self.assertEqual(deep_commands[2], f"python={sys.executable} command=start-all")
        self.assertTrue(
            any("@deep-history-auto-start on" in " ".join(command) for command in tmux_commands)
        )
        self.assertTrue(
            any(
                command[:4] == ["set-environment", "-g", "TMUX_DEEP_HISTORY_PYTHON", sys.executable]
                for command in tmux_commands
            )
        )
        self.assertTrue(
            any(
                command[:5]
                == [
                    "set-environment",
                    "-t",
                    "codexfarm",
                    "TMUX_DEEP_HISTORY_PYTHON",
                    sys.executable,
                ]
                for command in tmux_commands
            )
        )
        new_window = next(command for command in tmux_commands if command[0] == "new-window")
        self.assertIn("-e", new_window)
        self.assertIn(f"TMUX_DEEP_HISTORY_PYTHON={sys.executable}", new_window)
        self.assertIn("History backend: deep-history", result.stdout)
        log_files = list((Path(env["XDG_STATE_HOME"]) / "codexfarm" / "logs").glob("*.log"))
        self.assertEqual(len(log_files), 1)
        self.assertEqual(log_files[0].stat().st_mode & 0o777, 0o600)

    def test_codex_add_reinstalls_after_stale_launcher_invalidates_current_marker(self):
        target_dir = self.tmpdir / "proj-stale-deep-history"
        target_dir.mkdir(parents=True, exist_ok=True)
        plugin_root = self.tmpdir / "stale-plugin"
        deep_history = plugin_root / "bin" / "tmux-deep-history"
        deep_history_log = self.tmpdir / "stale-deep-history.log"
        integration_state = self.tmpdir / "deep-history-integration"
        integration_state.write_text("4:on\n", encoding="utf-8")
        deep_history.parent.mkdir(parents=True)
        make_executable(
            deep_history,
            f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {deep_history_log}\nexit 0\n",
        )
        env = self.env.copy()
        env["CODEXFARM_DEEP_HISTORY_BIN"] = str(deep_history)
        env["CODEXFARM_DEEP_HISTORY_PYTHON_BIN"] = sys.executable
        env["TMUX_DEEP_HISTORY_ROOT_OUTPUT"] = str(plugin_root)
        env["TMUX_DEEP_HISTORY_INTEGRATION_STATE_FILE"] = str(integration_state)

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("deep-history integration is out of date", result.stderr)
        self.assertIn("setup.sh --with-deep-history", result.stderr)
        self.assertIn("History backend: legacy", result.stdout)
        self.assertEqual(integration_state.read_text(encoding="utf-8"), "")
        self.assertEqual(
            deep_history_log.read_text(encoding="utf-8").splitlines(),
            ["codexfarm-integration-version"],
        )
        self.assertFalse(
            any(
                "@codexfarm-deep-history-integration 4:on" in " ".join(command)
                for command in self.read_tmux_commands()
            )
        )
        for table in ("copy-mode", "copy-mode-vi"):
            self.assertIn(
                ["bind-key", "-T", table, "PPage", "send-keys", "-X", "page-up"],
                self.read_tmux_commands(),
            )

        repaired_target = self.tmpdir / "proj-repaired-deep-history"
        repaired_target.mkdir(parents=True, exist_ok=True)
        make_executable(
            deep_history,
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = codexfarm-integration-version ]; then\n'
            "  printf '%s\\n' 4\n"
            "  exit 0\n"
            "fi\n"
            f"printf '%s\\n' \"$*\" >> {deep_history_log}\n"
            "exit 0\n",
        )

        repaired = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(repaired_target)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertIn("History backend: deep-history", repaired.stdout)
        self.assertIn("install", deep_history_log.read_text(encoding="utf-8").splitlines())
        self.assertEqual(integration_state.read_text(encoding="utf-8"), "4:on\n")

    def test_codex_add_falls_back_when_deep_history_start_fails(self):
        target_dir = self.tmpdir / "proj-deep-history-fallback"
        target_dir.mkdir(parents=True, exist_ok=True)
        deep_history = self.tmpdir / "tmux-deep-history-failure"
        make_executable(
            deep_history,
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = codexfarm-integration-version ]; then\n'
            "  printf '%s\\n' 4\n"
            "  exit 0\n"
            "fi\n"
            "if [ \"${1:-}\" = start ]; then echo 'simulated start failure' >&2; exit 1; fi\n"
            "exit 0\n",
        )
        env = self.env.copy()
        env["CODEXFARM_HISTORY_BACKEND"] = "deep-history"
        env["CODEXFARM_DEEP_HISTORY_BIN"] = str(deep_history)
        env["CODEX_ANNOTATOR_AUTOSTART"] = "0"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(command[0] == "pipe-pane" for command in self.read_tmux_commands()))
        self.assertIn("falling back to legacy pane logging", result.stderr)
        self.assertIn("simulated start failure", result.stderr)
        self.assertIn("History backend: legacy", result.stdout)
        self.assertFalse(
            any(
                "@deep-history-auto-start on" in " ".join(command)
                for command in self.read_tmux_commands()
            )
        )

    def test_codex_add_rejects_invalid_history_backend(self):
        target_dir = self.tmpdir / "proj-invalid-history"
        target_dir.mkdir(parents=True, exist_ok=True)
        env = self.env.copy()
        env["CODEXFARM_HISTORY_BACKEND"] = "invalid"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("Invalid CODEXFARM_HISTORY_BACKEND", result.stderr)

    def test_codex_add_legacy_backend_disables_deep_history_hooks(self):
        target_dir = self.tmpdir / "proj-legacy-history"
        target_dir.mkdir(parents=True, exist_ok=True)
        env = self.env.copy()
        env["CODEXFARM_HISTORY_BACKEND"] = "legacy"
        env["CODEX_ANNOTATOR_AUTOSTART"] = "0"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("History backend: legacy", result.stdout)
        self.assertTrue(
            any(
                "@deep-history-auto-start off" in " ".join(command)
                for command in self.read_tmux_commands()
            )
        )

    def test_codex_add_rejects_invalid_deep_history_pageup_setting(self):
        target_dir = self.tmpdir / "proj-invalid-history-pageup"
        target_dir.mkdir(parents=True, exist_ok=True)
        env = self.env.copy()
        env["CODEXFARM_DEEP_HISTORY_SEAMLESS_PAGEUP"] = "sometimes"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("Invalid CODEXFARM_DEEP_HISTORY_SEAMLESS_PAGEUP", result.stderr)

    def test_gemini_add_uses_named_session(self):
        target_dir = self.tmpdir / "proj-gemini"
        target_dir.mkdir(parents=True, exist_ok=True)

        subprocess.run(
            [REPO_ROOT / "bin" / "gemini-add", "work", str(target_dir)],
            check=True,
            env=self.env,
        )

        commands = self.read_tmux_commands()
        new_window = [cmd for cmd in commands if cmd and cmd[0] == "new-window"]
        self.assertEqual(len(new_window), 1, f"Unexpected tmux commands: {commands}")
        self.assertIn("work", new_window[0], "Named farm should be used as session")
        self.assertIn(
            "gemini",
            " ".join(new_window[0]),
            "gemini wrapper should launch the gemini tool",
        )
        registry = Path(self.env["XDG_STATE_HOME"]) / "codexfarm" / "managed_sessions"
        self.assertEqual(registry.read_text(encoding="utf-8").splitlines(), ["work"])

    def test_codex_add_single_named_session_uses_current_directory(self):
        target_dir = self.tmpdir / "proj-current"
        target_dir.mkdir(parents=True, exist_ok=True)

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "work"],
            check=True,
            env=self.env,
            cwd=target_dir,
        )

        commands = self.read_tmux_commands()
        new_window = [cmd for cmd in commands if cmd and cmd[0] == "new-window"]
        self.assertEqual(len(new_window), 1, f"Unexpected tmux commands: {commands}")
        command = " ".join(new_window[0])
        self.assertIn("-t work", command)
        self.assertIn(f"-c {target_dir.resolve()}", command)

    def test_autoservice_choice_persist_no(self):
        target_dir = self.tmpdir / "proj3"
        target_dir.mkdir(parents=True, exist_ok=True)

        env = self.env.copy()
        env["CODEX_AUTOSERVICE_CHOICE"] = "no"
        env["SYSTEMCTL_BIN"] = str(self.tmpdir / "systemctl")
        make_executable(self.tmpdir / "systemctl", "#!/usr/bin/env bash\nexit 0\n")

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            check=True,
            env=env,
        )

        choice_file = Path(env["XDG_STATE_HOME"]) / "codexfarm" / "autoservice_choice"
        self.assertTrue(choice_file.exists())
        self.assertEqual(choice_file.read_text().strip(), "no")

    def test_autoservice_install_creates_units(self):
        target_dir = self.tmpdir / "proj4"
        target_dir.mkdir(parents=True, exist_ok=True)

        systemctl_log = self.tmpdir / "systemctl.log"
        systemctl_stub = f"""#!/usr/bin/env bash
echo "$*" >> "{systemctl_log}"
exit 0
"""
        make_executable(self.tmpdir / "systemctl", systemctl_stub)

        env = self.env.copy()
        env["CODEX_AUTOSERVICE_CHOICE"] = "yes"
        env["SYSTEMCTL_BIN"] = str(self.tmpdir / "systemctl")

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-add", "-d", str(target_dir)],
            check=True,
            env=env,
        )

        systemd_dir = Path(env["XDG_CONFIG_HOME"]) / "systemd" / "user"
        autosave = systemd_dir / "codex-autosave.service"
        autosave_timer = systemd_dir / "codex-autosave.timer"
        autorestore = systemd_dir / "codex-autorestore.service"
        self.assertTrue(autosave.exists(), "autosave unit missing")
        self.assertTrue(autosave_timer.exists(), "autosave timer missing")
        self.assertTrue(autorestore.exists(), "autorestore unit missing")
        autosave_content = autosave.read_text()
        autosave_timer_content = autosave_timer.read_text()
        autorestore_content = autorestore.read_text()
        self.assertIn("codex-save", autosave_content)
        self.assertIn("After=tmux.service codex-autorestore.service", autosave_content)
        self.assertIn("--all-registered", autosave_content)
        self.assertIn("ExecStart=", autosave_content)
        self.assertIn("OnCalendar=*-*-* *:0/5:00", autosave_timer_content)
        self.assertIn("codex-save --all-registered", autosave_content)
        self.assertNotIn("codex-backup", autosave_content)
        self.assertNotIn("CODEXFARM_BACKUP_KEEP", autosave_content)
        self.assertIn("Nice=10", autosave_content)
        self.assertIn("IOSchedulingClass=idle", autosave_content)
        self.assertIn('Environment="PATH=', autosave_content)
        self.assertIn("Unit=codex-autosave.service", autosave_timer_content)
        self.assertIn("codex-restore", autorestore_content)
        self.assertIn("--all-registered", autorestore_content)
        self.assertIn("--best-effort", autosave_content)
        self.assertIn("KillMode=process", autorestore_content)
        self.assertIn("--skip-active", autorestore_content)

        choice_file = Path(env["XDG_STATE_HOME"]) / "codexfarm" / "autoservice_choice"
        self.assertEqual(choice_file.read_text().strip(), "yes")

        systemctl_calls = systemctl_log.read_text().splitlines()
        self.assertTrue(any("--user" in line for line in systemctl_calls))
        self.assertTrue(
            any("codex-autosave.timer" in line for line in systemctl_calls),
            f"Expected timer-related systemctl calls, got: {systemctl_calls}",
        )
        self.assertEqual(
            [line.split() for line in systemctl_calls if "start" in line.split()],
            [["--user", "start", "codex-autosave.timer"]],
            "Installation must not launch a bulk restore",
        )

    def test_explicit_autoservice_refresh_does_not_start_restore(self):
        manager_log = self.tmpdir / "systemctl-refresh.log"
        make_executable(
            self.tmpdir / "systemctl",
            f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{manager_log}"\n',
        )
        result = self.run_install()

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [line.split() for line in manager_log.read_text().splitlines()]
        self.assertIn(["--user", "daemon-reload"], calls)
        self.assertIn(
            ["--user", "enable", "codex-autosave.timer", "codex-autorestore.service"], calls
        )
        self.assertEqual(
            [call for call in calls if "start" in call or "--now" in call],
            [["--user", "start", "codex-autosave.timer"]],
        )

    def run_install(self, *flags):
        return subprocess.run(
            [REPO_ROOT / "bin/codex-add", "--install-autoservice", *flags],
            env=self.env,
            capture_output=True,
            text=True,
        )

    def test_save_only_installs_timer_without_creating_or_starting_restore(self):
        log = self.tmpdir / "systemctl.log"
        make_executable(
            self.tmpdir / "systemctl", '#!/bin/sh\nprintf "%s\\n" "$*" >> "' + str(log) + '"\n'
        )
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-add", "--install-autosave"],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        units = Path(self.env["XDG_CONFIG_HOME"]) / "systemd/user"
        self.assertTrue((units / "codex-autosave.timer").exists())
        self.assertFalse((units / "codex-autorestore.service").exists())
        mutations = [
            line for line in log.read_text().splitlines() if " enable " in line or " start " in line
        ]
        self.assertEqual(
            mutations, ["--user enable codex-autosave.timer", "--user start codex-autosave.timer"]
        )

    def test_macos_install_uses_launchd_and_preserves_independent_archive_consent(self):
        make_executable(self.tmpdir / "uname", "#!/bin/sh\nprintf 'Darwin\\n'\n")
        log = self.tmpdir / "launchctl.log"
        marker = self.tmpdir / "loaded"
        make_executable(
            self.tmpdir / "launchctl",
            f"""#!/bin/sh
printf '%s\\n' "$*" >> '{log}'
case "$1" in
  print-disabled) echo 'disabled services = {{}}' ;;
  print) test -f '{marker}' ;;
  bootstrap) touch '{marker}' ;;
  bootout) rm -f '{marker}' ;;
  *) exit 71 ;;
esac
""",
        )
        self.env["LAUNCHCTL_BIN"] = str(self.tmpdir / "launchctl")
        for flags, expected in (
            (("--install-autosave",), "no"),
            (("--install-autoservice", "--with-conversation-backups"), "yes"),
            (("--install-autosave",), "yes"),
        ):
            result = subprocess.run(
                [REPO_ROOT / "bin/codex-add", *flags],
                env=self.env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            plist = Path(self.env["HOME"]) / "Library/LaunchAgents/com.codexfarm.autosave.plist"
            value = plistlib.loads(plist.read_bytes())
            self.assertEqual("--archive" in value["ProgramArguments"], expected == "yes")
        self.assertFalse((Path(self.env["XDG_CONFIG_HOME"]) / "systemd").exists())
        self.assertFalse(self.tmux_log.exists())
        self.assertFalse(
            any(
                "bootstrap" in line and "autorestore" in line
                for line in log.read_text().splitlines()
            )
        )

    def test_macos_disabled_restore_refuses_even_save_only_before_registry_changes(self):
        make_executable(self.tmpdir / "uname", "#!/bin/sh\nprintf 'Darwin\\n'\n")
        make_executable(
            self.tmpdir / "launchctl",
            "#!/bin/sh\necho '\"com.codexfarm.autorestore\" => disabled'\n",
        )
        self.env["LAUNCHCTL_BIN"] = str(self.tmpdir / "launchctl")
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-add", "--install-autosave"],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("preserving operator choice", result.stderr)
        self.assertFalse((Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm/farms.tsv").exists())
        self.assertFalse(
            (Path(self.env["XDG_STATE_HOME"]) / "codexfarm/autoservice_choice").exists()
        )
        self.assertFalse(self.tmux_log.exists())

    def test_explicit_archive_service_consent_is_separate_and_preserved(self):
        make_executable(self.tmpdir / "systemctl", "#!/bin/sh\nexit 0\n")
        state = Path(self.env["XDG_STATE_HOME"]) / "codexfarm"
        state.mkdir(parents=True)
        (state / "autoservice_choice").write_text("yes\n")
        unit = Path(self.env["XDG_CONFIG_HOME"]) / "systemd/user/codex-autosave.service"
        for flags, choice in (
            ((), "no"),
            (("--with-conversation-backups",), "yes"),
            ((), "yes"),
            (("--without-conversation-backups",), "no"),
            ((), "no"),
        ):
            with self.subTest(flags=flags, choice=choice):
                result = self.run_install(*flags)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((state / "conversation_backup_choice").read_text().strip(), choice)
                content = unit.read_text()
                if choice == "yes":
                    self.assertIn("codex-backup --archive --min-age 3600", content)
                else:
                    self.assertIn("codex-save --all-registered", content)
                    self.assertNotIn("codex-backup", content)
                self.assertIn("TimeoutStartSec=3min", content)
                self.assertIn("Nice=10", content)
                self.assertIn("IOSchedulingClass=idle", content)

    def test_backup_service_flags_require_install_and_reject_conflicts_early(self):
        for flags in (
            ("--with-conversation-backups",),
            ("--without-conversation-backups",),
            ("--install-autosave", "--with-conversation-backups"),
            (
                "--install-autoservice",
                "--with-conversation-backups",
                "--without-conversation-backups",
            ),
        ):
            result = subprocess.run(
                [REPO_ROOT / "bin/codex-add", *flags], env=self.env, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertFalse(self.tmux_log.exists())
            self.assertFalse((Path(self.env["XDG_STATE_HOME"]) / "codexfarm").exists())

    def test_normal_stored_yes_registers_farm_without_service_changes(self):
        state = Path(self.env["XDG_STATE_HOME"]) / "codexfarm"
        state.mkdir(parents=True)
        (state / "autoservice_choice").write_text("yes\n")
        units = Path(self.env["XDG_CONFIG_HOME"]) / "systemd/user"
        units.mkdir(parents=True)
        sentinel = units / "codex-autosave.service"
        sentinel.write_text("operator unit\n")
        manager_log = self.tmpdir / "manager-log"
        make_executable(
            self.tmpdir / "systemctl",
            '#!/bin/sh\nprintf "%s\n" "$*" >> "' + str(manager_log) + '"\n',
        )
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-add", "--session", "work", "-d", str(self.tmpdir)],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(manager_log.exists())
        self.assertEqual(sentinel.read_text(), "operator unit\n")
        self.assertEqual(len(list(units.iterdir())), 1)
        self.assertIn(
            "work\t", (Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm/farms.tsv").read_text()
        )

    def test_masks_preflight_preserves_every_unit_and_choice(self):
        units = Path(self.env["XDG_CONFIG_HOME"]) / "systemd/user"
        state = Path(self.env["XDG_STATE_HOME"]) / "codexfarm"
        units.mkdir(parents=True)
        state.mkdir(parents=True)
        names = ("codex-autosave.service", "codex-autosave.timer", "codex-autorestore.service")
        for name in names:
            (units / name).write_text("operator " + name)
        (state / "autoservice_choice").write_text("no\n")
        (state / "conversation_backup_choice").write_text("no\n")
        make_executable(self.tmpdir / "systemctl", "#!/bin/sh\nexit 0\n")
        for mask_kind in ("local", "masked-runtime", "masked"):
            for name in names:
                with self.subTest(mask_kind=mask_kind, name=name):
                    path = units / name
                    if mask_kind == "local":
                        path.unlink()
                        path.symlink_to("/dev/null")
                    else:
                        make_executable(
                            self.tmpdir / "systemctl",
                            '#!/bin/sh\ncase "$*" in *"'
                            + name
                            + '"*) printf "'
                            + mask_kind
                            + '\n" ;; esac\nexit 0\n',
                        )
                    result = self.run_install("--with-conversation-backups")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(name, result.stderr)
                    self.assertIn("masked", result.stderr.lower())
                    for other in names:
                        if mask_kind == "local" and other == name:
                            self.assertEqual(os.readlink(units / other), "/dev/null")
                        else:
                            self.assertEqual((units / other).read_text(), "operator " + other)
                    self.assertEqual((state / "autoservice_choice").read_text(), "no\n")
                    self.assertEqual((state / "conversation_backup_choice").read_text(), "no\n")
                    self.assertFalse(
                        (Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm/farms.tsv").exists()
                    )
                    if mask_kind == "local":
                        path.unlink()
                        path.write_text("operator " + name)

    def test_offline_manager_cannot_override_runtime_or_global_masks(self):
        units = Path(self.env["XDG_CONFIG_HOME"]) / "systemd/user"
        state = Path(self.env["XDG_STATE_HOME"]) / "codexfarm"
        units.mkdir(parents=True)
        state.mkdir(parents=True)
        runtime = self.tmpdir / "runtime"
        global_config = self.tmpdir / "global-config"
        self.env["XDG_RUNTIME_DIR"] = str(runtime)
        self.env["XDG_CONFIG_DIRS"] = str(global_config)
        make_executable(self.tmpdir / "systemctl", "#!/bin/sh\nexit 1\n")
        names = ("codex-autosave.service", "codex-autosave.timer", "codex-autorestore.service")
        for root in (runtime, global_config):
            mask_dir = root / "systemd/user"
            mask_dir.mkdir(parents=True)
            for name in names:
                with self.subTest(root=root, name=name):
                    for other in names:
                        (units / other).write_text("operator " + other)
                    (state / "autoservice_choice").write_text("no\n")
                    (state / "conversation_backup_choice").write_text("no\n")
                    mask = mask_dir / name
                    mask.symlink_to("/dev/null")
                    try:
                        result = self.run_install("--with-conversation-backups")
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(name, result.stderr)
                        self.assertIn("masked", result.stderr.lower())
                        self.assertEqual(os.readlink(mask), "/dev/null")
                        for other in names:
                            self.assertEqual((units / other).read_text(), "operator " + other)
                        self.assertEqual((state / "autoservice_choice").read_text(), "no\n")
                        self.assertEqual((state / "conversation_backup_choice").read_text(), "no\n")
                    finally:
                        mask.unlink()

    def test_offline_empty_and_resolved_null_masks_preserve_all_service_state(self):
        units = Path(self.env["XDG_CONFIG_HOME"]) / "systemd/user"
        state = Path(self.env["XDG_STATE_HOME"]) / "codexfarm"
        registry = Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm/farms.tsv"
        units.mkdir(parents=True)
        state.mkdir(parents=True)
        registry.parent.mkdir(parents=True)
        runtime = self.tmpdir / "runtime"
        global_config = self.tmpdir / "global-config"
        self.env["XDG_RUNTIME_DIR"] = str(runtime)
        self.env["XDG_CONFIG_DIRS"] = str(global_config)
        make_executable(self.tmpdir / "systemctl", "#!/bin/sh\nexit 1\n")
        names = ("codex-autosave.service", "codex-autosave.timer", "codex-autorestore.service")
        registry_bytes = b"session\tmanifest\nsaved-farm\t/private/saved.tsv\n"
        for mask_dir in (units, runtime / "systemd/user", global_config / "systemd/user"):
            mask_dir.mkdir(parents=True, exist_ok=True)
            for mask_kind in ("empty", "nonliteral", "chained"):
                for name in names:
                    for registry_exists in (False, True):
                        with self.subTest(
                            directory=mask_dir,
                            mask_kind=mask_kind,
                            name=name,
                            registry_exists=registry_exists,
                        ):
                            for other in names:
                                local = units / other
                                local.unlink(missing_ok=True)
                                local.write_text("operator " + other)
                            for choice in ("autoservice_choice", "conversation_backup_choice"):
                                (state / choice).write_text("no\n")
                            if registry_exists:
                                registry.write_bytes(registry_bytes)
                            else:
                                registry.unlink(missing_ok=True)
                            mask = mask_dir / name
                            mask.unlink(missing_ok=True)
                            alias = mask_dir / "null-alias"
                            if mask_kind == "empty":
                                mask.write_bytes(b"")
                            elif mask_kind == "nonliteral":
                                mask.symlink_to("/dev/../dev/null")
                            else:
                                alias.symlink_to("/dev/null")
                                mask.symlink_to("null-alias")
                            try:
                                result = self.run_install("--with-conversation-backups")
                                self.assertNotEqual(result.returncode, 0)
                                if mask_kind == "empty":
                                    self.assertFalse(mask.is_symlink())
                                    self.assertEqual(mask.stat().st_size, 0)
                                else:
                                    expected = (
                                        "/dev/../dev/null"
                                        if mask_kind == "nonliteral"
                                        else "null-alias"
                                    )
                                    self.assertEqual(os.readlink(mask), expected)
                                    self.assertTrue(os.path.samefile(mask, "/dev/null"))
                                    if mask_kind == "chained":
                                        self.assertEqual(os.readlink(alias), "/dev/null")
                                for other in names:
                                    if mask_dir == units and other == name:
                                        continue
                                    self.assertEqual(
                                        (units / other).read_text(), "operator " + other
                                    )
                                if registry_exists:
                                    self.assertEqual(registry.read_bytes(), registry_bytes)
                                else:
                                    self.assertFalse(registry.exists())
                                for choice in ("autoservice_choice", "conversation_backup_choice"):
                                    self.assertEqual((state / choice).read_text(), "no\n")
                                self.assertIn(name, result.stderr)
                                self.assertIn("masked", result.stderr.lower())
                            finally:
                                mask.unlink(missing_ok=True)
                                alias.unlink(missing_ok=True)

    def test_offline_masks_cover_analyzer_and_portable_user_unit_paths(self):
        units = Path(self.env["XDG_CONFIG_HOME"]) / "systemd/user"
        state = Path(self.env["XDG_STATE_HOME"]) / "codexfarm"
        registry = Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm/farms.tsv"
        units.mkdir(parents=True)
        state.mkdir(parents=True)
        registry.parent.mkdir(parents=True)
        runtime = self.tmpdir / "runtime"
        data_home = self.tmpdir / "data-home"
        data_dirs = [self.tmpdir / "data-one", self.tmpdir / "data-two"]
        vendor = self.tmpdir / "compiled-vendor-unit-path"
        self.env["XDG_RUNTIME_DIR"] = str(runtime)
        self.env["XDG_DATA_HOME"] = str(data_home)
        self.env["XDG_DATA_DIRS"] = ":".join(map(str, data_dirs))
        manager_log = self.tmpdir / "manager.log"
        make_executable(
            self.tmpdir / "systemctl",
            '#!/bin/sh\nprintf "%s\n" "$*" >> "' + str(manager_log) + '"\nexit 1\n',
        )
        sparse = self.tmpdir / "no-analyzer-bin"
        sparse.mkdir()
        for command in (
            "bash",
            "basename",
            "tr",
            "dirname",
            "mkdir",
            "cat",
            "id",
            "mktemp",
            "chmod",
            "awk",
            "mv",
            "rm",
        ):
            (sparse / command).symlink_to(shutil.which(command))
        (sparse / "systemctl").symlink_to(self.tmpdir / "systemctl")
        names = ("codex-autosave.service", "codex-autosave.timer", "codex-autorestore.service")
        paths = [
            data_home / "systemd/user",
            *(root / "systemd/user" for root in data_dirs),
            Path(self.env["XDG_CONFIG_HOME"]) / "systemd/user.control",
            *(
                runtime / "systemd" / part
                for part in (
                    "user.control",
                    "transient",
                    "generator.early",
                    "generator",
                    "generator.late",
                )
            ),
        ]
        original_path = self.env["PATH"]
        for analyzer in (True, False):
            self.env["PATH"] = original_path if analyzer else str(sparse)
            for mask_dir in paths + ([vendor] if analyzer else []):
                mask_dir.mkdir(parents=True, exist_ok=True)
                self.env["SYSTEMD_TEST_UNIT_PATHS"] = str(mask_dir)
                make_executable(
                    self.tmpdir / "systemd-analyze",
                    '#!/bin/sh\nprintf "%s\n" "$SYSTEMD_TEST_UNIT_PATHS"\n',
                )
                for name in names:
                    with self.subTest(analyzer=analyzer, mask_dir=mask_dir, name=name):
                        for other in names:
                            (units / other).write_text("operator " + other)
                        for choice in ("autoservice_choice", "conversation_backup_choice"):
                            (state / choice).write_text("no\n")
                        registry.write_text("session\tmanifest\nold\t/private/old.tsv\n")
                        baseline_registry = registry.read_bytes()
                        mask = mask_dir / name
                        mask.symlink_to("/dev/null")
                        try:
                            result = self.run_install("--with-conversation-backups")
                            self.assertNotEqual(result.returncode, 0)
                            self.assertEqual(os.readlink(mask), "/dev/null")
                            for other in names:
                                self.assertEqual((units / other).read_text(), "operator " + other)
                            self.assertEqual(registry.read_bytes(), baseline_registry)
                            for choice in ("autoservice_choice", "conversation_backup_choice"):
                                self.assertEqual((state / choice).read_text(), "no\n")
                            self.assertIn(name, result.stderr)
                            self.assertIn("masked", result.stderr.lower())
                        finally:
                            mask.unlink()
        self.assertFalse(
            any(
                part in manager_log.read_text() for part in ("daemon-reload", " enable ", " start ")
            )
        )

    def test_offline_masks_honor_systemd_unit_path_without_analyzer(self):
        units = Path(self.env["XDG_CONFIG_HOME"]) / "systemd/user"
        units.mkdir(parents=True)
        override = self.tmpdir / "override"
        override.mkdir()
        self.env["SYSTEMD_UNIT_PATH"] = str(override)
        make_executable(self.tmpdir / "systemd-analyze", "#!/bin/sh\nexit 127\n")
        make_executable(self.tmpdir / "systemctl", "#!/bin/sh\nexit 1\n")
        for name in ("codex-autosave.service", "codex-autosave.timer", "codex-autorestore.service"):
            mask = override / name
            mask.symlink_to("/dev/null")
            try:
                result = self.run_install()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stderr)
                self.assertIn("masked", result.stderr.lower())
                self.assertFalse((units / "codex-autosave.service").exists())
            finally:
                mask.unlink()

    def test_autoservice_write_failures_refuse_before_activation(self):
        config = Path(self.env["XDG_CONFIG_HOME"])
        state = Path(self.env["XDG_STATE_HOME"]) / "codexfarm"
        targets = [
            config / "codexfarm/farms.tsv",
            config / "systemd/user",
            *(
                config / "systemd/user" / name
                for name in (
                    "codex-autosave.service",
                    "codex-autosave.timer",
                    "codex-autorestore.service",
                )
            ),
            state / "conversation_backup_choice",
            state / "autoservice_choice",
        ]
        manager_log = self.tmpdir / "manager-writes.log"
        make_executable(
            self.tmpdir / "systemctl",
            '#!/bin/sh\nprintf "%s\n" "$*" >> "' + str(manager_log) + '"\nexit 0\n',
        )
        for target in targets:
            with self.subTest(target=target):
                shutil.rmtree(config, ignore_errors=True)
                shutil.rmtree(state, ignore_errors=True)
                state.mkdir(parents=True)
                (state / "autoservice_choice").write_text("no\n")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.unlink(missing_ok=True)
                if target.name == "user":
                    target.write_text("blocked directory\n")
                else:
                    target.mkdir()
                manager_log.unlink(missing_ok=True)
                try:
                    result = self.run_install("--with-conversation-backups")
                    self.assertNotEqual(result.returncode, 0, result.stderr)
                    self.assertIn("warning", result.stderr.lower())
                    calls = manager_log.read_text() if manager_log.exists() else ""
                    self.assertFalse(
                        any(part in calls for part in ("daemon-reload", " enable ", " start ")),
                        calls,
                    )
                    choice = state / "autoservice_choice"
                    if choice.is_dir():
                        self.assertTrue(choice.is_dir())
                    else:
                        self.assertEqual(choice.read_text(), "no\n")
                finally:
                    if target.is_dir():
                        target.chmod(0o700)

    def test_autoservice_install_reports_inactive_user_manager(self):
        make_executable(self.tmpdir / "systemctl", "#!/usr/bin/env bash\nexit 1\n")
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-add", "--install-autoservice"],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("timer could not be activated", result.stderr)

    def test_restored_window_does_not_restart_opted_in_autoservices(self):
        choice = Path(self.env["XDG_STATE_HOME"]) / "codexfarm" / "autoservice_choice"
        choice.parent.mkdir(parents=True)
        choice.write_text("yes\n")
        service_log = self.tmpdir / "systemctl-restore.log"
        make_executable(
            self.tmpdir / "systemctl",
            '#!/bin/sh\nprintf "%s\\n" "$*" >> "$RESTORE_SERVICE_LOG"\n',
        )
        result = subprocess.run(
            [
                REPO_ROOT / "bin/codex-add",
                "--session",
                "recovered",
                "-d",
                str(self.tmpdir),
            ],
            env={
                **self.env,
                "CODEXFARM_RESTORE_PID": str(os.getpid()),
                "RESTORE_SERVICE_LOG": str(service_log),
            },
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(service_log.exists(), "restore must not restart its own service")
        self.assertTrue(any(cmd[0] == "new-window" for cmd in self.read_tmux_commands()))
        config_dir = Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm"
        self.assertEqual(
            (config_dir / "farms.tsv").read_text().splitlines(),
            [
                "session\tmanifest",
                f"recovered\t{config_dir / 'manifests' / 'recovered.tsv'}",
            ],
        )

    def test_restore_with_saved_autoservice_choice_does_not_activate_manager(self):
        target = self.tmpdir / "restore-project"
        target.mkdir()
        config = Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm"
        config.mkdir(parents=True)
        manifest = config / "manifest.tsv"
        manifest.write_text(
            f"name\tdir\tcmd\targs\nproj\t{target}\tcodex\t"
            "resume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4\n"
        )
        (config / "farms.tsv").write_text(f"session\tmanifest\ncodexfarm\t{manifest}\n")
        choice = Path(self.env["XDG_STATE_HOME"]) / "codexfarm/autoservice_choice"
        choice.parent.mkdir(parents=True)
        choice.write_text("yes\n")
        manager_log = self.tmpdir / "systemctl-restore.log"
        make_executable(
            self.tmpdir / "systemctl",
            f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{manager_log}"\n',
        )
        for flags in ([], ["--all-registered"]):
            with self.subTest(flags=flags):
                self.tmux_log.write_text("")
                result = subprocess.run(
                    [REPO_ROOT / "bin/codex-restore", *flags],
                    env={
                        **self.env,
                        "CODEX_SESSION": "codexfarm",
                        "CODEX_ADD_BIN": str(REPO_ROOT / "bin/codex-add"),
                        "CODEXFARM_HISTORY_BACKEND": "legacy",
                        "SYSTEMCTL_BIN": str(self.tmpdir / "systemctl"),
                        "CODEXFARM_RESTORE_DELAY_SECONDS": "0",
                    },
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(manager_log.exists(), "restore must not activate its own service")
                windows = [cmd for cmd in self.read_tmux_commands() if cmd[0] == "new-window"]
                self.assertEqual(len(windows), 1)

    def test_autoservice_install_registers_multiple_farms_with_single_units(self):
        systemctl_log = self.tmpdir / "systemctl-session.log"
        systemctl_stub = f"""#!/usr/bin/env bash
echo "$*" >> "{systemctl_log}"
exit 0
"""
        make_executable(self.tmpdir / "systemctl", systemctl_stub)

        env = self.env.copy()
        env["SYSTEMCTL_BIN"] = str(self.tmpdir / "systemctl")

        subprocess.run(
            [
                REPO_ROOT / "bin" / "codex-add",
                "--install-autoservice",
                "--session",
                "work",
            ],
            check=True,
            env=env,
        )
        subprocess.run(
            [
                REPO_ROOT / "bin" / "codex-add",
                "--install-autoservice",
                "--session",
                "personal",
            ],
            check=True,
            env=env,
        )

        systemd_dir = Path(env["XDG_CONFIG_HOME"]) / "systemd" / "user"
        autosave_content = (systemd_dir / "codex-autosave.service").read_text()
        autorestore_content = (systemd_dir / "codex-autorestore.service").read_text()
        self.assertNotIn("Environment=CODEX_SESSION=", autosave_content)
        self.assertNotIn("Environment=CODEX_SESSION=", autorestore_content)
        self.assertIn("ExecStart=", autosave_content)
        self.assertIn("--all-registered", autosave_content)
        self.assertIn("--all-registered", autorestore_content)

        unit_names = sorted(path.name for path in systemd_dir.glob("codex-auto*"))
        self.assertEqual(
            unit_names,
            [
                "codex-autorestore.service",
                "codex-autosave.service",
                "codex-autosave.timer",
            ],
        )

        registry = Path(env["XDG_CONFIG_HOME"]) / "codexfarm" / "farms.tsv"
        rows = registry.read_text(encoding="utf-8").splitlines()
        config_dir = Path(env["XDG_CONFIG_HOME"]) / "codexfarm"
        self.assertEqual(
            rows,
            [
                "session\tmanifest",
                f"work\t{config_dir / 'manifests' / 'work.tsv'}",
                f"personal\t{config_dir / 'manifests' / 'personal.tsv'}",
            ],
        )

    def test_codex_memoryflag_handles_first_tmux_socket_under_nounset(self):
        env = self.env.copy()
        env["TMUX_TMPDIR"] = str(self.tmpdir / "tmux-tmp")
        env.pop("TMUX", None)
        socket_dir = Path(env["TMUX_TMPDIR"]) / "tmux-501"
        socket_dir.mkdir(parents=True)
        socket_path = socket_dir / "default"

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        sock.bind(str(socket_path))

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-memoryflag", "--dry-run"],
            check=True,
            env=env,
            text=True,
            capture_output=True,
        )

        self.assertEqual(
            result.stdout,
            "Dry run complete: 0 windows scanned, threshold 200 MiB, 0 sockets skipped.\n",
        )

    def test_codex_watch_rejects_invalid_mode_without_creating_state(self):
        state_home = Path(self.env["XDG_STATE_HOME"])

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-watch", "--mode", "sideways"],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("Invalid mode: sideways", result.stderr)
        self.assertFalse((state_home / "codexfarm").exists())


class SaveScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="save-script-test-"))
        # Exercise the system Bash (3.2 on macOS), including the lock-run child.
        (self.tmpdir / "bash").symlink_to("/bin/bash")
        self.manifest = self.tmpdir / "manifest.tsv"
        self.hook_session_id = "123e4567-e89b-42d3-a456-426614174000"
        self.second_codex_session_id = "123e4567-e89b-42d3-a456-426614174001"
        self.second_claude_session_id = "123e4567-e89b-42d3-a456-426614174002"
        self.second_gemini_session_id = "123e4567-e89b-42d3-a456-426614174003"

        codex_session_path = (
            "/home/test/.codex/sessions/2026/05/11/"
            "rollout-2026-05-11T03-23-27-019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4.jsonl"
        )
        self.codex_session_path = codex_session_path
        self.custom_codex_session_path = codex_session_path.replace(
            "/home/test/.codex", "/srv/custom-codex-home"
        )
        second_codex_session_path = (
            "/home/test/.codex/sessions/2026/05/12/"
            "rollout-2026-05-12T04-24-28-"
            f"{self.second_codex_session_id}.jsonl"
        )
        claude_session_path = (
            "/home/test/.claude/projects/-tmp-project/54f5b65c-a31c-4aa1-b91b-896b35e2a759.jsonl"
        )
        second_claude_session_path = (
            f"/home/test/.claude/projects/-tmp-project/{self.second_claude_session_id}.jsonl"
        )
        gemini_session_path = (
            self.tmpdir
            / ".gemini"
            / "tmp"
            / "project-hash"
            / "chats"
            / "session-2026-05-11T03-23-27bd36d0.jsonl"
        )
        gemini_session_path.parent.mkdir(parents=True)
        gemini_session_path.write_text(
            '{"sessionId":"27bd36d0-2977-4cce-9d5d-33764d915f1d","projectHash":"project-hash"}\n',
            encoding="utf-8",
        )
        second_gemini_session_path = (
            self.tmpdir
            / ".gemini"
            / "tmp"
            / "project-hash"
            / "chats"
            / "session-2026-05-12T04-24-28second.jsonl"
        )
        second_gemini_session_path.write_text(
            (f'{{"sessionId":"{self.second_gemini_session_id}","projectHash":"project-hash"}}}}\n'),
            encoding="utf-8",
        )
        tmux_stub = """#!/usr/bin/env bash
set -euo pipefail
if [ -n "${SAVE_TMUX_LOG:-}" ]; then printf '%s\\n' "$*" >> "$SAVE_TMUX_LOG"; fi
case "$1" in
  has-session)
    exit 0
    ;;
  list-windows)
    if [ "${FAIL_LIST_WINDOWS:-0}" = "1" ]; then
      exit 1
    fi
    if [ "${EMPTY_FARM:-0}" = "1" ]; then
      printf '0\\n'
      exit 0
    fi
    if [ "${MULTI_SESSION:-0}" = "1" ]; then
      printf '0\\n1\\n2\\n3\\n4\\n5\\n6\\n'
    else
      printf '0\\n1\\n2\\n3\\n'
    fi
    exit 0
    ;;
  list-panes)
    [ "${FAIL_LIST_PANES:-0}" != "1" ] || exit 1
    target=""
    format=""
    all=0
    while [ "$#" -gt 0 ]; do
      case "$1" in
        -t) target="$2"; shift 2 ;;
        -F) format="$2"; shift 2 ;;
        -s) all=1; shift ;;
        *) shift ;;
      esac
    done
    if [ "$all" = 1 ]; then
      printf '%%0\\t10\\n%%1\\t100\\n%%2\\t200\\n%%3\\t300\\n'
      if [ -n "${PANE_CHANGE_STATE:-}" ]; then
        if [ -f "$PANE_CHANGE_STATE" ]; then printf '%%new\\t999\\n'; fi
        touch "$PANE_CHANGE_STATE"
      fi
    else
      printf '%s.0\\n' "$target"
      if [ "${SECONDARY_CODEX:-0}" = "1" ] && [[ "$target" == *:1 ]]; then
        printf '%s.1\\n' "$target"
      fi
    fi
    ;;
  show-options)
    target=""
    option=""
    while [ "$#" -gt 0 ]; do
      case "$1" in
        -t) target="$2"; shift 2 ;;
        -p|-v) shift ;;
        *) option="$1"; shift ;;
      esac
    done
    case "$target|$option" in
      *:0.0'|@codexfarm_launch_command') printf '%s\\n' "${HOME_LAUNCH_COMMAND:-}" ;;
      *:0.0'|@codexfarm_launch_args') printf '%s\\n' "${HOME_LAUNCH_ARGS:-}" ;;
      *:1.0'|@codexfarm_name')
        [ -n "${STABLE_CODEX_NAME:-}" ] && printf '%s\\n' "$STABLE_CODEX_NAME"
        ;;
      *:1.0'|@codexfarm_provider')
        [ -n "${PANE_PROVIDER:-}" ] && printf '%s\\n' "$PANE_PROVIDER"
        ;;
      *:1.0'|@codexfarm_session_id')
        [ -n "${HOOK_SESSION_ID:-}" ] && printf '%s\\n' "$HOOK_SESSION_ID"
        ;;
      *:1.0'|@codexfarm_session_pid')
        [ -n "${HOOK_SESSION_PID:-}" ] && printf '%s\\n' "$HOOK_SESSION_PID"
        ;;
      *:1.0'|@codexfarm_session_source') printf '%s\\n' "${HOOK_SESSION_SOURCE:-hook:SessionStart}" ;;
      *:1.0'|@codexfarm_utility') [ "${HISTORY_PICKER:-0}" = 1 ] && printf 'history-picker\\n' ;;
      *) exit 1 ;;
    esac
    exit 0
    ;;
  display-message)
    target=""
    format=""
    while [ "$#" -gt 0 ]; do
      case "$1" in
        -t) target="$2"; shift 2 ;;
        -p) shift ;;
        *) format="$1"; shift ;;
      esac
    done
    case "$target|$format" in
      *:0'|#{window_name}')
        if [ -n "${HOME_LAUNCH_COMMAND:-}" ]; then printf 'Home Shell\\n'; else printf '*READY* home\\n'; fi ;;
      *:0.0'|#{pane_current_path}') printf '/tmp/home-project\\n' ;;
      *:0.0'|#{pane_start_command}'|*:0.0'|#{pane_current_command}')
        if [ "${HOME_CODEX:-0}" = 1 ]; then printf 'codex\\n'; else printf 'bash\\n'; fi ;;
      *:0.0'|#{pane_pid}')
        if [ "${HOME_CODEX:-0}" = 1 ]; then printf '400\\n'; else printf '10\\n'; fi ;;
      *:1.1'|#{pane_current_path}') printf '/tmp/secondary-project\\n' ;;
      *:1.1'|#{pane_start_command}') printf 'codex\\n' ;;
      *:1.1'|#{pane_current_command}') printf 'node\\n' ;;
      *:1.1'|#{pane_pid}') printf '400\\n' ;;
      *:1'|#{window_name}')
        if [ -n "${STACKED_WINDOW_NAME:-}" ]; then
          printf '%s\\n' "$STACKED_WINDOW_NAME"
        else
          printf '*RUN* proj\\n'
        fi
        ;;
      *:1.0'|#{pane_current_path}') printf '/tmp/project\\n' ;;
      *:1.0'|#{pane_start_command}')
        if [ "${METADATA_ONLY:-0}" = "1" ] || [ "${SHELL_STARTED_CODEX:-0}" = "1" ]; then
          printf '\\n'
        elif [ "${WRAPPED_CODEX_START:-0}" = "1" ]; then
          printf 'tmux set-window-option -q remain-on-exit on >/dev/null 2>&1 || true; exec codex\\n'
        elif [ "${QUOTED_CODEX_START:-0}" = "1" ]; then
          printf '"codex "\\n'
        else
          printf 'codex\\n'
        fi
        ;;
      *:1.0'|#{pane_current_command}') printf 'node\\n' ;;
      *:1.0'|#{pane_pid}') printf '100\\n' ;;
      *:2'|#{window_name}') printf 'claude-proj\\n' ;;
      *:2.0'|#{pane_current_path}') printf '/tmp/claude-project\\n' ;;
      *:2.0'|#{pane_start_command}') printf 'claude\\n' ;;
      *:2.0'|#{pane_current_command}') printf 'node\\n' ;;
      *:2.0'|#{pane_pid}') printf '200\\n' ;;
      *:3'|#{window_name}') printf 'gemini-proj\\n' ;;
      *:3.0'|#{pane_current_path}') printf '/tmp/gemini-project\\n' ;;
      *:3.0'|#{pane_start_command}') printf 'gemini\\n' ;;
      *:3.0'|#{pane_current_command}') printf 'node\\n' ;;
      *:3.0'|#{pane_pid}') printf '300\\n' ;;
      *:4'|#{window_name}') printf 'codex-second\\n' ;;
      *:4.0'|#{pane_current_path}') printf '/tmp/codex-second\\n' ;;
      *:4.0'|#{pane_start_command}') printf 'codex\\n' ;;
      *:4.0'|#{pane_current_command}') printf 'node\\n' ;;
      *:4.0'|#{pane_pid}') printf '400\\n' ;;
      *:5'|#{window_name}') printf 'claude-second\\n' ;;
      *:5.0'|#{pane_current_path}') printf '/tmp/claude-second\\n' ;;
      *:5.0'|#{pane_start_command}') printf 'claude\\n' ;;
      *:5.0'|#{pane_current_command}') printf 'node\\n' ;;
      *:5.0'|#{pane_pid}') printf '500\\n' ;;
      *:6'|#{window_name}') printf 'gemini-second\\n' ;;
      *:6.0'|#{pane_current_path}') printf '/tmp/gemini-second\\n' ;;
      *:6.0'|#{pane_start_command}') printf 'gemini\\n' ;;
      *:6.0'|#{pane_current_command}') printf 'node\\n' ;;
      *:6.0'|#{pane_pid}') printf '600\\n' ;;
      *'.0|#{pane_dead}'|*'.1|#{pane_dead}') printf '0\\n' ;;
      *'.0|#{pane_index}') printf '0\\n' ;;
      *'.1|#{pane_index}') printf '1\\n' ;;
      *) exit 1 ;;
    esac
    exit 0
    ;;
  *)
    exit 1
    ;;
esac
"""
        pgrep_stub = """#!/usr/bin/env bash
set -euo pipefail
if [ "$1" = "-P" ] && [ "$2" = "100" ]; then
  printf '101\\n'
elif [ "$1" = "-P" ] && [ "$2" = "200" ]; then
  printf '201\\n'
elif [ "$1" = "-P" ] && [ "$2" = "300" ]; then
  printf '301\\n'
elif [ "$1" = "-P" ] && [ "$2" = "400" ]; then
  printf '401\\n'
elif [ "$1" = "-P" ] && [ "$2" = "500" ]; then
  printf '501\\n'
elif [ "$1" = "-P" ] && [ "$2" = "600" ]; then
  printf '601\\n'
fi
"""
        lsof_stub = f"""#!/usr/bin/env bash
set -euo pipefail
case "$3" in
  101)
    if [ "${{NO_CODEX_SESSION:-0}}" = "1" ]; then
      exit 0
    fi
    printf 'p101\\n'
    printf 'n{codex_session_path}\\n'
    ;;
  201)
    printf 'p201\\n'
    printf 'n{claude_session_path}\\n'
    ;;
  301)
    printf 'p301\\n'
    printf 'n{gemini_session_path}\\n'
    ;;
  401)
    printf 'p401\\n'
    printf 'n{second_codex_session_path}\\n'
    ;;
  501)
    printf 'p501\\n'
    printf 'n{second_claude_session_path}\\n'
    ;;
  601)
    printf 'p601\\n'
    printf 'n{second_gemini_session_path}\\n'
    ;;
esac
"""
        make_executable(self.tmpdir / "tmux", tmux_stub)
        make_executable(self.tmpdir / "pgrep", pgrep_stub)
        make_executable(self.tmpdir / "lsof", lsof_stub)
        make_executable(
            self.tmpdir / "ps",
            """#!/usr/bin/env bash
set -euo pipefail
pid=""
format=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -p) pid="$2"; shift 2 ;;
    -o) format="$2"; shift 2 ;;
    *) shift ;;
  esac
done
if [ "${METADATA_ONLY:-0}" = "1" ]; then
  exit 0
fi
case "$pid|$format" in
  100'|comm=') printf 'bash\\n' ;;
  100'|args=') printf 'bash\\n' ;;
  101'|comm=') printf 'node\\n' ;;
  101'|args=')
    case "${HISTORY_PICKER_MODE:-}" in
      local) printf '/usr/bin/node /usr/local/bin/codex --no-daemon resume --all\\n' ;;
      shared) printf '/usr/bin/node /usr/local/bin/codex --remote unix:///tmp/server resume --all\\n' ;;
      *) printf '/usr/bin/node /usr/local/bin/codex\\n' ;;
    esac ;;
  200'|comm=') printf 'bash\\n' ;;
  200'|args=') printf 'bash\\n' ;;
  201'|comm=') printf 'node\\n' ;;
  201'|args=') printf '/usr/bin/node /usr/local/bin/claude\\n' ;;
  300'|comm=') printf 'bash\\n' ;;
  300'|args=') printf 'bash\\n' ;;
  301'|comm=') printf 'node\\n' ;;
  301'|args=') printf '/usr/bin/node /usr/local/bin/gemini\\n' ;;
  400'|comm=') printf 'bash\\n' ;;
  400'|args=') printf 'bash\\n' ;;
  401'|comm=') printf 'node\\n' ;;
  401'|args=') printf '/usr/bin/node /usr/local/bin/codex\\n' ;;
  500'|comm=') printf 'bash\\n' ;;
  500'|args=') printf 'bash\\n' ;;
  501'|comm=') printf 'node\\n' ;;
  501'|args=') printf '/usr/bin/node /usr/local/bin/claude\\n' ;;
  600'|comm=') printf 'bash\\n' ;;
  600'|args=') printf 'bash\\n' ;;
  601'|comm=') printf 'node\\n' ;;
  601'|args=') printf '/usr/bin/node /usr/local/bin/gemini\\n' ;;
esac
""",
        )

        self.env = os.environ.copy()
        self.env["PATH"] = f"{self.tmpdir}:{self.env.get('PATH', '')}"
        self.env["HOME"] = str(self.tmpdir)
        self.env["XDG_CONFIG_HOME"] = str(self.tmpdir / "config")
        self.env["CODEX_HOME"] = str(self.tmpdir / ".codex")
        self.env["CODEX_PROC_ROOT"] = str(self.tmpdir / "proc")

    def test_save_without_arguments_works_with_system_bash(self):
        env = {
            **self.env,
            "CODEX_SESSION": "codexfarm",
            "CODEX_HOME": str(self.tmpdir / ".codex"),
            "CODEX_PROC_ROOT": str(self.tmpdir / "proc"),
        }
        manifest = Path(env["XDG_CONFIG_HOME"]) / "codexfarm/manifest.tsv"
        for script in ("codex-save", "claude-save", "gemini-save"):
            with self.subTest(script=script):
                result = subprocess.run(
                    [REPO_ROOT / "bin" / script],
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(
                    manifest.read_text(),
                    "name\tdir\tcmd\targs\n"
                    "proj\t/tmp/project\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4\n"
                    "claude-proj\t/tmp/claude-project\tclaude\t--resume 54f5b65c-a31c-4aa1-b91b-896b35e2a759\n"
                    "gemini-proj\t/tmp/gemini-project\tgemini\t--resume 27bd36d0-2977-4cce-9d5d-33764d915f1d\n",
                )

    def test_save_preserves_literal_manifest_path_through_lock_with_system_bash(self):
        manifest = self.tmpdir / "snapshot with spaces; $literal.tsv"
        previous = (
            "name\tdir\tcmd\targs\n"
            "closed\t/tmp/closed\tcodex\tresume 123e4567-e89b-42d3-a456-426614174009\n"
        )
        manifest.write_text(previous)
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-save", "--merge", "--", str(manifest)],
            env=self.env,
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertIn("closed\t/tmp/closed\tcodex\tresume ", manifest.read_text())
        self.assertIn("proj\t/tmp/project\tcodex\tresume ", manifest.read_text())
        self.assertTrue(
            any(
                path.read_text() == previous
                for path in Path(str(manifest) + ".history").glob("*.tsv")
            )
        )

    def test_codex_save_records_exact_codex_resume_session_id(self):
        self.manifest = self.tmpdir / "manifest with spaces.tsv"
        subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", str(self.manifest)],
            check=True,
            env=self.env,
        )

        rows = self.manifest.read_text(encoding="utf-8").splitlines()
        self.assertEqual(rows[0], "name\tdir\tcmd\targs")
        self.assertEqual(len(rows), 4, "annotated home window should still be skipped")
        self.assertIn(
            "proj\t/tmp/project\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4",
            rows,
        )
        self.assertIn(
            "claude-proj\t/tmp/claude-project\tclaude\t--resume 54f5b65c-a31c-4aa1-b91b-896b35e2a759",
            rows,
        )
        self.assertIn(
            "gemini-proj\t/tmp/gemini-project\tgemini\t--resume 27bd36d0-2977-4cce-9d5d-33764d915f1d",
            rows,
        )
        self.assertEqual(stat.S_IMODE(self.manifest.stat().st_mode), 0o600)

    def test_save_includes_provider_running_in_home(self):
        result = self.run_save(HOME_CODEX="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            f"home-codex\t/tmp/home-project\tcodex\tresume {self.second_codex_session_id}",
            self.manifest.read_text().splitlines(),
        )

    def test_save_includes_secondary_provider_pane(self):
        result = self.run_save(SECONDARY_CODEX="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            f"proj-pane-1\t/tmp/secondary-project\tcodex\tresume {self.second_codex_session_id}",
            self.manifest.read_text().splitlines(),
        )

    def test_save_preserves_manifest_when_panes_cannot_be_listed_or_change(self):
        original = b"previous snapshot\n"
        for options in (
            {"FAIL_LIST_PANES": "1"},
            {"PANE_CHANGE_STATE": str(self.tmpdir / "pane-change")},
        ):
            with self.subTest(options=options):
                self.manifest.write_bytes(original)
                result = self.run_save(**options)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(self.manifest.read_bytes(), original)
                self.assertIn("previous snapshot preserved", result.stderr)

    def test_static_codex_binding_requires_current_process_evidence(self):
        original = b"previous snapshot\n"
        self.manifest.write_bytes(original)
        result = self.run_save(
            HOOK_SESSION_ID=self.hook_session_id,
            HOOK_SESSION_PID="101",
            HOOK_SESSION_SOURCE="recovery:verified-restored-pane",
            NO_CODEX_SESSION="1",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.manifest.read_bytes(), original)
        self.assertIn("shared-server", result.stderr)
        env = {
            **self.env,
            "HOOK_SESSION_ID": self.hook_session_id,
            "HOOK_SESSION_PID": "101",
            "HOOK_SESSION_SOURCE": "recovery:verified-restored-pane",
            "NO_CODEX_SESSION": "1",
        }
        inspected = subprocess.run(
            [REPO_ROOT / "bin/codex-save", "--inspect-pane", "=codexfarm:1.0"],
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(inspected.returncode, 4, inspected.stderr)
        self.assertEqual(inspected.stdout, "")

    def shared_meta_helper(self, *, fail_verify=False):
        helper = self.tmpdir / "shared-meta"
        helper.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "if sys.argv[1] == 'endpoint':\n"
            "    print('/tmp/verified-local-server.sock')\n"
            "elif sys.argv[1] == 'snapshot':\n"
            "    print('name\\tdir\\tcmd\\targs')\n"
            f"    print('shared-one\\t/tmp/project\\tcodex\\tresume {self.hook_session_id}')\n"
            f"    print('shared-two\\t/tmp/project\\tcodex\\tresume {self.second_codex_session_id}')\n"
            "elif sys.argv[1] == 'verify':\n"
            f"    sys.exit({int(fail_verify)})\n"
        )
        helper.chmod(0o755)
        return str(helper)

    def test_save_captures_complete_verified_local_shared_server_inventory(self):
        result = self.run_save(
            NO_CODEX_SESSION="1",
            HOOK_SESSION_ID=self.hook_session_id,
            HOOK_SESSION_PID="101",
            HOOK_SESSION_SOURCE="verified:recovery",
            CODEX_SHARED_META_BIN=self.shared_meta_helper(),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        content = self.manifest.read_text()
        self.assertIn(f"codex\tresume {self.hook_session_id}", content)
        self.assertIn(f"codex\tresume {self.second_codex_session_id}", content)
        self.assertEqual(content.count("\tcodex\t"), 2)

    def test_failed_shared_inventory_verification_preserves_previous_snapshot(self):
        previous = b"previous restore point\n"
        self.manifest.write_bytes(previous)
        result = self.run_save(
            NO_CODEX_SESSION="1", CODEX_SHARED_META_BIN=self.shared_meta_helper(fail_verify=True)
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.manifest.read_bytes(), previous)

    def test_current_process_evidence_replaces_static_binding_after_session_switch(self):
        result = self.run_save(
            HOOK_SESSION_ID=self.hook_session_id,
            HOOK_SESSION_PID="101",
            HOOK_SESSION_SOURCE="recovery:verified-restored-pane",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "proj\t/tmp/project\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4",
            self.manifest.read_text().splitlines(),
        )

    def test_shared_app_server_child_writer_is_not_owned_by_parent_tui(self):
        codex_home = self.tmpdir / "codex-home"
        locks = codex_home / "thread-writer-locks"
        locks.mkdir(parents=True)
        lock = locks / f"{self.second_codex_session_id}.lock"
        lock.touch()
        proc = self.tmpdir / "proc" / "102"
        (proc / "fd").mkdir(parents=True)
        (proc / "fdinfo").mkdir()
        (proc / "cmdline").write_bytes(b"/usr/bin/codex\0--profile\0default\0app-server\0")
        (proc / "fd/42").symlink_to(lock)
        (proc / "fdinfo/42").write_text("lock:\t1: FLOCK ADVISORY WRITE 102\n")
        with (self.tmpdir / "pgrep").open("a") as handle:
            handle.write('if [ "$2" = "101" ]; then printf "102\\n"; fi\n')
        original = b"previous snapshot\n"
        self.manifest.write_bytes(original)
        options = dict(
            CODEX_HOME=str(codex_home),
            CODEX_PROC_ROOT=str(proc.parent),
            HOOK_SESSION_ID=self.hook_session_id,
            HOOK_SESSION_PID="101",
            HOOK_SESSION_SOURCE="recovery:verified-restored-pane",
            NO_CODEX_SESSION="1",
        )
        result = self.run_save(**options)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.manifest.read_bytes(), original)
        inspected = subprocess.run(
            [REPO_ROOT / "bin/codex-save", "--inspect-pane", "=codexfarm:1.0"],
            env={**self.env, **options},
            text=True,
            capture_output=True,
        )
        self.assertEqual(inspected.returncode, 4, inspected.stderr)
        self.assertEqual(inspected.stdout, "")

    def test_provider_query_detects_conversation_with_unknown_id(self):
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-save", "--inspect-provider", "=codexfarm:1.0"],
            env={**self.env, "NO_CODEX_SESSION": "1"},
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "codex\n")

    def test_explicit_idle_history_picker_does_not_block_save(self):
        result = self.run_save(
            HISTORY_PICKER="1", HISTORY_PICKER_MODE="local", NO_CODEX_SESSION="1"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any("\tcodex\t" in row for row in self.manifest.read_text().splitlines()))

    def test_history_picker_becomes_saved_conversation_when_identity_is_known(self):
        result = self.run_save(HISTORY_PICKER="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            any("\tcodex\tresume " in row for row in self.manifest.read_text().splitlines())
        )

    def test_marked_shared_server_picker_with_unknown_identity_blocks_save(self):
        original = b"previous snapshot\n"
        self.manifest.write_bytes(original)
        result = self.run_save(
            HISTORY_PICKER="1", HISTORY_PICKER_MODE="shared", NO_CODEX_SESSION="1"
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.manifest.read_bytes(), original)

    def test_local_idle_picker_has_distinct_inspection_status(self):
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-save", "--inspect-pane", "=codexfarm:1.0"],
            env={
                **self.env,
                "HISTORY_PICKER": "1",
                "HISTORY_PICKER_MODE": "local",
                "NO_CODEX_SESSION": "1",
            },
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_codex_save_finds_paginated_session_with_only_writer_lock(self):
        env = self.env.copy()
        env["NO_CODEX_SESSION"] = "1"
        codex_home = self.tmpdir / "codex-home"
        locks = codex_home / "thread-writer-locks"
        locks.mkdir(parents=True)
        session_id = "123e4567-e89b-42d3-a456-426614174000"
        lock = locks / f"{session_id}.lock"
        lock.touch()
        proc = self.tmpdir / "proc/101"
        (proc / "fd").mkdir(parents=True)
        (proc / "fdinfo").mkdir()
        (proc / "fd/42").symlink_to(lock)
        (proc / "fdinfo/42").write_text("lock:\t1: FLOCK ADVISORY WRITE 101\n")
        env["CODEX_HOME"] = str(codex_home)
        env["CODEX_PROC_ROOT"] = str(proc.parent)

        result = subprocess.run(
            [REPO_ROOT / "bin/codex-save", str(self.manifest)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"codex\tresume {session_id}", self.manifest.read_text())

    def test_save_prefers_provider_writer_over_incidental_child_transcript_read(self):
        codex_home = self.tmpdir / "codex-home"
        locks = codex_home / "thread-writer-locks"
        locks.mkdir(parents=True)
        lock = locks / f"{self.hook_session_id}.lock"
        lock.touch()
        proc = self.tmpdir / "proc" / "101"
        (proc / "fd").mkdir(parents=True)
        (proc / "fdinfo").mkdir()
        (proc / "fd/42").symlink_to(lock)
        (proc / "fdinfo/42").write_text("lock:\t1: FLOCK ADVISORY WRITE 101\n")
        child = self.tmpdir / "proc" / "102" / "fd"
        child.mkdir(parents=True)
        (child / "7").symlink_to(self.codex_session_path)
        with (self.tmpdir / "pgrep").open("a") as handle:
            handle.write('if [ "$2" = "101" ]; then printf "102\\n"; fi\n')
        result = self.run_save(
            CODEX_HOME=str(codex_home),
            CODEX_PROC_ROOT=str(proc.parent),
            NO_CODEX_SESSION="1",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"codex\tresume {self.hook_session_id}", self.manifest.read_text())

    def test_codex_save_finds_custom_home_session_for_shell_started_codex(self):
        env = self.env.copy()
        env["SHELL_STARTED_CODEX"] = "1"
        env["NO_CODEX_SESSION"] = "1"
        proc_fd_dir = self.tmpdir / "proc" / "101" / "fd"
        proc_fd_dir.mkdir(parents=True)
        (proc_fd_dir / "7").symlink_to(self.custom_codex_session_path)
        env["CODEX_PROC_ROOT"] = str(self.tmpdir / "proc")

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", str(self.manifest)],
            check=True,
            env=env,
        )

        rows = self.manifest.read_text(encoding="utf-8").splitlines()
        self.assertIn(
            "proj\t/tmp/project\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4",
            rows,
        )

    def test_codex_save_strips_stacked_status_and_memory_prefixes(self):
        env = self.env.copy()
        for marker in ("*512+MB**", "*349.1MB**", "*349MB**"):
            with self.subTest(marker=marker):
                env["STACKED_WINDOW_NAME"] = f"*READY* {marker} *RUN* proj"
                subprocess.run(
                    [REPO_ROOT / "bin" / "codex-save", str(self.manifest)],
                    check=True,
                    env=env,
                )
                rows = self.manifest.read_text(encoding="utf-8").splitlines()
                self.assertIn(
                    "proj\t/tmp/project\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4",
                    rows,
                )

    def test_codex_save_keeps_shell_executable_separate_from_wrappers_and_arguments(self):
        arguments = r"-l literal\ \$value"
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-save", str(self.manifest)],
            env={**self.env, "HOME_LAUNCH_COMMAND": "/bin/zsh", "HOME_LAUNCH_ARGS": arguments},
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            f"Home Shell\t/tmp/home-project\t/bin/zsh\t{arguments}",
            self.manifest.read_text().splitlines(),
        )

    def test_codex_save_prefers_stable_name_and_provider_pane_options(self):
        env = self.env.copy()
        env["STACKED_WINDOW_NAME"] = "node"
        env["STABLE_CODEX_NAME"] = "logical-codex-project"
        env["PANE_PROVIDER"] = "codex"
        env["METADATA_ONLY"] = "1"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", str(self.manifest)],
            check=True,
            env=env,
        )

        rows = self.manifest.read_text(encoding="utf-8").splitlines()
        self.assertIn(
            "logical-codex-project\t/tmp/project\tcodex\t"
            "resume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4",
            rows,
        )
        self.assertFalse(any(row.startswith("node\t") for row in rows))

    def test_codex_save_prefers_fresh_hook_session_metadata(self):
        env = self.env.copy()
        env["HOOK_SESSION_ID"] = self.hook_session_id
        env["HOOK_SESSION_PID"] = "101"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", str(self.manifest)],
            check=True,
            env=env,
        )

        rows = self.manifest.read_text(encoding="utf-8").splitlines()
        self.assertIn(
            f"proj\t/tmp/project\tcodex\tresume {self.hook_session_id}",
            rows,
        )
        self.assertNotIn(
            "proj\t/tmp/project\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4",
            rows,
        )

    def test_codex_save_repairs_child_thread_id_from_hook_metadata(self):
        root_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        session_dir = self.tmpdir / ".codex" / "sessions" / "2026" / "09" / "01"
        session_dir.mkdir(parents=True)
        child_path = session_dir / f"rollout-child-{self.hook_session_id}.jsonl"
        child_path.write_text(
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {
                        "id": self.hook_session_id,
                        "session_id": root_id,
                        "parent_thread_id": root_id,
                        "source": {"subagent": {"thread_spawn": {"parent_thread_id": root_id}}},
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        env = self.env.copy()
        env["HOOK_SESSION_ID"] = self.hook_session_id
        env["HOOK_SESSION_PID"] = "101"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", str(self.manifest)],
            check=True,
            env=env,
        )

        rows = self.manifest.read_text(encoding="utf-8").splitlines()
        self.assertIn(f"proj\t/tmp/project\tcodex\tresume {root_id}", rows)
        self.assertNotIn(self.hook_session_id, "\n".join(rows))

    def test_codex_save_maps_first_procfs_child_rollout_to_root(self):
        root_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        child_id = "123e4567-e89b-42d3-a456-426614174099"
        session_dir = self.tmpdir / ".codex" / "sessions" / "2026" / "09" / "01"
        session_dir.mkdir(parents=True)
        child_path = session_dir / f"rollout-child-{child_id}.jsonl"
        child_path.write_text(
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {
                        "id": child_id,
                        "session_id": root_id,
                        "parent_thread_id": root_id,
                        "source": {"subagent": {"thread_spawn": {"parent_thread_id": root_id}}},
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        proc_fd_dir = self.tmpdir / "proc" / "101" / "fd"
        proc_fd_dir.mkdir(parents=True)
        (proc_fd_dir / "7").symlink_to(child_path)
        env = self.env.copy()
        env["NO_CODEX_SESSION"] = "1"
        env["CODEX_PROC_ROOT"] = str(self.tmpdir / "proc")

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", str(self.manifest)],
            check=True,
            env=env,
        )

        rows = self.manifest.read_text(encoding="utf-8").splitlines()
        self.assertIn(f"proj\t/tmp/project\tcodex\tresume {root_id}", rows)
        self.assertNotIn(child_id, "\n".join(rows))

    def test_codex_save_ignores_hook_metadata_owned_by_a_stale_pid(self):
        env = self.env.copy()
        env["HOOK_SESSION_ID"] = self.hook_session_id
        env["HOOK_SESSION_PID"] = "999"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", str(self.manifest)],
            check=True,
            env=env,
        )

        rows = self.manifest.read_text(encoding="utf-8").splitlines()
        self.assertIn(
            "proj\t/tmp/project\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4",
            rows,
        )
        self.assertNotIn(self.hook_session_id, "\n".join(rows))

    def test_codex_save_records_two_distinct_sessions_for_each_provider(self):
        env = self.env.copy()
        env["MULTI_SESSION"] = "1"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", str(self.manifest)],
            check=True,
            env=env,
        )

        rows = self.manifest.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(rows), 7)
        expected_args = {
            "proj": "resume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4",
            "codex-second": f"resume {self.second_codex_session_id}",
            "claude-proj": "--resume 54f5b65c-a31c-4aa1-b91b-896b35e2a759",
            "claude-second": f"--resume {self.second_claude_session_id}",
            "gemini-proj": "--resume 27bd36d0-2977-4cce-9d5d-33764d915f1d",
            "gemini-second": f"--resume {self.second_gemini_session_id}",
        }
        actual_args = {
            fields[0]: fields[3] for row in rows[1:] if len(fields := row.split("\t")) == 4
        }
        self.assertEqual(actual_args, expected_args)
        for first, second in (
            ("proj", "codex-second"),
            ("claude-proj", "claude-second"),
            ("gemini-proj", "gemini-second"),
        ):
            self.assertNotEqual(actual_args[first], actual_args[second])

    def test_codex_save_rejects_extra_manifest_arguments(self):
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", str(self.manifest), str(self.tmpdir / "other.tsv")],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("Unexpected argument", result.stderr)

    def test_codex_save_without_arguments_uses_default_manifest(self):
        for session, relative_path in (
            ("codexfarm", "manifest.tsv"),
            ("work", "manifests/work.tsv"),
        ):
            with self.subTest(session=session):
                env = {**self.env, "CODEX_SESSION": session}
                result = subprocess.run(
                    [REPO_ROOT / "bin" / "codex-save"],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                manifest = Path(env["XDG_CONFIG_HOME"]) / "codexfarm" / relative_path
                rows = manifest.read_text(encoding="utf-8").splitlines()
                self.assertEqual(rows[0], "name\tdir\tcmd\targs")
                self.assertIn(
                    "proj\t/tmp/project\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4",
                    rows,
                )

    def test_codex_save_trims_remain_on_exit_wrapper(self):
        env = self.env.copy()
        env["WRAPPED_CODEX_START"] = "1"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", str(self.manifest)],
            check=True,
            env=env,
        )

        rows = self.manifest.read_text(encoding="utf-8").splitlines()
        self.assertIn(
            "proj\t/tmp/project\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4",
            rows,
        )

    def test_codex_save_trims_quoted_command_with_trailing_space(self):
        env = self.env.copy()
        env["QUOTED_CODEX_START"] = "1"

        subprocess.run(
            [
                REPO_ROOT / "bin" / "codex-save",
                str(self.manifest),
            ],
            check=True,
            env=env,
        )

        rows = self.manifest.read_text(encoding="utf-8").splitlines()
        self.assertIn(
            "proj\t/tmp/project\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4", rows
        )

    def test_codex_save_refuses_fallback_and_preserves_existing_manifest(self):
        original = b"existing manifest must survive\n"
        self.manifest.write_bytes(original)
        env = self.env.copy()
        env["NO_CODEX_SESSION"] = "1"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", str(self.manifest)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.manifest.read_bytes(), original)
        self.assertIn("exact codex session", result.stderr.lower())
        self.assertNotIn("--allow-fallback", result.stderr)
        self.assertNotIn(self.hook_session_id, result.stderr)

    def test_best_effort_keeps_verified_sessions_when_one_pane_is_unresolved(self):
        self.manifest.write_text(
            "name\tdir\tcmd\targs\n"
            "previous\t/tmp\tcodex\tresume 123e4567-e89b-42d3-a456-426614174009\n"
        )
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-save", "--autosave", "--best-effort", str(self.manifest)],
            env={**self.env, "NO_CODEX_SESSION": "1"},
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        content = self.manifest.read_text()
        self.assertIn("previous\t", content)
        self.assertIn("claude-proj\t", content)
        self.assertIn("gemini-proj\t", content)
        self.assertNotIn("proj\t/tmp/project\tcodex\t", content)
        self.assertIn("remain unresolved", result.stderr)

    def test_codex_save_all_registered_writes_each_registered_manifest(self):
        registry = Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm" / "farms.tsv"
        registry.parent.mkdir(parents=True, exist_ok=True)
        work_manifest = self.tmpdir / "work.tsv"
        registry.write_text(
            f"session\tmanifest\nwork\t{work_manifest}\n",
            encoding="utf-8",
        )
        env = self.env.copy()

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", "--all-registered"],
            check=True,
            env=env,
        )

        rows = work_manifest.read_text(encoding="utf-8").splitlines()
        self.assertIn(
            "proj\t/tmp/project\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4",
            rows,
        )

    def test_codex_save_all_registered_rejects_allow_fallback(self):
        registry = Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm" / "farms.tsv"
        registry.parent.mkdir(parents=True, exist_ok=True)
        work_manifest = self.tmpdir / "work-fallback.tsv"
        registry.write_text(
            f"session\tmanifest\nwork\t{work_manifest}\n",
            encoding="utf-8",
        )
        env = self.env.copy()
        env["NO_CODEX_SESSION"] = "1"

        result = subprocess.run(
            [
                REPO_ROOT / "bin" / "codex-save",
                "--all-registered",
                "--allow-fallback",
            ],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(work_manifest.exists())

    def run_save(self, *args, **overrides):
        return subprocess.run(
            [REPO_ROOT / "bin" / "codex-save", *args, str(self.manifest)],
            env={**self.env, **overrides},
            text=True,
            capture_output=True,
            check=False,
        )

    def test_failed_window_listing_does_not_replace_manifest(self):
        self.manifest.write_text("previous snapshot\n")
        result = self.run_save(FAIL_LIST_WINDOWS="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.manifest.read_text(), "previous snapshot\n")

    def test_save_targets_exact_farm_name(self):
        log = self.tmpdir / "save-tmux.log"
        result = self.run_save(CODEX_SESSION="work", SAVE_TMUX_LOG=str(log))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("has-session -t =work", log.read_text().splitlines())
        self.assertIn("list-windows -t =work -F #{window_index}", log.read_text().splitlines())

    def test_empty_farm_does_not_replace_manifest(self):
        self.manifest.write_text("previous snapshot\n")
        result = self.run_save(EMPTY_FARM="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.manifest.read_text(), "previous snapshot\n")

    def test_save_archives_previous_snapshot_and_deduplicates_unchanged_saves(self):
        result = self.run_save(MULTI_SESSION="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        original = self.manifest.read_bytes()
        result = self.run_save()
        self.assertEqual(result.returncode, 0, result.stderr)
        history = Path(str(self.manifest) + ".history")
        snapshots = list(history.glob("*.tsv"))
        self.assertIn(original, [path.read_bytes() for path in snapshots])
        timestamp = self.manifest.stat().st_mtime_ns
        result = self.run_save()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.manifest.stat().st_mtime_ns, timestamp)
        self.assertEqual(list(history.glob("*.tsv")), snapshots)

    def test_autosave_preserves_larger_snapshot_and_archives_current_farm(self):
        result = self.run_save(MULTI_SESSION="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        original = self.manifest.read_bytes()
        result = self.run_save("--autosave")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.manifest.read_bytes(), original)
        self.assertIn("preserved", result.stdout.lower())
        snapshots = list(Path(str(self.manifest) + ".history").glob("*.tsv"))
        self.assertTrue(any(len(path.read_text().splitlines()) == 4 for path in snapshots))

    def test_autosave_preserves_different_conversations_even_with_same_window_count(self):
        result = self.run_save()
        self.assertEqual(result.returncode, 0, result.stderr)
        original = self.manifest.read_bytes()
        result = self.run_save(
            "--autosave", HOOK_SESSION_ID=self.hook_session_id, HOOK_SESSION_PID="101"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.manifest.read_bytes(), original)

    def test_autosave_promotes_snapshot_that_keeps_every_saved_session(self):
        self.assertEqual(self.run_save().returncode, 0)
        result = self.run_save("--autosave", MULTI_SESSION="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.manifest.read_text().splitlines()), 7)

    def test_save_rejects_ambiguous_process_session_files(self):
        proc_fd_dir = self.tmpdir / "proc" / "101" / "fd"
        proc_fd_dir.mkdir(parents=True)
        (proc_fd_dir / "7").symlink_to(self.codex_session_path)
        (proc_fd_dir / "8").symlink_to(
            self.codex_session_path.replace(
                "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4", self.second_codex_session_id
            )
        )
        result = self.run_save(CODEX_PROC_ROOT=str(self.tmpdir / "proc"))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.manifest.exists())

    def test_save_inspects_provider_wrapper_descendants(self):
        pgrep = self.tmpdir / "pgrep"
        with pgrep.open("a") as handle:
            handle.write('if [ "$2" = "101" ]; then printf "102\\n"; fi\n')
        proc_fd_dir = self.tmpdir / "proc" / "102" / "fd"
        proc_fd_dir.mkdir(parents=True)
        (proc_fd_dir / "7").symlink_to(self.custom_codex_session_path)
        result = self.run_save(NO_CODEX_SESSION="1", CODEX_PROC_ROOT=str(self.tmpdir / "proc"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("resume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4", self.manifest.read_text())

    @unittest.skipIf(fcntl is None, "advisory file locks are unavailable")
    def test_save_does_not_trust_lock_marker_inherited_from_tmux(self):
        lock_path = Path(str(self.manifest) + ".lock")
        with lock_path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            child = subprocess.Popen(
                [REPO_ROOT / "bin" / "codex-save", str(self.manifest)],
                env={**self.env, "CODEXFARM_LOCKED_MANIFEST": str(self.manifest)},
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    child.wait(timeout=3)
                self.assertFalse(self.manifest.exists())
                fcntl.flock(handle, fcntl.LOCK_UN)
                # The assertion above checks lock exclusion. Allow the full
                # provider scan to finish on slower macOS shell launches.
                stdout, stderr = child.communicate(timeout=60)
                self.assertEqual(child.returncode, 0, stdout + stderr)
            finally:
                if child.poll() is None:
                    child.kill()
                child.communicate()


class RestoreScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="restore-script-test-"))
        self.tmux_log = self.tmpdir / "tmux.log"
        self.codex_add_log = self.tmpdir / "codex-add.log"
        self.manifest = self.tmpdir / "manifest.tsv"
        self.project_dir = self.tmpdir / "project"
        self.project_dir.mkdir()

        tmux_stub = """#!/usr/bin/env bash
set -euo pipefail
log="${TMUX_LOG}"
echo "$*" >> "$log"
case "$1" in
  has-session)
    exit 1
    ;;
  list-sessions)
    if [ -n "${TMUX_OTHER_SESSION:-}" ]; then
      printf '%s\n' "$TMUX_OTHER_SESSION"
    fi
    exit 0
    ;;
  list-panes)
    target=""
    while [ "$#" -gt 0 ]; do
      case "$1" in
        -t) target="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    [ "${FAIL_RESTORE_LIST_PANES:-}" != "$target" ] || exit 1
    printf '%s.0\\n' "$target"
    if [ "${RESTORE_SECONDARY:-0}" = 1 ] && [ "$target" = @9 ]; then printf '@9.1\\n'; fi
    exit 0
    ;;
  list-windows)
    format=""
    target=""
    while [ "$#" -gt 0 ]; do
      case "$1" in
        -F) format="$2"; shift 2 ;;
        -t) target="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    if [ "${REQUIRE_REAL_TAB:-0}" = "1" ] && [ "$format" != $'#{window_id}\\t#{window_name}' ]; then
      printf 'list-windows format does not contain a real tab\\n' >&2
      exit 64
    fi
    if [ "$target" = "=${TMUX_OTHER_SESSION:-}" ] && [ -n "${TMUX_OTHER_WINDOWS_OUTPUT:-}" ]; then
      printf '%s\n' "$TMUX_OTHER_WINDOWS_OUTPUT"
      exit 0
    fi
    if [ -n "${TMUX_WINDOWS_OUTPUT:-}" ]; then
      printf '%s\n' "${TMUX_WINDOWS_OUTPUT}"
    fi
    if [ -f "${TMUX_STATE_FILE}" ]; then
      cat "${TMUX_STATE_FILE}"
    fi
    exit 0
    ;;
  show-options)
    target=""
    while [ "$#" -gt 0 ]; do
      case "$1" in
        -t) target="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    if [ "$target" = "${TMUX_STABLE_TARGET:-}" ] && [ -n "${TMUX_STABLE_NAME:-}" ]; then
      printf '%s\n' "$TMUX_STABLE_NAME"
    fi
    exit 0
    ;;
  kill-window)
    if [ "${3:-}" = "${TMUX_KILL_FAIL_TARGET:-}" ]; then
      exit 1
    fi
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
"""
        codex_add_stub = """#!/usr/bin/env bash
set -euo pipefail
echo "$CODEX_NAME|$CODEX_CMD|$CODEX_ARGS|$*" >> "${CODEX_ADD_LOG}"
count=0
if [ -f "${TMUX_STATE_FILE}" ]; then
  while IFS= read -r _line; do
    count=$((count + 1))
  done < "${TMUX_STATE_FILE}"
fi
count=$((count + 1))
printf '@new%s\\t%s\\n' "$count" "$CODEX_NAME" >> "${TMUX_STATE_FILE}"
exit 0
"""
        make_executable(self.tmpdir / "tmux", tmux_stub)
        make_executable(self.tmpdir / "codex-add", codex_add_stub)

        self.manifest.write_text(
            "name\tdir\tcmd\targs\n"
            f"proj\t{self.project_dir}\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4\n",
            encoding="utf-8",
        )

        self.env = os.environ.copy()
        self.env["PATH"] = f"{self.tmpdir}:{self.env.get('PATH', '')}"
        self.env["TMUX_LOG"] = str(self.tmux_log)
        self.env["TMUX_STATE_FILE"] = str(self.tmpdir / "tmux-state.tsv")
        self.env["CODEX_ADD_LOG"] = str(self.codex_add_log)
        self.env["CODEX_AUTOSERVICE_CHOICE"] = "no"
        self.env.pop("TMUX", None)
        self.env["HOME"] = str(self.tmpdir)
        self.env["XDG_CONFIG_HOME"] = str(self.tmpdir / "config")
        self.env["CODEX_ADD_BIN"] = str(self.tmpdir / "codex-add")
        self.env["CODEXFARM_RESTORE_DELAY_SECONDS"] = "0"
        self.env["XDG_STATE_HOME"] = str(self.tmpdir / "state")
        self.env["CODEXFARM_RESTORE_DIAGNOSTICS"] = "0"
        proc = self.tmpdir / "proc"
        proc.mkdir()
        (proc / "meminfo").write_text("MemTotal: 8000000 kB\nMemAvailable: 4000000 kB\n")
        self.env["CODEX_PROC_ROOT"] = str(proc)
        identity_stub = self.tmpdir / "pane-identity"
        make_executable(
            identity_stub,
            """#!/usr/bin/env bash
case "$2" in
  @1.0) if [ "${BOARD_LINK_IDENTITY:-0}" = "1" ]; then printf 'claude\\t019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4\\n'; else exit 1; fi ;;
  @9.0) printf '%s\\t%s\\n' "${EXISTING_PROVIDER:-codex}" "${EXISTING_SESSION_ID:-019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4}" ;;
  @10.0) printf 'codex\\t123e4567-e89b-42d3-a456-426614174001\\n' ;;
  @9.1) printf 'codex\\t123e4567-e89b-42d3-a456-426614174001\\n' ;;
  *) exit 1 ;;
esac
""",
        )
        self.env["CODEX_PANE_IDENTITY_BIN"] = str(identity_stub)

    def read_tmux_commands(self) -> list[list[str]]:
        lines = self.tmux_log.read_text(encoding="utf-8").splitlines()
        return [line.split() for line in lines]

    def write_duplicate_manifest(self) -> tuple[str, str]:
        first_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        second_id = "123e4567-e89b-42d3-a456-426614174001"
        self.manifest.write_text(
            "name\tdir\tcmd\targs\n"
            f"dup\t{self.project_dir}\tcodex\tresume {first_id}\n"
            f"dup\t{self.project_dir}\tcodex\tresume {second_id}\n",
            encoding="utf-8",
        )
        return first_id, second_id

    def test_restore_without_arguments_uses_default_manifest(self):
        default_manifest = Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm" / "manifest.tsv"
        default_manifest.parent.mkdir(parents=True)
        default_manifest.write_bytes(self.manifest.read_bytes())
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore"],
            env={**self.env, "CODEX_SESSION": "codexfarm"},
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Restore complete from {default_manifest}", result.stdout)
        self.assertEqual(
            self.codex_add_log.read_text().splitlines(),
            [
                "proj|codex|-c check_for_update_on_startup=false "
                f"resume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4|-d {self.project_dir}"
            ],
        )

    def test_force_restore_into_empty_farm_launches_without_removing_windows(self):
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--force", str(self.manifest)],
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.codex_add_log.read_text().splitlines()), 1)
        self.assertFalse(any(cmd[0] == "kill-window" for cmd in self.read_tmux_commands()))

    def test_restore_diagnostics_record_results_without_private_manifest_data(self):
        self.env["CODEXFARM_RESTORE_DIAGNOSTICS"] = "1"
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", str(self.manifest)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        log = Path(self.env["XDG_STATE_HOME"]) / "codexfarm/diagnostics/restore.jsonl"
        records = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({record["run_id"] for record in records}, {records[0]["run_id"]})
        launches = [record for record in records if record["event"].startswith("launch_")]
        self.assertEqual([record["event"] for record in launches], ["launch_start", "launch_end"])
        self.assertEqual(launches[-1]["exit_code"], 0)
        self.assertTrue(
            all(record["exit_code"] == 0 for record in records if record["event"] == "exit")
        )
        for secret in (str(self.project_dir), "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"):
            self.assertNotIn(secret, log.read_text())

    def test_restore_diagnostics_preserve_refusal_exit_status(self):
        self.env["CODEXFARM_RESTORE_DIAGNOSTICS"] = "1"
        (Path(self.env["CODEX_PROC_ROOT"]) / "meminfo").write_text(
            "MemTotal: 8000000 kB\nMemAvailable: 100000 kB\n"
        )
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--enforce-memory-pressure", str(self.manifest)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        log = Path(self.env["XDG_STATE_HOME"]) / "codexfarm/diagnostics/restore.jsonl"
        records = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("memory_refused", [record["event"] for record in records])
        self.assertEqual(records[-1]["event"], "exit")
        self.assertEqual(records[-1]["exit_code"], 3)
        self.assertFalse(self.tmux_log.exists())

    def test_failed_diagnostics_do_not_block_restore_or_change_its_exit_status(self):
        broken = self.tmpdir / "broken-diagnostics"
        make_executable(broken, "#!/bin/sh\nexit 17\n")
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", str(self.manifest)],
            env={
                **self.env,
                "CODEXFARM_RESTORE_DIAGNOSTICS": "1",
                "CODEX_RESTORE_DIAGNOSTICS_BIN": str(broken),
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("diagnostics unavailable", result.stderr)
        self.assertTrue(self.codex_add_log.exists())

    def test_codex_restore_launches_saved_codex_resume_command(self):
        original_manifest = self.manifest.read_bytes()
        subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            check=True,
            env=self.env,
        )

        add_calls = (
            self.codex_add_log.read_text(encoding="utf-8").splitlines()
            if self.codex_add_log.exists()
            else []
        )
        self.assertEqual(
            add_calls,
            [
                "proj|codex|-c check_for_update_on_startup=false "
                f"resume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4|-d {self.project_dir}"
            ],
        )
        self.assertEqual(self.manifest.read_bytes(), original_manifest)
        self.assertFalse(
            any(cmd and cmd[0] == "send-keys" for cmd in self.read_tmux_commands()),
            "restore should launch the resume command instead of typing it into a running CLI",
        )

    def test_restore_defaults_to_warning_even_before_force_deletion(self):
        (Path(self.env["CODEX_PROC_ROOT"]) / "meminfo").write_text(
            "MemTotal: 8000000 kB\nMemAvailable: 100000 kB\n"
        )
        self.env["TMUX_WINDOWS_OUTPUT"] = "@1\tproj"
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--force", str(self.manifest)],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Memory critical", result.stdout + result.stderr)
        self.assertTrue(any(cmd[0] == "kill-window" for cmd in self.read_tmux_commands()))
        self.assertTrue(self.codex_add_log.exists())

    def test_empty_explicit_memory_policy_is_invalid_before_mutation(self):
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", str(self.manifest)],
            env={**self.env, "CODEXFARM_RESTORE_MEMORY_POLICY": ""},
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(self.tmux_log.exists())

    def test_memory_policy_invalid_before_mutation_and_cli_overrides_environment(self):
        self.env["CODEXFARM_RESTORE_MEMORY_POLICY"] = "invalid"
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", str(self.manifest)],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(self.tmux_log.exists())
        for flag in ("--enforce-memory-pressure", "--ignore-memory-pressure"):
            Path(self.env["TMUX_STATE_FILE"]).unlink(missing_ok=True)
            result = subprocess.run(
                [REPO_ROOT / "bin/codex-restore", flag, str(self.manifest)],
                env=self.env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_or_broken_memory_helper_warns_and_enforcement_refuses(self):
        helper = self.tmpdir / "health-helper"
        for broken in (False, True):
            if broken:
                make_executable(helper, "#!/bin/sh\nexit 17\n")
            for policy, code in (("warn", 0), ("enforce", 3), ("ignore", 0)):
                with self.subTest(broken=broken, policy=policy):
                    self.tmux_log.unlink(missing_ok=True)
                    self.codex_add_log.unlink(missing_ok=True)
                    Path(self.env["TMUX_STATE_FILE"]).unlink(missing_ok=True)
                    result = subprocess.run(
                        [REPO_ROOT / "bin/codex-restore", str(self.manifest)],
                        env={
                            **self.env,
                            "CODEX_HEALTH_BIN": str(helper),
                            "CODEXFARM_RESTORE_MEMORY_POLICY": policy,
                        },
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, code, result.stderr)
                    if policy == "enforce":
                        self.assertFalse(self.tmux_log.exists())
                    elif policy == "warn":
                        self.assertIn("warning", result.stderr.lower())

    def test_registered_restore_propagates_cli_policy_over_invalid_environment(self):
        registry = Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm/farms.tsv"
        registry.parent.mkdir(parents=True)
        registry.write_text(f"session\tmanifest\nwork\t{self.manifest}\n")
        (Path(self.env["CODEX_PROC_ROOT"]) / "meminfo").write_text(
            "MemTotal: 8000000 kB\nMemAvailable: 100000 kB\n"
        )
        for flag, launches in (
            ("--enforce-memory-pressure", False),
            ("--ignore-memory-pressure", True),
        ):
            with self.subTest(flag=flag):
                self.tmux_log.unlink(missing_ok=True)
                self.codex_add_log.unlink(missing_ok=True)
                Path(self.env["TMUX_STATE_FILE"]).unlink(missing_ok=True)
                result = subprocess.run(
                    [REPO_ROOT / "bin/codex-restore", "--all-registered", flag],
                    env={**self.env, "CODEXFARM_RESTORE_MEMORY_POLICY": "invalid"},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode == 0, launches, result.stderr)
                self.assertEqual(self.codex_add_log.exists(), launches)
                if not launches:
                    self.assertFalse(self.tmux_log.exists())
        self.codex_add_log.unlink(missing_ok=True)
        Path(self.env["TMUX_STATE_FILE"]).unlink(missing_ok=True)
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--all-registered"],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.codex_add_log.exists())
        self.assertIn("Memory critical", result.stdout)

    def test_provider_restore_wrappers_obey_advisory_enforce_and_ignore(self):
        session_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        (Path(self.env["CODEX_PROC_ROOT"]) / "meminfo").write_text(
            "MemTotal: 8000000 kB\nMemAvailable: 100000 kB\n"
        )
        for provider in ("claude", "gemini"):
            self.manifest.write_text(
                f"name\tdir\tcmd\targs\nproj\t{self.project_dir}\t{provider}\t--resume {session_id}\n"
            )
            for flags, expected in (
                ((), 0),
                (("--enforce-memory-pressure",), 3),
                (("--ignore-memory-pressure",), 0),
            ):
                with self.subTest(provider=provider, flags=flags):
                    self.tmux_log.unlink(missing_ok=True)
                    self.codex_add_log.unlink(missing_ok=True)
                    Path(self.env["TMUX_STATE_FILE"]).unlink(missing_ok=True)
                    result = subprocess.run(
                        [REPO_ROOT / "bin" / f"{provider}-restore", *flags, str(self.manifest)],
                        env=self.env,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    if expected:
                        self.assertFalse(self.tmux_log.exists())
                    else:
                        self.assertIn(
                            f"|{provider}|--resume {session_id}|", self.codex_add_log.read_text()
                        )

    def test_restore_ignore_skips_helper_and_enforce_passes_enforcement_flag(self):
        helper = self.tmpdir / "health-helper"
        log = self.tmpdir / "health-args"
        make_executable(helper, '#!/bin/sh\nprintf "%s\n" "$*" >> "' + str(log) + '"\n')
        self.env["CODEX_HEALTH_BIN"] = str(helper)
        for policy in ("ignore", "enforce"):
            Path(self.env["TMUX_STATE_FILE"]).unlink(missing_ok=True)
            result = subprocess.run(
                [REPO_ROOT / "bin/codex-restore", str(self.manifest)],
                env={**self.env, "CODEXFARM_RESTORE_MEMORY_POLICY": policy},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            if policy == "ignore":
                self.assertFalse(log.exists())
            else:
                self.assertTrue(log.exists())
                self.assertEqual(
                    set(log.read_text().splitlines()), {"--restore-check --enforce-memory-pressure"}
                )

    def test_restore_critical_memory_stops_before_force_deletes_or_launches(self):
        (Path(self.env["CODEX_PROC_ROOT"]) / "meminfo").write_text(
            "MemTotal: 8000000 kB\nMemAvailable: 100000 kB\n"
        )
        result = subprocess.run(
            [
                REPO_ROOT / "bin/codex-restore",
                "--enforce-memory-pressure",
                "--force",
                str(self.manifest),
            ],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertFalse(self.tmux_log.exists())
        self.assertFalse(self.codex_add_log.exists())
        self.assertIn("manifest is unchanged", result.stderr)

    def test_restore_stops_if_pressure_rises_between_launches(self):
        self.write_duplicate_manifest()
        add = self.tmpdir / "codex-add"
        add.write_text(
            add.read_text().replace(
                "exit 0",
                'printf "MemTotal: 8000000 kB\\nMemAvailable: 100000 kB\\n" > "$CODEX_PROC_ROOT/meminfo"\nexit 0',
            )
        )
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--enforce-memory-pressure", str(self.manifest)],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(len(self.codex_add_log.read_text().splitlines()), 1)

    def test_restore_paces_launches_and_allows_explicit_memory_override(self):
        self.write_duplicate_manifest()
        (Path(self.env["CODEX_PROC_ROOT"]) / "meminfo").write_text(
            "MemTotal: 8000000 kB\nMemAvailable: 100000 kB\n"
        )
        make_executable(
            self.tmpdir / "sleep", '#!/bin/sh\nprintf "delay=%s\\n" "$1" >> "$CODEX_ADD_LOG"\n'
        )
        result = subprocess.run(
            [
                REPO_ROOT / "bin/codex-restore",
                "--delay",
                "2",
                "--ignore-memory-pressure",
                str(self.manifest),
            ],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.codex_add_log.read_text().splitlines()[1], "delay=2")

    def test_restore_rejects_nonfinite_delay_before_mutation(self):
        for delay in ("NaN", "-1", "301", "inf"):
            result = subprocess.run(
                [REPO_ROOT / "bin/codex-restore", "--delay", delay, str(self.manifest)],
                env=self.env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(self.tmux_log.exists())

    def test_codex_restore_repairs_existing_child_thread_manifest(self):
        root_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        child_id = "123e4567-e89b-42d3-a456-426614174099"
        session_dir = self.tmpdir / ".codex" / "sessions" / "2026" / "09" / "01"
        session_dir.mkdir(parents=True)
        child_path = session_dir / f"rollout-child-{child_id}.jsonl"
        child_path.write_text(
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {
                        "id": child_id,
                        "session_id": root_id,
                        "parent_thread_id": root_id,
                        "source": {"subagent": {"thread_spawn": {"parent_thread_id": root_id}}},
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.manifest.write_text(
            f"name\tdir\tcmd\targs\nproj\t{self.project_dir}\tcodex\tresume {child_id}\n",
            encoding="utf-8",
        )

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        add_calls = self.codex_add_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            add_calls,
            [
                f"proj|codex|-c check_for_update_on_startup=false resume {root_id}"
                f"|-d {self.project_dir}"
            ],
        )
        self.assertNotIn(child_id, result.stdout + result.stderr)

    @unittest.skipIf(fcntl is None, "advisory file locks are unavailable")
    def test_scheduled_restore_leaves_externally_owned_conversation_alone(self):
        session_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        lock_dir = self.tmpdir / ".codex/thread-writer-locks"
        lock_dir.mkdir(parents=True)
        with (lock_dir / f"{session_id}.lock").open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = subprocess.run(
                [REPO_ROOT / "bin/codex-restore", "--skip-active", str(self.manifest)],
                env={**self.env, "CODEXFARM_RESTORE_WRITER_WAIT_SECONDS": "0"},
                text=True,
                capture_output=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already active", result.stdout)
        self.assertFalse(self.codex_add_log.exists())

    @unittest.skipIf(fcntl is None, "advisory file locks are unavailable")
    def test_codex_restore_refuses_thread_with_persistent_active_writer(self):
        session_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        lock_dir = self.tmpdir / ".codex" / "thread-writer-locks"
        lock_dir.mkdir(parents=True)
        lock_path = lock_dir / f"{session_id}.lock"
        env = self.env.copy()
        env["CODEXFARM_RESTORE_WRITER_WAIT_SECONDS"] = "0"

        with lock_path.open("a+b") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = subprocess.run(
                [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.codex_add_log.exists())
        self.assertIn("active in another Codex process", result.stderr)
        self.assertIn("proj", result.stderr)
        self.assertNotIn(session_id, result.stderr)

    @unittest.skipIf(fcntl is None, "advisory file locks are unavailable")
    def test_codex_restore_waits_for_writer_released_during_shutdown(self):
        session_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        lock_dir = self.tmpdir / ".codex" / "thread-writer-locks"
        lock_dir.mkdir(parents=True)
        lock_path = lock_dir / f"{session_id}.lock"
        env = self.env.copy()
        env["CODEXFARM_RESTORE_WRITER_WAIT_SECONDS"] = "2"

        with lock_path.open("a+b") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = threading.Timer(
                0.2,
                lambda: fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN),
            )
            release.start()
            started = time.monotonic()
            result = subprocess.run(
                [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            elapsed = time.monotonic() - started
            release.join()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(elapsed, 0.15)
        self.assertTrue(self.codex_add_log.exists())

    def test_codex_restore_creates_every_fresh_duplicate_name_row(self):
        first_id, second_id = self.write_duplicate_manifest()

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            check=True,
            env=self.env,
        )

        add_calls = self.codex_add_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            add_calls,
            [
                f"dup|codex|-c check_for_update_on_startup=false resume {first_id}"
                f"|-d {self.project_dir}",
                f"dup|codex|-c check_for_update_on_startup=false resume {second_id}"
                f"|-d {self.project_dir}",
            ],
        )

    def test_codex_restore_adds_only_missing_duplicate_occurrence(self):
        _first_id, second_id = self.write_duplicate_manifest()
        env = self.env.copy()
        env["TMUX_WINDOWS_OUTPUT"] = "@9\tdup"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            check=True,
            env=env,
        )

        add_calls = (
            self.codex_add_log.read_text(encoding="utf-8").splitlines()
            if self.codex_add_log.exists()
            else []
        )
        self.assertEqual(
            add_calls,
            [
                f"dup|codex|-c check_for_update_on_startup=false resume {second_id}"
                f"|-d {self.project_dir}"
            ],
        )

    def test_codex_restore_is_idempotent_with_two_existing_duplicates(self):
        self.write_duplicate_manifest()
        env = self.env.copy()
        env["TMUX_WINDOWS_OUTPUT"] = "@9\tdup\n@10\t*READY* dup"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            check=True,
            env=env,
        )

        self.assertFalse(self.codex_add_log.exists())

    def test_codex_restore_force_replaces_all_duplicate_occurrences_once(self):
        self.write_duplicate_manifest()
        env = self.env.copy()
        env["TMUX_WINDOWS_OUTPUT"] = "@9\tdup\n@10\t*READY* dup"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", "--force", str(self.manifest)],
            check=True,
            env=env,
        )

        commands = self.read_tmux_commands()
        killed = [command for command in commands if command[0] == "kill-window"]
        self.assertEqual(
            killed,
            [["kill-window", "-t", "@9"], ["kill-window", "-t", "@10"]],
        )
        self.assertEqual(
            len(self.codex_add_log.read_text(encoding="utf-8").splitlines()),
            2,
        )

    def test_codex_restore_force_stops_if_an_existing_window_cannot_be_removed(self):
        self.write_duplicate_manifest()
        env = self.env.copy()
        env["TMUX_WINDOWS_OUTPUT"] = "@9\tdup"
        env["TMUX_KILL_FAIL_TARGET"] = "@9"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", "--force", str(self.manifest)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.codex_add_log.exists())
        self.assertIn("Unable to remove existing window", result.stderr)

    def test_codex_restore_seeds_exact_session_metadata_without_printing_id(self):
        session_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        commands = self.read_tmux_commands()
        self.assertIn(
            [
                "set-option",
                "-p",
                "-t",
                "@new1.0",
                "@codexfarm_provider",
                "codex",
            ],
            commands,
        )
        self.assertIn(
            [
                "set-option",
                "-p",
                "-t",
                "@new1.0",
                "@codexfarm_session_source",
                "restore",
            ],
            commands,
        )
        self.assertIn(
            [
                "set-option",
                "-p",
                "-t",
                "@new1.0",
                "@codexfarm_session_id",
                session_id,
            ],
            commands,
        )
        self.assertNotIn(session_id, result.stdout)
        self.assertNotIn(session_id, result.stderr)

    def test_codex_restore_matches_stable_pane_name_when_native_title_changes(self):
        env = self.env.copy()
        env["TMUX_WINDOWS_OUTPUT"] = "@9\tnode"
        env["TMUX_STABLE_TARGET"] = "@9.0"
        env["TMUX_STABLE_NAME"] = "proj"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            check=True,
            env=env,
        )

        self.assertFalse(self.codex_add_log.exists())

    def test_codex_restore_requests_tab_delimited_window_fields(self):
        env = self.env.copy()
        env["REQUIRE_REAL_TAB"] = "1"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            check=True,
            env=env,
        )

    def test_codex_restore_rejects_legacy_codex_without_exact_id(self):
        self.manifest.write_text(
            f"name\tdir\tcmd\targs\nproj\t{self.project_dir}\tcodex\t\n",
            encoding="utf-8",
        )

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(self.codex_add_log.exists())
        self.assertFalse(self.tmux_log.exists())

    def test_codex_restore_uses_manifest_tool_for_claude(self):
        session_id = "54f5b65c-a31c-4aa1-b91b-896b35e2a759"
        self.manifest.write_text(
            f"name\tdir\tcmd\targs\nproj\t{self.project_dir}\tclaude\t--resume {session_id}\n",
            encoding="utf-8",
        )

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            check=True,
            env=self.env,
        )

        add_calls = self.codex_add_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(add_calls, [f"proj|claude|--resume {session_id}|-d {self.project_dir}"])

    def test_codex_restore_uses_manifest_tool_for_gemini(self):
        session_id = "27bd36d0-2977-4cce-9d5d-33764d915f1d"
        self.manifest.write_text(
            f"name\tdir\tcmd\targs\nproj\t{self.project_dir}\tgemini\t--resume {session_id}\n",
            encoding="utf-8",
        )

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            check=True,
            env=self.env,
        )

        add_calls = self.codex_add_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(add_calls, [f"proj|gemini|--resume {session_id}|-d {self.project_dir}"])

    def test_restore_skips_exact_provider_conversation_active_in_another_farm(self):
        session_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        for provider in ("claude", "gemini"):
            with self.subTest(provider=provider):
                self.tmux_log.unlink(missing_ok=True)
                self.codex_add_log.unlink(missing_ok=True)
                Path(self.env["TMUX_STATE_FILE"]).unlink(missing_ok=True)
                self.manifest.write_text(
                    f"name\tdir\tcmd\targs\nproj\t{self.project_dir}\t{provider}\t--resume {session_id}\n"
                )
                env = {
                    **self.env,
                    "TMUX_OTHER_SESSION": "other-farm",
                    "TMUX_OTHER_WINDOWS_OUTPUT": "@9\tforeign",
                    "EXISTING_PROVIDER": provider,
                }
                result = subprocess.run(
                    [REPO_ROOT / "bin/codex-restore", str(self.manifest)],
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Skipping existing conversation", result.stdout)
                self.assertFalse(self.codex_add_log.exists())

    def test_force_restore_checks_other_farms_before_removing_windows(self):
        session_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        self.manifest.write_text(
            f"name\tdir\tcmd\targs\nproj\t{self.project_dir}\tclaude\t--resume {session_id}\n"
        )
        env = {
            **self.env,
            "TMUX_OTHER_SESSION": "other-farm",
            "TMUX_OTHER_WINDOWS_OUTPUT": "@9\tforeign",
            "EXISTING_PROVIDER": "claude",
            "TMUX_WINDOWS_OUTPUT": "@1\tproj",
        }
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--force", str(self.manifest)],
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.codex_add_log.exists())
        self.assertFalse(any(cmd[0] == "kill-window" for cmd in self.read_tmux_commands()))

    def test_force_restore_allows_a_board_link_to_its_own_window(self):
        session_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        self.manifest.write_text(
            f"name\tdir\tcmd\targs\nproj\t{self.project_dir}\tclaude\t--resume {session_id}\n"
        )
        env = {
            **self.env,
            "TMUX_OTHER_SESSION": "board",
            "TMUX_OTHER_WINDOWS_OUTPUT": "@1\tproj",
            "TMUX_WINDOWS_OUTPUT": "@1\tproj",
            "BOARD_LINK_IDENTITY": "1",
        }
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--force", str(self.manifest)],
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(cmd[0] == "kill-window" for cmd in self.read_tmux_commands()))

    def test_codex_restore_keeps_wrapper_provider_for_a_custom_command(self):
        custom_agent = self.tmpdir / "custom-agent"
        checking_add = self.tmpdir / "checking-add"
        make_executable(custom_agent, "#!/usr/bin/env bash\nexit 0\n")
        make_executable(
            checking_add,
            """#!/usr/bin/env bash
set -euo pipefail
[ "${CODEX_TOOL_NAME}" = codex ]
[ "${CODEX_CMD}" = "${EXPECTED_CUSTOM_COMMAND}" ]
""",
        )
        self.manifest.write_text(
            f"name\tdir\tcmd\targs\ncustom\t{self.project_dir}\t{custom_agent}\t--flag\n",
            encoding="utf-8",
        )
        env = self.env.copy()
        env["CODEX_ADD_BIN"] = str(checking_add)
        env["EXPECTED_CUSTOM_COMMAND"] = str(custom_agent)

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_codex_restore_skips_existing_annotated_window_name(self):
        env = self.env.copy()
        env["TMUX_WINDOWS_OUTPUT"] = "@9\t*RUN* proj"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            check=True,
            env=env,
        )

        add_calls = (
            self.codex_add_log.read_text(encoding="utf-8").splitlines()
            if self.codex_add_log.exists()
            else []
        )
        self.assertEqual(add_calls, [])

    def test_codex_restore_matches_stacked_annotated_window_name(self):
        env = self.env.copy()
        for marker in ("*512+MB**", "*349.1MB**", "*349MB**"):
            with self.subTest(marker=marker):
                env["TMUX_WINDOWS_OUTPUT"] = f"@9\t*READY* {marker} *RUN* proj"
                subprocess.run(
                    [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
                    check=True,
                    env=env,
                )
                add_calls = (
                    self.codex_add_log.read_text(encoding="utf-8").splitlines()
                    if self.codex_add_log.exists()
                    else []
                )
                self.assertEqual(add_calls, [])

    def test_codex_restore_rejects_invalid_manifest_header(self):
        self.manifest.write_text("bad\theader\n", encoding="utf-8")

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("Malformed manifest header", result.stderr)
        self.assertFalse(self.tmux_log.exists())

    def test_codex_restore_falls_back_when_saved_directory_is_missing(self):
        missing_dir = self.tmpdir / "missing"
        session_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        self.manifest.write_text(
            f"name\tdir\tcmd\targs\nproj\t{missing_dir}\tcodex\tresume {session_id}\n",
            encoding="utf-8",
        )

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            check=True,
            env=self.env,
        )

        add_calls = self.codex_add_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            add_calls,
            [
                f"proj|codex|-c check_for_update_on_startup=false resume {session_id}|-d {self.tmpdir}"
            ],
        )

    def test_restore_validates_every_row_before_force_kills_windows(self):
        with self.manifest.open("a") as handle:
            handle.write(f"unsafe\t{self.project_dir}\tcodex\tresume --last\n")
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", "--force", str(self.manifest)],
            env={**self.env, "TMUX_WINDOWS_OUTPUT": "@9\tproj"},
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(self.codex_add_log.exists())
        self.assertFalse(self.tmux_log.exists())

    def test_restore_empty_command_error_explains_recovery_without_touching_tmux(self):
        with self.manifest.open("a") as handle:
            handle.write(f"nano\t{self.project_dir}\t\t\n")
        original = self.manifest.read_bytes()
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", str(self.manifest)],
            env=self.env,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("window 'nano'", result.stderr)
        self.assertIn("--repair-manifest", result.stderr)
        self.assertIn("--list-snapshots", result.stderr)
        self.assertEqual(self.manifest.read_bytes(), original)
        self.assertFalse(self.codex_add_log.exists())
        self.assertFalse(self.tmux_log.exists())

    def test_restore_explicit_repair_backs_up_then_launches_only_verified_rows(self):
        with self.manifest.open("a") as handle:
            handle.write(f"nano\t{self.project_dir}\t\t\n")
        original = self.manifest.read_bytes()
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--repair-manifest", str(self.manifest)],
            env=self.env,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Omitted row 3", result.stderr)
        self.assertEqual(len(self.codex_add_log.read_text().splitlines()), 1)
        self.assertNotIn("nano", self.codex_add_log.read_text())
        self.assertTrue(
            any(
                path.read_bytes() == original
                for path in self.manifest.with_name(self.manifest.name + ".history").glob("*.tsv")
            )
        )
        receipt = json.loads(
            self.manifest.with_name(self.manifest.name + ".restore.json").read_text()
        )
        self.assertTrue(receipt["complete"])
        self.assertEqual(receipt["expected_rows"], 1)

    def test_restore_repair_keeps_unsafe_manifest_and_windows_untouched(self):
        with self.manifest.open("a") as handle:
            handle.write(f"nano\t{self.project_dir}\t\t\n")
            handle.write(f"unsafe\t{self.project_dir}\tcodex\tresume --last\n")
        original = self.manifest.read_bytes()
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--force", "--repair-manifest", str(self.manifest)],
            env={**self.env, "TMUX_WINDOWS_OUTPUT": "@9\tproj"},
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.manifest.read_bytes(), original)
        self.assertFalse(self.codex_add_log.exists())
        self.assertFalse(self.tmux_log.exists())
        self.assertFalse(self.manifest.with_name(self.manifest.name + ".history").exists())

    def test_restore_repair_cannot_be_combined_with_read_only_snapshot_listing(self):
        result = subprocess.run(
            [
                REPO_ROOT / "bin/codex-restore",
                "--repair-manifest",
                "--list-snapshots",
                str(self.manifest),
            ],
            env=self.env,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("cannot be combined", result.stderr)
        self.assertFalse(self.tmux_log.exists())

    def test_restore_rejects_two_child_ids_for_one_root_before_force(self):
        first, second = self.write_duplicate_manifest()
        root_id = "123e4567-e89b-42d3-a456-426614174099"
        session_dir = self.tmpdir / ".codex" / "sessions"
        session_dir.mkdir(parents=True)
        for child_id in (first, second):
            (session_dir / f"rollout-{child_id}.jsonl").write_text(
                json.dumps(
                    {
                        "type": "session_meta",
                        "payload": {
                            "id": child_id,
                            "session_id": root_id,
                            "source": {"subagent": {}},
                        },
                    }
                )
                + "\n"
            )
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", "--force", str(self.manifest)],
            env={**self.env, "TMUX_WINDOWS_OUTPUT": "@9\tdup"},
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(self.codex_add_log.exists())
        self.assertFalse(self.tmux_log.exists())
        with self.manifest.open("a") as handle:
            handle.write(f"nano\t{self.project_dir}\t\t\n")
        original = self.manifest.read_bytes()
        repaired = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--force", "--repair-manifest", str(self.manifest)],
            env={**self.env, "TMUX_WINDOWS_OUTPUT": "@9\tdup"},
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(repaired.returncode, 2, repaired.stderr)
        self.assertEqual(self.manifest.read_bytes(), original)
        self.assertFalse(self.codex_add_log.exists())
        self.assertFalse(self.tmux_log.exists())
        self.assertFalse(self.manifest.with_name(self.manifest.name + ".history").exists())

    def test_restore_does_not_claim_success_for_same_name_with_different_conversation(self):
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            env={
                **self.env,
                "TMUX_WINDOWS_OUTPUT": "@9\tproj",
                "EXISTING_SESSION_ID": "123e4567-e89b-42d3-a456-426614174001",
            },
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(self.codex_add_log.exists())
        self.assertIn("different or unverified conversation", result.stderr)

    def test_restore_finds_exact_conversation_after_window_rename(self):
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            env={**self.env, "TMUX_WINDOWS_OUTPUT": "@9\tchanged-name"},
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.codex_add_log.exists())

    def test_restore_finds_conversation_in_secondary_pane_of_same_or_other_farm(self):
        session_id = "123e4567-e89b-42d3-a456-426614174001"
        self.manifest.write_text(
            f"name\tdir\tcmd\targs\nproj\t{self.project_dir}\tcodex\tresume {session_id}\n"
        )
        for other in (False, True):
            with self.subTest(other_farm=other):
                self.codex_add_log.unlink(missing_ok=True)
                Path(self.env["TMUX_STATE_FILE"]).unlink(missing_ok=True)
                options = {"RESTORE_SECONDARY": "1"}
                if other:
                    options.update(
                        TMUX_OTHER_SESSION="other", TMUX_OTHER_WINDOWS_OUTPUT="@9\tforeign"
                    )
                else:
                    options["TMUX_WINDOWS_OUTPUT"] = "@9\tchanged-name"
                result = subprocess.run(
                    [REPO_ROOT / "bin/codex-restore", str(self.manifest)],
                    env={**self.env, **options},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(self.codex_add_log.exists())
                self.assertIn("Skipping existing conversation", result.stdout)

    def test_force_restore_does_not_kill_when_secondary_conversation_is_live_elsewhere(self):
        session_id = "123e4567-e89b-42d3-a456-426614174001"
        self.manifest.write_text(
            f"name\tdir\tcmd\targs\nproj\t{self.project_dir}\tcodex\tresume {session_id}\n"
        )
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--force", str(self.manifest)],
            env={
                **self.env,
                "TMUX_WINDOWS_OUTPUT": "@1\tproj",
                "TMUX_OTHER_SESSION": "other",
                "TMUX_OTHER_WINDOWS_OUTPUT": "@9\tforeign",
                "RESTORE_SECONDARY": "1",
            },
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.codex_add_log.exists())
        self.assertFalse(any(cmd[0] == "kill-window" for cmd in self.read_tmux_commands()))

    def test_force_restore_preserves_windows_when_other_panes_cannot_be_listed(self):
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--force", str(self.manifest)],
            env={
                **self.env,
                "TMUX_WINDOWS_OUTPUT": "@1\tproj",
                "TMUX_OTHER_SESSION": "other",
                "TMUX_OTHER_WINDOWS_OUTPUT": "@9\tforeign",
                "FAIL_RESTORE_LIST_PANES": "@9",
                "EXISTING_SESSION_ID": "123e4567-e89b-42d3-a456-426614174001",
            },
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.codex_add_log.exists())
        self.assertFalse(any(cmd[0] == "kill-window" for cmd in self.read_tmux_commands()))
        self.assertIn("Cannot inspect other tmux farms", result.stderr)

    def test_force_restore_preserves_surviving_local_secondary_conversation(self):
        session_id = "123e4567-e89b-42d3-a456-426614174001"
        for provider in ("codex", "claude", "gemini"):
            with self.subTest(provider=provider):
                self.tmux_log.unlink(missing_ok=True)
                self.codex_add_log.unlink(missing_ok=True)
                Path(self.env["TMUX_STATE_FILE"]).unlink(missing_ok=True)
                flag = "resume" if provider == "codex" else "--resume"
                self.manifest.write_text(
                    f"name\tdir\tcmd\targs\nproj\t{self.project_dir}\t{provider}\t{flag} {session_id}\n"
                )
                identity_stub = Path(self.env["CODEX_PANE_IDENTITY_BIN"])
                make_executable(
                    identity_stub,
                    f'#!/usr/bin/env bash\n[ "$2" = @9.1 ] || exit 1\nprintf "{provider}\\t{session_id}\\n"\n',
                )
                result = subprocess.run(
                    [REPO_ROOT / "bin/codex-restore", "--force", str(self.manifest)],
                    env={
                        **self.env,
                        "TMUX_WINDOWS_OUTPUT": "@1\tproj\n@9\trenamed",
                        "RESTORE_SECONDARY": "1",
                    },
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.codex_add_log.exists())
                self.assertFalse(any(cmd[0] == "kill-window" for cmd in self.read_tmux_commands()))

    def test_restore_continues_other_windows_after_one_launch_fails(self):
        self.write_duplicate_manifest()
        add_stub = self.tmpdir / "codex-add"
        add_stub.write_text(
            add_stub.read_text().replace(
                "count=0",
                'if [[ "$CODEX_ARGS" == *019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4 ]]; then exit 1; fi\ncount=0',
            )
        )
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(len(self.codex_add_log.read_text().splitlines()), 2)

    def test_restore_releases_manifest_lock_before_attaching(self):
        tmux_stub = self.tmpdir / "tmux"
        tmux_stub.write_text(
            tmux_stub.read_text().replace(
                'case "$1" in',
                """if [ "$1" = attach ]; then
python3 - <<'PY'
import fcntl, os
with open(os.environ["ASSERT_UNLOCKED_MANIFEST"] + ".lock", "a") as handle:
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
PY
fi
case "$1" in""",
                1,
            )
        )
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", "--attach", str(self.manifest)],
            env={**self.env, "ASSERT_UNLOCKED_MANIFEST": str(self.manifest)},
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_restore_marks_launches_to_avoid_recursive_service_start(self):
        add_stub = self.tmpdir / "codex-add"
        add_stub.write_text(
            add_stub.read_text().replace(
                "set -euo pipefail",
                'set -euo pipefail\n[ "${CODEXFARM_RESTORE_PID:-}" = "$PPID" ]',
                1,
            )
        )
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", str(self.manifest)],
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_restore_preserves_empty_directory_field_without_shifting_command(self):
        session_id = "019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4"
        self.manifest.write_text(f"name\tdir\tcmd\targs\nproj\t\tcodex\tresume {session_id}\n")
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.codex_add_log.read_text().strip(),
            f"proj|codex|-c check_for_update_on_startup=false resume {session_id}|-d {self.tmpdir}",
        )

    def test_restore_keeps_shell_panes_as_shells(self):
        self.manifest.write_text(f"name\tdir\tcmd\targs\nshell\t{self.project_dir}\tbash\t\n")
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", str(self.manifest)],
            env=self.env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.codex_add_log.read_text().strip(), f"shell|bash||-d {self.project_dir}"
        )

    def test_codex_restore_all_registered_restores_each_farm_manifest(self):
        work_manifest = self.tmpdir / "work.tsv"
        work_manifest.write_text(
            "name\tdir\tcmd\targs\n"
            f"proj\t{self.project_dir}\tcodex\tresume 019e1659-3a2f-7a40-95cf-5ac9dd7fe5d4\n",
            encoding="utf-8",
        )
        registry = Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm" / "farms.tsv"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(
            f"session\tmanifest\nwork\t{work_manifest}\n",
            encoding="utf-8",
        )

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-restore", "--all-registered"],
            check=True,
            env=self.env,
        )

        commands = self.read_tmux_commands()
        self.assertIn(
            [
                "new-session",
                "-d",
                "-s",
                "work",
                "-n",
                "home",
                ";",
                "set-option",
                "-w",
                "-t",
                "=work:home",
                "remain-on-exit",
                "off",
            ],
            commands,
        )

    def test_restore_all_registered_forwards_explicit_manifest_repair(self):
        with self.manifest.open("a") as handle:
            handle.write(f"nano\t{self.project_dir}\t\t\n")
        registry = Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm/farms.tsv"
        registry.parent.mkdir(parents=True)
        registry.write_text(f"session\tmanifest\nwork\t{self.manifest}\n")
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--all-registered", "--repair-manifest"],
            env=self.env,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Omitted row 3", result.stderr)
        self.assertEqual(len(self.codex_add_log.read_text().splitlines()), 1)

    def test_registered_restore_checks_missing_manifests_before_any_launch(self):
        registry = Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm/farms.tsv"
        registry.parent.mkdir(parents=True)
        valid = f"work\t{self.manifest}\n"
        missing = f"missing\t{self.tmpdir / 'missing.tsv'}\n"
        for rows in (valid + missing, missing + valid):
            with self.subTest(rows=rows):
                self.tmux_log.unlink(missing_ok=True)
                self.codex_add_log.unlink(missing_ok=True)
                Path(self.env["TMUX_STATE_FILE"]).unlink(missing_ok=True)
                registry.write_text("session\tmanifest\n" + rows)
                original_manifest = self.manifest.read_bytes()
                result = subprocess.run(
                    [REPO_ROOT / "bin/codex-restore", "--all-registered", "--force", "--attach"],
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )

                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("missing.tsv", result.stderr)
                self.assertIn("before launching any farms", result.stderr)
                self.assertFalse(self.tmux_log.exists())
                self.assertFalse(self.codex_add_log.exists())
                self.assertEqual(self.manifest.read_bytes(), original_manifest)
                self.assertEqual(registry.read_text(), "session\tmanifest\n" + rows)

    def test_registered_restore_prechecks_default_manifest_paths(self):
        registry = Path(self.env["XDG_CONFIG_HOME"]) / "codexfarm/farms.tsv"
        registry.parent.mkdir(parents=True)
        registry.write_text(f"session\tmanifest\nwork\t{self.manifest}\nmissing\t\n")
        result = subprocess.run(
            [REPO_ROOT / "bin/codex-restore", "--all-registered"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
        )

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("manifests/missing.tsv", result.stderr)
        self.assertFalse(self.tmux_log.exists())
        self.assertFalse(self.codex_add_log.exists())


class ResumeAndBoardScriptsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="resume-script-test-"))
        self.tmux_log = self.tmpdir / "tmux.log"

        tmux_stub = """#!/usr/bin/env bash
set -euo pipefail
log="${TMUX_LOG}"
echo "$*" >> "$log"
existing=" ${TMUX_EXISTING_SESSIONS:-} "
case "$1" in
  list-sessions)
    exit 0
    ;;
  has-session)
    if [[ "$existing" == *" $3 "* ]]; then
      exit 0
    fi
    exit 1
    ;;
  list-windows)
    if [ "${TMUX_LIST_WINDOWS_WITH_NAMES:-0}" = "1" ]; then
      printf '0\talpha\n1\thome\n2\tbeta\n'
    else
      printf '0\n1\n2\n'
    fi
    exit 0
    ;;
  new-window)
    echo "1"
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
"""
        make_executable(self.tmpdir / "tmux", tmux_stub)

        self.env = os.environ.copy()
        self.env["PATH"] = f"{self.tmpdir}:{self.env.get('PATH', '')}"
        self.env["TMUX_LOG"] = str(self.tmux_log)
        self.env.pop("TMUX", None)

    def read_tmux_commands(self) -> list[list[str]]:
        lines = self.tmux_log.read_text(encoding="utf-8").splitlines()
        return [line.split() for line in lines]

    def test_codex_resume_named_farm_attaches_to_that_session(self):
        env = self.env.copy()
        env["TMUX_EXISTING_SESSIONS"] = "work"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-resume", "work"],
            check=True,
            env=env,
        )

        commands = self.read_tmux_commands()
        self.assertIn(["attach", "-t", "work"], commands)

    def test_codex_resume_named_farm_board_attaches_to_derived_board(self):
        env = self.env.copy()
        env["TMUX_EXISTING_SESSIONS"] = "work work-board"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-resume", "work", "--board"],
            check=True,
            env=env,
        )

        commands = self.read_tmux_commands()
        self.assertIn(["attach", "-t", "work-board"], commands)

    def test_codex_board_named_farm_create_uses_derived_board_name(self):
        subprocess.run(
            [REPO_ROOT / "bin" / "codex-board", "create", "work"],
            check=True,
            env=self.env,
        )

        commands = self.read_tmux_commands()
        self.assertIn(
            [
                "new-session",
                "-d",
                "-s",
                "work-board",
                ";",
                "set-option",
                "-w",
                "-t",
                "=work-board:",
                "remain-on-exit",
                "off",
            ],
            commands,
        )

    def test_codex_board_named_farm_link_uses_named_main_and_board_sessions(self):
        env = self.env.copy()
        env["TMUX_EXISTING_SESSIONS"] = "work work-board"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-board", "link", "work"],
            check=True,
            env=env,
        )

        commands = self.read_tmux_commands()
        self.assertIn(
            ["list-windows", "-t", "work", "-F", "#{window_index}", "#{window_name}"],
            commands,
        )
        self.assertIn(["link-window", "-s", "work:1", "-t", "work-board"], commands)

    def test_codex_resume_rejects_extra_session_arguments(self):
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-resume", "work", "other"],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("Unexpected argument: other", result.stderr)

    def test_codex_resume_rejects_duplicate_session_arguments(self):
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-resume", "--session", "work", "other"],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("Session specified multiple times", result.stderr)

    def test_codex_board_rejects_extra_session_arguments(self):
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-board", "link", "work", "other"],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("Unexpected argument: other", result.stderr)

    def test_codex_board_link_skips_home_window_by_name(self):
        env = self.env.copy()
        env["TMUX_EXISTING_SESSIONS"] = "work work-board"
        env["TMUX_LIST_WINDOWS_WITH_NAMES"] = "1"

        subprocess.run(
            [REPO_ROOT / "bin" / "codex-board", "link", "work"],
            check=True,
            env=env,
        )

        commands = self.read_tmux_commands()
        self.assertIn(
            ["list-windows", "-t", "work", "-F", "#{window_index}", "#{window_name}"],
            commands,
        )
        self.assertIn(["link-window", "-s", "work:0", "-t", "work-board"], commands)
        self.assertNotIn(["link-window", "-s", "work:1", "-t", "work-board"], commands)
        self.assertIn(["link-window", "-s", "work:2", "-t", "work-board"], commands)


class StatusAndWatchScriptsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="status-script-test-"))
        self.tmux_log = self.tmpdir / "tmux.log"
        tmux_stub = """#!/usr/bin/env bash
set -euo pipefail
log="${TMUX_LOG}"
echo "$*" >> "$log"
case "$1" in
  list-sessions)
    printf 'work: 1 windows (created Mon May 18 10:00:00 2026)\\n'
    exit 0
    ;;
  has-session)
    case "$3" in
      work|work-board) exit 0 ;;
      *) exit 1 ;;
    esac
    ;;
  *)
    exit 0
    ;;
esac
"""
        make_executable(self.tmpdir / "tmux", tmux_stub)
        self.env = os.environ.copy()
        self.env["PATH"] = f"{self.tmpdir}:{self.env.get('PATH', '')}"
        self.env["TMUX_LOG"] = str(self.tmux_log)
        self.env["XDG_STATE_HOME"] = str(self.tmpdir / "state")
        self.env["HOME"] = str(self.tmpdir)

    def read_tmux_commands(self) -> list[list[str]]:
        lines = self.tmux_log.read_text(encoding="utf-8").splitlines()
        return [line.split() for line in lines]

    def test_codex_status_named_session_uses_derived_board(self):
        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-status", "--session", "work", "sessions"],
            check=True,
            env=self.env,
            text=True,
            capture_output=True,
        )

        self.assertIn("Main Codex session 'work' is running", result.stdout)
        self.assertIn("Board session 'work-board' is running", result.stdout)
        commands = self.read_tmux_commands()
        self.assertIn(["has-session", "-t", "work-board"], commands)

    def test_codex_watch_honors_state_basename_for_help(self):
        env = self.env.copy()
        env["CODEX_STATE_BASENAME"] = "workstate"
        logdir = Path(env["XDG_STATE_HOME"]) / "workstate" / "logs"
        logdir.mkdir(parents=True)
        (logdir / "one.log").write_text("hello\n", encoding="utf-8")

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-watch", "--help"],
            check=True,
            env=env,
            text=True,
            capture_output=True,
        )

        self.assertIn(f"Watches log files in {logdir}", result.stdout)

    def test_codex_status_reports_missing_tmux(self):
        env = self.env.copy()
        sparse_path = self.tmpdir / "sparse-path"
        sparse_path.mkdir()
        for command in ["bash", "basename"]:
            system_path = shutil.which(command)
            if not system_path:
                raise RuntimeError(f"Missing required test command: {command}")
            (sparse_path / command).symlink_to(system_path)
        env["PATH"] = str(sparse_path)

        result = subprocess.run(
            [REPO_ROOT / "bin" / "codex-status", "sessions"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 127)
        self.assertIn("tmux not found", result.stderr)


if __name__ == "__main__":
    unittest.main()
