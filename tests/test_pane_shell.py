import os
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from codex_looper.hybrid import tmux_split_window_command

ROOT = Path(__file__).resolve().parents[1]
SESSION_ID = "123e4567-e89b-42d3-a456-426614174001"


@unittest.skipUnless(shutil.which("tmux"), "tmux is required")
class PaneShellTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="pane-shell-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.project = self.home / "project with spaces"
        self.project.mkdir()
        (self.home / ".bashrc").write_text("PS1='project-shell$ '\n")
        self.env = {
            "PATH": f"{self.home}:{ROOT}/bin:{os.environ['PATH']}",
            "HOME": str(self.home),
            # Bash can flush history after tmux acknowledges kill-server.
            "HISTFILE": os.devnull,
            "SHELL": "/bin/bash",
            "TERM": "xterm",
            "CODEX_HOME": str(self.home / ".codex"),
            "CODEX_AUTOSERVICE_CHOICE": "no",
            "CODEX_ANNOTATOR_AUTOSTART": "0",
            "CODEX_TIPS_PROMPT": "0",
            "CODEXFARM_HISTORY_BACKEND": "legacy",
        }
        command = shlex.join([shutil.which("tmux"), "-S", str(self.home / "s"), "-f", "/dev/null"])
        self.write_executable("tmux", "#!/bin/sh\nexec " + command + ' "$@"\n')
        self.tmux("new-session", "-d", "-s", "anchor")
        self.addCleanup(self.tmux, "kill-server")
        self.tmux("set-option", "-gw", "remain-on-exit", "on")

    def write_executable(self, name, content):
        path = self.home / name
        path.write_text(content)
        path.chmod(0o700)

    def run_in_home(self, *argv, check=True, extra_env=None):
        return subprocess.run(
            argv,
            env={**self.env, **(extra_env or {})},
            cwd=self.project,
            text=True,
            capture_output=True,
            timeout=12,
            check=check,
        )

    def tmux(self, *args):
        return self.run_in_home("tmux", *args).stdout.strip()

    def launch(self, *args, **env):
        self.run_in_home(str(ROOT / "bin/codex-add"), "-d", ".", *args, extra_env=env)
        return self.tmux("display-message", "-p", "-t", "codexfarm:", "#{pane_id}")

    def wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            self.assertLess(time.monotonic(), deadline, "timed out waiting for pane")
            time.sleep(0.03)

    def screen(self, pane):
        return self.tmux("capture-pane", "-p", "-t", pane, "-S", "-100")

    def exit_pane(self, pane):
        self.tmux("send-keys", "-t", pane, "exit", "Enter")
        self.wait_for(
            lambda: pane not in self.tmux("list-panes", "-a", "-F", "#{pane_id}").splitlines()
        )

    def test_clean_exit_and_failure_return_to_working_shell(self):
        self.write_executable(
            "codex",
            """#!/bin/sh
[ "$1" != --help ] || exit 0
printf '%s\\n' "$1" >> "$HOME/received"
printf 'Last line from provider\\n'
exit "$2"
""",
        )
        literal = "literal $HOME; `false`"
        for status in (0, 7):
            with self.subTest(status=status):
                pane = self.launch("--", literal, str(status))
                self.wait_for(lambda pane=pane: "project-shell$" in self.screen(pane))
                screen = self.screen(pane)
                self.assertIn("Last line from provider", screen)
                self.assertIn(f"exited with status {status}", screen)
                self.assertNotIn("Pane is dead", screen)
                self.assertEqual(
                    self.tmux(
                        "display-message", "-p", "-t", pane, "#{pane_dead} #{remain-on-exit}"
                    ),
                    "0 off",
                )
                self.tmux("send-keys", "-t", pane, "pwd > where-shell-ran", "Enter")
                path = self.project / "where-shell-ran"
                self.wait_for(lambda path=path: path.exists() and path.stat().st_size > 0)
                self.assertEqual(path.read_text().strip(), str(self.project))
                path.unlink()
                self.exit_pane(pane)
        self.assertEqual((self.home / "received").read_text().splitlines(), [literal, literal])

    def test_interrupt_returns_to_shell_and_history_is_only_used_for_save(self):
        self.write_executable(
            "codex",
            f"""#!/bin/sh
[ "$1" != --help ] || exit 0
tmux set-option -p -t "$TMUX_PANE" @codexfarm_session_id {SESSION_ID}
echo PROVIDER_RUNNING
exec sleep 30
""",
        )
        pane = self.launch()
        self.wait_for(lambda: "PROVIDER_RUNNING" in self.screen(pane))
        self.tmux("send-keys", "-t", pane, "C-c")
        self.wait_for(lambda pane=pane: "project-shell$" in self.screen(pane))
        self.assertIn("exited with status 130", self.screen(pane))
        for option in ("--inspect-provider", "--inspect-pane"):
            inspected = self.run_in_home("codex-save", option, pane, check=False)
            self.assertEqual((inspected.returncode, inspected.stdout), (1, ""))
        manifest = self.home / "manifest.tsv"
        self.run_in_home("codex-save", str(manifest))
        _, directory, command, args = manifest.read_text().splitlines()[1].split("\t")
        self.assertEqual(
            (Path(directory), command, args), (self.project, "codex", f"resume {SESSION_ID}")
        )
        self.write_executable("claude", "#!/bin/sh\necho NEW_PROVIDER\nread -r reply\n")
        self.tmux("send-keys", "-t", pane, "claude", "Enter")
        self.wait_for(lambda: "NEW_PROVIDER" in self.screen(pane))
        self.assertEqual(
            self.run_in_home("codex-save", "--inspect-provider", pane).stdout.strip(), "claude"
        )
        self.assertNotIn(
            SESSION_ID, self.run_in_home("codex-save", "--inspect-pane", pane, check=False).stdout
        )
        self.tmux("send-keys", "-t", pane, "Enter")
        self.wait_for(
            lambda: self.tmux("display-message", "-p", "-t", pane, "#{pane_current_command}")
            == "bash"
        )
        self.exit_pane(pane)

    def test_protected_command_executes_once_and_closes_its_job_before_bash(self):
        for manager in ("systemctl", "systemd-run"):
            self.write_executable(manager, "#!/bin/sh\nexit 1\n")
        self.write_executable("claude", '#!/bin/sh\nprintf "%s\\n" "$@" >> "$HOME/argv"\n')
        literal = "literal $value; `false`"
        pane = self.launch(
            "--",
            literal,
            CODEX_CMD="claude",
            CODEXFARM_RESOURCE_PROTECTION="1",
            CODEX_ARGS='"$(printf x >> "$HOME/fragment"; printf configured)"',
        )
        self.wait_for(lambda pane=pane: "project-shell$" in self.screen(pane))
        self.assertEqual((self.home / "argv").read_text().splitlines(), ["configured", literal])
        self.assertEqual((self.home / "fragment").read_text(), "x")
        manifest = self.home / "manifest.tsv"
        self.run_in_home("codex-save", str(manifest))
        self.assertIn("\t/bin/bash\t", manifest.read_text())

    def test_close_preference_and_explicit_shell_override_inherited_retention(self):
        self.write_executable("codex", '#!/bin/sh\n[ "$1" != --help ] || exit 0\nread -r reply\n')
        for env in ({"CODEX_REMAIN_ON_EXIT": "0"}, {"CODEX_CMD": "/bin/bash"}):
            with self.subTest(env=env):
                pane = self.launch(**env)
                self.assertEqual(
                    self.tmux("display-message", "-p", "-t", pane, "#{remain-on-exit}"), "off"
                )
                self.exit_pane(pane)

    def test_hybrid_child_closes_without_leaving_an_input_target(self):
        command = tmux_split_window_command(
            ["/bin/sh", "-c", "exit 7"], cwd=self.project, env={}, inherited_env={}
        )
        pane = self.run_in_home(*command).stdout.strip()
        self.wait_for(
            lambda: pane not in self.tmux("list-panes", "-a", "-F", "#{pane_id}").splitlines()
        )
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", "anchor:", "#{remain-on-exit}"), "on"
        )

    def test_exact_locked_resume_retries_once_beside_the_live_shell(self):
        self.write_executable(
            "codex",
            f"""#!/bin/sh
[ "$1" != --help ] || exit 0
if [ ! -e "$HOME/attempted" ]; then
  touch "$HOME/attempted"
  tmux set-option -p -t "$TMUX_PANE" @codexfarm_session_id {SESSION_ID}
  echo 'ERROR: failed to initialize sqlite local db at state.sqlite: database is locked'
  exit 1
fi
pwd >> "$HOME/retries"
read -r reply
""",
        )
        pane = self.launch("--", "resume", SESSION_ID)
        self.wait_for(lambda pane=pane: "project-shell$" in self.screen(pane))
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", pane, "#{@codexfarm_startup_retry}"),
            SESSION_ID,
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [
                pool.submit(
                    self.run_in_home, str(ROOT / "bin/codex-recover-startup.py"), "codexfarm"
                )
                for _ in range(2)
            ]
            results = [call.result() for call in calls]
        self.assertEqual(sum("Retried Codex pane" in result.stderr for result in results), 1)
        retries = self.home / "retries"
        self.wait_for(lambda: retries.exists() and retries.read_text().strip())
        self.assertEqual(
            [Path(line) for line in retries.read_text().splitlines()],
            [self.project],
        )
        self.assertEqual(
            self.tmux("display-message", "-p", "-t", pane, "#{pane_current_command}"), "bash"
        )
