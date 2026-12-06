"""Запуск интерпретатора правил с изоляцией от данных и сети воркера."""

import os
import shutil
import signal
import socket
import subprocess
import sys
import sysconfig
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from .settings import data_root


_PYTHON_HOME = Path("/runtime")
_SYSTEM_LIBRARIES = ("/lib", "/lib64", "/usr/lib", "/usr/lib64")
_STOP_TIMEOUT = 2
_CONNECT_TIMEOUT = 5
_ENVIRONMENT = {"PATH": os.defpath, "LANG": "C.UTF-8"}
_NAMESPACES = (
    "--unshare-all",
    "--disable-userns",
    "--die-with-parent",
    "--cap-drop",
    "ALL",
    "--new-session",
    "--clearenv",
    "--proc",
    "/proc",
    "--dev",
    "/dev",
    "--tmpfs",
    "/tmp",
)
_Mount = tuple[Path, Path]


@dataclass(frozen=True)
class SandboxStreams:
    stdin: BinaryIO
    stdout: BinaryIO


def _library_mounts() -> list[_Mount]:
    paths = [Path(path) for path in _SYSTEM_LIBRARIES]
    mounts = [(path, path) for path in paths if path.is_dir()]
    libdir = sysconfig.get_config_var("LIBDIR")
    if isinstance(libdir, str):
        names = {sysconfig.get_config_var(name) for name in ("LDLIBRARY", "INSTSONAME")}
        for name in sorted(name for name in names if isinstance(name, str) and name.startswith("libpython")):
            path = Path(libdir) / name
            if path.is_file():
                mounts.append((path, _PYTHON_HOME / "lib" / path.name))
    return mounts


def _dependency_mounts() -> list[_Mount]:
    paths = dict.fromkeys(Path(sysconfig.get_path(name)).resolve() for name in ("purelib", "platlib"))
    return [(path, Path("/deps") / str(index)) for index, path in enumerate(paths) if path.is_dir()]


def _python_command(python: Path, dependencies: list[_Mount]) -> list[str]:
    environment = {
        "HOME": "/tmp",
        "LANG": "C.UTF-8",
        "PATH": str(python.parent),
        "PYTHONHOME": str(_PYTHON_HOME),
        "PYTHONPATH": ":".join(("/app", *(str(target) for _, target in dependencies))),
        "LD_LIBRARY_PATH": str(_PYTHON_HOME / "lib"),
    }
    command = ["--chdir", "/tmp"]
    for key, value in environment.items():
        command.extend(("--setenv", key, value))
    command.extend(("--", str(python), "-B", "-P", "-S", "-u", "-m", "manytask.antiplag.sandbox_runtime"))
    return command


def _bubblewrap_command(bwrap: str) -> list[str]:
    base_python = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
    stdlib = Path(sysconfig.get_path("stdlib")).resolve()
    if not base_python.is_file() or not stdlib.is_dir():
        raise RuntimeError("Для Bubblewrap не найден системный Python или его стандартная библиотека")

    python = _PYTHON_HOME / "bin/python"
    python_lib = _PYTHON_HOME / sys.platlibdir / stdlib.name
    package = Path(__file__).resolve().parent
    dependencies = _dependency_mounts()
    mounts = [
        *_library_mounts(),
        (base_python, python),
        (stdlib, python_lib),
        (package, Path("/app/manytask/antiplag")),
        *dependencies,
    ]
    state = data_root().resolve()
    if any(state.is_relative_to(source.resolve()) for source, _ in mounts):
        raise RuntimeError("Каталог данных антиплагиата пересекается с каталогами Python-песочницы")

    command = [bwrap, *_NAMESPACES]
    for source, target in mounts:
        command.extend(("--ro-bind", str(source), str(target)))
    for directory in ("site-packages", "dist-packages"):
        if (stdlib / directory).is_dir():
            empty_site = str(python_lib / directory)
            command.extend(("--tmpfs", empty_site, "--remount-ro", empty_site))
    command.extend(("--remount-ro", "/"))
    command.extend(_python_command(python, dependencies))
    return command


def _sandbox_command() -> list[str]:
    bwrap = shutil.which("bwrap", path=os.defpath) if sys.platform == "linux" else None
    if bwrap is None:
        raise RuntimeError("Для Python-скриптов нужен сервис antiplag-sandbox или Linux с Bubblewrap")
    if os.getuid() == 0:
        raise RuntimeError("Запускайте воркер с Bubblewrap от непривилегированного пользователя")
    return _bubblewrap_command(bwrap)


def _stop(process: subprocess.Popen[bytes]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if process.poll() is not None:
            return
        with suppress(ProcessLookupError):
            os.killpg(process.pid, sig)
        try:
            process.wait(timeout=_STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            continue
        return
    raise RuntimeError("Процесс Python-песочницы не завершился после остановки")


def _connect(path: str) -> socket.socket:
    if not Path(path).is_absolute():
        raise RuntimeError("ANTIPLAG_SANDBOX_SOCKET должен содержать абсолютный путь к Unix-сокету")
    deadline = time.monotonic() + _CONNECT_TIMEOUT
    while True:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(max(0.01, deadline - time.monotonic()))
            connection.connect(path)
            connection.settimeout(None)
            return connection
        except (FileNotFoundError, ConnectionRefusedError, BlockingIOError, TimeoutError):
            connection.close()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Контейнер Python-песочницы не готов принимать соединения") from None
            time.sleep(min(0.1, remaining))
        except OSError:
            connection.close()
            raise RuntimeError("Не удалось подключиться к контейнеру Python-песочницы") from None


@contextmanager
def _sandbox_socket(path: str) -> Iterator[SandboxStreams]:
    with _connect(path) as connection:
        stdin = connection.makefile("wb")
        stdout = connection.makefile("rb")
        try:
            yield SandboxStreams(stdin, stdout)
        finally:
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            for stream in (stdin, stdout):
                with suppress(OSError):
                    stream.close()


@contextmanager
def sandbox_process() -> Iterator[subprocess.Popen[bytes] | SandboxStreams]:
    """Открыть двоичные каналы одного изолированного запуска и завершить его при выходе."""
    path = os.environ.get("ANTIPLAG_SANDBOX_SOCKET")
    if path is not None:
        with _sandbox_socket(path) as streams:
            yield streams
        return
    command = _sandbox_command()
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env=_ENVIRONMENT,
            close_fds=True,
            start_new_session=True,
        )
    except OSError:
        raise RuntimeError("Не удалось запустить Python-песочницу") from None
    try:
        yield process
    finally:
        try:
            _stop(process)
        finally:
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    with suppress(OSError):
                        stream.close()
