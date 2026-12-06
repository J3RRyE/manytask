"""Подключение воркера к интерпретатору в изолированном контейнере."""

import logging
import os
import resource
import select
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


SOCKET_PATH = Path("/run/antiplag-sandbox/runtime.sock")
MAX_WALL_TIME = 4 * 60 * 60
_MIB = 1024 * 1024
_RUNTIME_UID = 65534
_RUNTIME_ENV = {"HOME": "/tmp", "LANG": "C.UTF-8", "PATH": os.defpath, "PYTHONPATH": "/app", "PYTHONNOUSERSITE": "1"}
logger = logging.getLogger(__name__)


def _limit_runtime() -> None:
    limits = (
        (resource.RLIMIT_AS, 768 * _MIB),
        (resource.RLIMIT_CPU, MAX_WALL_TIME),
        (resource.RLIMIT_FSIZE, 32 * _MIB),
        (resource.RLIMIT_NOFILE, 64),
        (resource.RLIMIT_CORE, 0),
    )
    for kind, value in limits:
        resource.setrlimit(kind, (value, value))


def _wait_for_runtime(runtime: subprocess.Popen[bytes], connection: socket.socket) -> None:
    watcher = select.poll()
    peer_closed: int = getattr(select, "POLLRDHUP")
    closed = peer_closed | select.POLLHUP | select.POLLERR | select.POLLNVAL
    watcher.register(connection, closed)
    deadline = time.monotonic() + MAX_WALL_TIME
    while runtime.poll() is None and (remaining := deadline - time.monotonic()) > 0:
        if watcher.poll(min(250, max(1, int(remaining * 1000)))):
            break


def _execute(connection: socket.socket) -> None:
    # Сервер однопоточный. preexec_fn выставляет лимиты до старта интерпретатора.
    descriptor = connection.fileno()
    runtime = subprocess.Popen(
        [sys.executable, "-B", "-P", "-u", "-m", "manytask.antiplag.sandbox_runtime"],
        stdin=descriptor,
        stdout=descriptor,
        stderr=subprocess.DEVNULL,
        cwd="/tmp",
        env=_RUNTIME_ENV,
        user=_RUNTIME_UID,
        group=_RUNTIME_UID,
        extra_groups=(),
        preexec_fn=_limit_runtime,
        close_fds=True,
    )
    try:
        _wait_for_runtime(runtime, connection)
    finally:
        if runtime.poll() is None:
            runtime.kill()
        runtime.wait(timeout=2)


def serve(path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    path.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        mask = os.umask(0o177)
        try:
            listener.bind(str(path))
        finally:
            os.umask(mask)
        listener.listen(1)
        try:
            while True:
                connection, _ = listener.accept()
                with connection:
                    try:
                        _execute(connection)
                    except (OSError, subprocess.SubprocessError) as error:
                        if isinstance(error, subprocess.TimeoutExpired):
                            raise
                        logger.error("Не удалось запустить интерпретатор антиплагиата")
        finally:
            path.unlink(missing_ok=True)


def _stop(_signum: int, _frame: Any) -> None:
    raise SystemExit(0)


def main() -> None:
    if not (os.statvfs("/").f_flag & os.ST_RDONLY) or any(name != "lo" for _, name in socket.if_nameindex()):
        raise SystemExit("Сервер Python-песочницы требует контейнер с read-only корнем и отключённой сетью")
    signal.signal(signal.SIGTERM, _stop)
    serve(SOCKET_PATH)


if __name__ == "__main__":
    main()
