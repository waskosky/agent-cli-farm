#!/usr/bin/env python3
"""Retry exact Codex resumes that failed during SQLite initialization."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z")
PREFIX = "tmux set-window-option -q remain-on-exit on >/dev/null 2>&1 || true; exec "
PANE_SHELL = Path(__file__).resolve().with_name("codex-pane-shell")
JOB_RUNNER = PANE_SHELL.with_name("codex-job")


def tmux(*args: str) -> str:
    return subprocess.check_output(["tmux", *args], text=True, stderr=subprocess.DEVNULL).strip()


def exact_resume_options(command: str, session_id: str) -> list[str] | None:
    """Accept only our known launch grammar; never execute captured shell text."""
    if not UUID.fullmatch(session_id):
        return None
    # tmux quotes pane_start_command when it contains spaces.
    if command.startswith('"') and command.endswith('"'):
        command = command[1:-1]
    if command.startswith(PREFIX):
        command = command[len(PREFIX) :]
    elif command.startswith("exec "):
        command = command[5:]
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    return exact_argv_options(args, session_id)


def exact_argv_options(args: list[str], session_id: str) -> list[str] | None:
    if not UUID.fullmatch(session_id) or not args or Path(args[0]).name != "codex":
        return None
    args = args[1:]
    if args.count("--no-daemon") > 1:
        return None
    options = ["--no-daemon"] if "--no-daemon" in args else []
    args = [arg for arg in args if arg != "--no-daemon"]
    if args[:2] == ["-c", "check_for_update_on_startup=false"]:
        args = args[2:]
    return options if args == ["resume", session_id] else None


def exact_resume(command: str, session_id: str) -> bool:
    return exact_resume_options(command, session_id) is not None


def sqlite_startup_failure(output: str) -> bool:
    # Narrow panes wrap words, including "sqlite" and "locked".
    compact = re.sub(r"\s+", "", output).lower()
    fatal = compact.rsplit("error:", 1)[-1] if "error:" in compact else ""
    fatal = re.sub(r"paneisdead\(status[^)]*\)$", "", fatal)
    return fatal.startswith("failedtoinitializesqlitelocaldbat") and fatal.endswith(
        "databaseislocked"
    )


def record_shell_failure(args: list[str]) -> None:
    """While the launcher still owns the terminal, record only a verified startup lock."""
    pane = os.environ.get("TMUX_PANE", "")
    if not args or not re.fullmatch(r"%\d+", pane):
        return
    protected = (
        args[1:5] == ["run", "--role", "agent", "--"] and Path(args[0]).resolve() == JOB_RUNNER
    )
    if protected:
        args = args[5:]
    if not args:
        return
    session_id = args[-1]
    options = exact_argv_options(args, session_id)
    if options is not None and sqlite_startup_failure(
        tmux("capture-pane", "-p", "-t", pane, "-S", "-100")
    ):
        receipt = " ".join([*options, session_id])
        tmux(
            "set-option",
            "-p",
            "-t",
            pane,
            "@codexfarm_startup_retry",
            ("agent " if protected else "") + receipt,
        )


def retry_beside_shell(
    pane: str, shell_pid: str, session_id: str, receipt: str, argv: list[str]
) -> bool:
    # Recheck and consume in the same tmux command queue. Two attaching clients
    # cannot both claim this failure. The operator's live shell keeps its PTY.
    observed = (
        "#{pane_pid}|#{@codexfarm_shell_pid}|#{pane_current_command}|"
        "#{@codexfarm_session_pid}|#{@codexfarm_session_id}|#{@codexfarm_startup_retry}"
    )
    expected = f"{shell_pid}|{shell_pid}|bash||{session_id}|{receipt}"
    split = [
        "split-window",
        "-d",
        "-t",
        pane,
        "-c",
        "#{pane_start_path}",
        "-e",
        "CODEXFARM_MANAGED=1",
        "-e",
        "CODEXFARM_PROVIDER=codex",
        *argv,
    ]
    action = (
        shlex.join(split)
        + " ; "
        + shlex.join(["set-option", "-pu", "-t", pane, "@codexfarm_startup_retry"])
        + " ; display-message -p retried"
    )
    return (
        tmux("if-shell", "-F", "-t", pane, "#{==:" + observed + "," + expected + "}", action)
        == "retried"
    )


def recover(session: str) -> int:
    executable = shutil.which("codex")
    if not executable:
        return 0
    helper = Path(__file__).with_name("codex-session-meta.py")
    if not helper.is_file():
        return 0
    failures = 0
    # A board may link farm windows; unique pane IDs avoid repeated retries.
    for pane in dict.fromkeys(
        tmux("list-panes", "-s", "-t", "=" + session, "-F", "#{pane_id}").splitlines()
    ):
        try:

            def field(fmt: str, pane: str = pane) -> str:
                return tmux("display-message", "-p", "-t", pane, fmt)

            # Some tmux versions leave the exit status unset after EOF. The
            # exact fatal startup message is still required before retrying.
            state = field("#{pane_dead}:#{pane_dead_status}")
            shell_pid = ""
            receipt = ""
            if state == "0:":
                receipt = field("#{@codexfarm_startup_retry}")
                if not receipt:
                    continue
                shell_pid = field("#{@codexfarm_shell_pid}")
                if (
                    not shell_pid.isdecimal()
                    or field("#{pane_pid}") != shell_pid
                    or field("#{pane_current_command}") != "bash"
                    or field("#{@codexfarm_session_pid}")
                ):
                    continue
            elif state not in {"1:1", "1:"} or field("#{pane_dead_signal}"):
                continue
            if field("#{@codexfarm_provider}") != "codex" or not field("#{@codexfarm_name}"):
                continue
            session_id = field("#{@codexfarm_session_id}")
            if shell_pid:
                resume = receipt.removeprefix("agent ")
                options = ["--no-daemon"] if resume.startswith("--no-daemon ") else []
                if not UUID.fullmatch(session_id) or resume != " ".join([*options, session_id]):
                    continue
            else:
                command = field("#{pane_start_command}")
                options = exact_resume_options(command, session_id)
                if options is None or not sqlite_startup_failure(
                    tmux("capture-pane", "-p", "-t", pane, "-S", "-100")
                ):
                    continue
            writable = subprocess.run(
                [sys.executable, str(helper), "wait-writable", session_id, "2"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if writable.returncode:
                print(
                    f"Leaving {pane} unchanged: its conversation still has an active writer.",
                    file=sys.stderr,
                )
                failures += 1
                continue
            runtime = Path(__file__).with_name("codex-pin-runtime.py")
            if runtime.is_file() and Path(executable).resolve().name == "codex.js":
                executable = subprocess.check_output(
                    [sys.executable, str(runtime), executable], text=True
                ).rstrip("\n")
            launch = [
                executable,
                *options,
                "-c",
                "check_for_update_on_startup=false",
                "resume",
                session_id,
            ]
            if receipt.startswith("agent ") or (
                JOB_RUNNER.is_file()
                and subprocess.run(
                    [str(JOB_RUNNER), "_agent-enabled"], stdout=subprocess.DEVNULL
                ).returncode
                == 0
            ):
                launch = [str(JOB_RUNNER), "run", "--role", "agent", "--", *launch]
            launch.insert(0, str(PANE_SHELL))
            if shell_pid:
                if not retry_beside_shell(pane, shell_pid, session_id, receipt, launch):
                    continue
            else:
                # No -k: tmux refuses to replace a pane that became live.
                if (
                    field("#{pane_dead}:#{pane_dead_status}") not in {"1:1", "1:"}
                    or field("#{pane_dead_signal}")
                    or field("#{pane_start_command}") != command
                ):
                    continue
                tmux("respawn-pane", "-t", pane, *launch)
            print(
                f"Retried Codex pane {pane} after a SQLite startup lock (exact saved conversation).",
                file=sys.stderr,
            )
        except (OSError, subprocess.CalledProcessError):
            print(
                f"Could not recover pane {pane}; leaving it available for inspection.",
                file=sys.stderr,
            )
            failures += 1
    return int(bool(failures))


def main() -> int:
    if sys.argv[1:2] == ["--record-shell-failure"]:
        try:
            record_shell_failure(sys.argv[2:])
        except (OSError, subprocess.CalledProcessError):
            return 1
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session")
    args = parser.parse_args()
    try:
        return recover(args.session)
    except (OSError, subprocess.CalledProcessError):
        print("Unable to inspect startup failures; attaching without recovery.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
