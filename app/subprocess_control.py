from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Mapping, Sequence


class ProcessTimeoutError(TimeoutError):
    """A subprocess exceeded its wall-clock deadline and was terminated."""

    def __init__(
        self,
        *,
        command: Sequence[str],
        timeout_seconds: float,
        stdout: str,
        stderr: str,
    ) -> None:
        super().__init__(
            f"subprocess exceeded wall-clock timeout: {timeout_seconds:.3f}s"
        )
        self.command = tuple(command)
        self.timeout_seconds = timeout_seconds
        self.stdout = stdout
        self.stderr = stderr


def _terminate_process_group(
    process: subprocess.Popen[str],
    *,
    grace_seconds: float = 2.0,
) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=grace_seconds)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    process.wait()


def run_with_wall_timeout(
    command: Sequence[str],
    *,
    timeout_seconds: float,
    timeout_extension: Callable[[], float | None] | None = None,
    cwd: Path | str | None = None,
    input_text: str | None = None,
    encoding: str = "utf-8",
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one isolated process group with a true wall-clock timeout.

    ``subprocess.run(timeout=...)`` relies on a monotonic clock. On macOS that
    clock can pause while the machine sleeps, so a task may remain alive for
    hours after its operational deadline. This helper also checks epoch time
    and owns a new process group so all descendants are removed on expiry.
    """

    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    command_list = [str(part) for part in command]
    started_at = time.time()
    effective_timeout_seconds = timeout_seconds
    deadline_at = started_at + effective_timeout_seconds
    process = subprocess.Popen(
        command_list,
        cwd=cwd,
        stdin=subprocess.PIPE if input_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding=encoding,
        env=dict(env) if env is not None else None,
        start_new_session=True,
    )
    previous_sigterm: signal.Handlers | None = None
    handler_installed = threading.current_thread() is threading.main_thread()

    def terminate_owned_group(signum: int, _frame: object) -> None:
        _terminate_process_group(process)
        raise SystemExit(128 + signum)

    if handler_installed:
        previous_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, terminate_owned_group)
    try:
        input_pending = input_text
        while True:
            if timeout_extension is not None:
                proposed_timeout = timeout_extension()
                if (
                    proposed_timeout is not None
                    and proposed_timeout > effective_timeout_seconds
                ):
                    effective_timeout_seconds = proposed_timeout
                    deadline_at = started_at + effective_timeout_seconds
            remaining = deadline_at - time.time()
            if remaining <= 0:
                _terminate_process_group(process)
                stdout, stderr = process.communicate()
                raise ProcessTimeoutError(
                    command=command_list,
                    timeout_seconds=effective_timeout_seconds,
                    stdout=stdout or "",
                    stderr=stderr or "",
                )
            try:
                stdout, stderr = process.communicate(
                    input=input_pending,
                    timeout=min(remaining, 5.0),
                )
                return subprocess.CompletedProcess(
                    command_list,
                    process.returncode,
                    stdout or "",
                    stderr or "",
                )
            except subprocess.TimeoutExpired:
                input_pending = None
    finally:
        if process.poll() is None:
            _terminate_process_group(process)
        if handler_installed and previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)
