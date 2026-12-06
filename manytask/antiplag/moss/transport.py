"""Транспорт Stanford MOSS и чтение таблицы результатов."""

import json
import re
import socket
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import requests

from ..presets.moss import MossResult
from .report import BITMAP, MATCH_PAGE, ReportCopyError, save_report


HOST = "moss.stanford.edu"
PORT = 7690
ALIAS = re.compile(r"submission_(\d+)\s*\((\d+)%\)")
RESULT_PATH = re.compile(r"/results/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:/|\.html)?")
LANGUAGES = frozenset(
    "c cc java ml pascal ada lisp scheme haskell fortran ascii vhdl perl matlab python mips "
    "prolog spice vb csharp modula2 a8086 javascript plsql".split()
)


@dataclass(frozen=True)
class MossOptions:
    language: str = "cc"
    ignore_limit: int = 1_000_000
    identities: dict[int, dict[str, str]] = field(default_factory=dict, repr=False)


class MossUnavailable(ValueError):
    """Провайдер не смог обработать запрос."""


class ReportParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.matches: dict[tuple[int, int], MossResult] = {}
        self.cells: list[list[str]] = []
        self.table_seen = False
        self.detail: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self.table_seen = True
        elif tag == "tr":
            self.finish_row()
        elif tag == "td":
            self.cells.append([])
        elif tag == "a" and self.detail is None:
            href = dict(attrs).get("href") or ""
            candidate = urlsplit(href).path.rsplit("/", 1)[-1]
            if MATCH_PAGE.fullmatch(candidate):
                self.detail = candidate

    def handle_endtag(self, tag: str) -> None:
        if tag in ("tr", "table"):
            self.finish_row()

    def handle_data(self, data: str) -> None:
        if self.cells:
            self.cells[-1].append(data)

    def finish_row(self) -> None:
        columns = ["".join(cell).strip() for cell in self.cells]
        self.cells.clear()
        detail, self.detail = self.detail, None
        if len(columns) < 3 or not columns[2].isdecimal():
            return
        left, right = ALIAS.search(columns[0]), ALIAS.search(columns[1])
        if left and right:
            self.matches[int(left[1]), int(right[1])] = MossResult(
                int(left[2]),
                int(right[2]),
                int(columns[2]),
                detail=detail,
            )


def report_address(url: str) -> str:
    try:
        address = urlsplit(url)
    except ValueError:
        raise MossUnavailable("MOSS не вернул адрес отчёта") from None
    if (
        address.scheme not in ("http", "https")
        or address.netloc != HOST
        or not RESULT_PATH.fullmatch(address.path)
        or address.query
        or address.fragment
    ):
        raise MossUnavailable("MOSS не вернул адрес отчёта")
    if not address.path.endswith(("/", ".html")):
        return address._replace(path=address.path + "/").geturl()
    return url


def fetch_resource(url: str, limit: int) -> tuple[bytes, str]:
    try:
        with requests.get(url, timeout=15, allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                raise MossUnavailable("Отчёт MOSS недоступен")
            data = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                data.extend(chunk)
                if len(data) > limit:
                    raise MossUnavailable("Ресурс отчёта MOSS слишком велик")
            return bytes(data), response.encoding or "utf-8"
    except requests.RequestException:
        raise MossUnavailable("Отчёт MOSS недоступен") from None


def fetch_report(url: str) -> str:
    data, encoding = fetch_resource(report_address(url), 16 * 1024 * 1024)
    try:
        return data.decode(encoding, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def fetch_bitmap(url: str) -> bytes:
    address = urlsplit(url)
    if (
        address.scheme not in ("http", "https")
        or address.netloc != HOST
        or not BITMAP.fullmatch(address.path)
        or address.query
        or address.fragment
    ):
        raise MossUnavailable("Некорректный адрес графики отчёта MOSS")
    data, _ = fetch_resource(url, 128 * 1024)
    if not data.startswith((b"GIF87a", b"GIF89a")):
        raise MossUnavailable("Некорректная графика отчёта MOSS")
    return data


def report_results(url: str) -> tuple[dict[tuple[int, int], MossResult], str]:
    text = fetch_report(url)
    parser = ReportParser()
    parser.feed(text)
    parser.close()
    if not parser.table_seen:
        raise MossUnavailable("MOSS вернул неожиданный формат отчёта")
    return parser.matches, text


class StanfordMoss:
    def __init__(self, account_ids: tuple[int, ...], artifacts: Path | None = None):
        self.account_ids = account_ids
        self.artifacts = artifacts
        self._next_account = 0

    def compare(self, submissions: dict[int, str], options: MossOptions) -> dict[tuple[int, int], MossResult]:
        if options.language not in LANGUAGES or not 1 <= options.ignore_limit <= 1_000_000:
            raise ValueError("Недопустимый язык или лимит MOSS")
        batch = self._record_batch(submissions, options)
        for account_id in self._accounts_for_batch():
            try:
                url = report_address(self.send(account_id, submissions, options))
                matches, report = report_results(url)
            except (OSError, MossUnavailable):
                continue
            if batch is None:
                return matches
            self._record_report(batch, url, report, {result.detail for result in matches.values()})
            return {
                (left, right): replace(result, batch=batch.name, left_alias=left, right_alias=right)
                for (left, right), result in matches.items()
            }
        raise MossUnavailable("Аккаунты MOSS не смогли обработать пачку")

    def _accounts_for_batch(self) -> tuple[int, ...]:
        if not self.account_ids:
            return ()
        start = self._next_account
        self._next_account = (start + 1) % len(self.account_ids)
        return self.account_ids[start:] + self.account_ids[:start]

    def _record_batch(self, submissions: dict[int, str], options: MossOptions) -> Path | None:
        if self.artifacts is None:
            return None
        folder = self.artifacts / uuid4().hex
        folder.mkdir(mode=0o700, parents=True)
        for alias, text in submissions.items():
            (folder / f"submission_{alias}.txt").write_bytes(text.encode("utf-8"))
        metadata = {
            "language": options.language,
            "ignore_limit": options.ignore_limit,
            "submissions": {alias: options.identities[alias] for alias in submissions if alias in options.identities},
        }
        (folder / "options.json").write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
        return folder

    @staticmethod
    def _record_report(folder: Path, url: str, report: str, matches: set[str | None]) -> None:
        try:
            save_report(folder, url, report, matches, fetch_report, fetch_bitmap)
        except ReportCopyError as error:
            (folder / "archive-error.txt").write_text(str(error), encoding="utf-8")

    @staticmethod
    def send(account_id: int, submissions: dict[int, str], options: MossOptions) -> str:
        with socket.create_connection((HOST, PORT), timeout=45) as connection:
            limit = max(2, len(submissions) * (len(submissions) - 1) // 2)
            commands = (
                f"moss {account_id}\ndirectory 0\nX 0\nmaxmatches {options.ignore_limit}\n"
                f"show {limit}\nlanguage {options.language}\n"
            )
            connection.sendall(commands.encode())
            with connection.makefile("rb") as response:
                if response.readline(1024).strip() != b"yes":
                    raise MossUnavailable("Сервер MOSS отклонил язык проверки")
                for index, (alias, text) in enumerate(submissions.items(), 1):
                    payload = text.encode("utf-8")
                    header = f"file {index} {options.language} {len(payload)} submission_{alias}\n"
                    connection.sendall(header.encode())
                    connection.sendall(payload)
                connection.sendall(b"query 0 Manytask\n")
                result = response.readline(4096).strip().decode("ascii", errors="replace")
                connection.sendall(b"end\n")
                return result
