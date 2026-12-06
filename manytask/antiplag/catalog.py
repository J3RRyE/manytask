"""Метаданные встроенных пресетов, вспомогательных функций и фильтров."""

from collections.abc import Callable
from dataclasses import dataclass
from inspect import getsource, signature
from typing import Any

from . import filters
from .functions.commit_diff import diff
from .functions.find_banwords import find_banwords
from .models import Commit
from .moss import DEFAULT_GLOBS, DEFAULT_SEPARATOR
from .presets.banwords import count_banwords
from .presets.moss import MossResult
from .presets.regex import count_regex
from .presets.speed import lines_per_minute


SINGLE = "single"
WITHIN = "within"
BETWEEN = "between"
MODES = {SINGLE: "Один коммит", WITHIN: "Пары одного студента", BETWEEN: "Пары разных студентов"}


def moss(
    left: Commit,
    right: Commit,
    file_globs: tuple[str, ...] = DEFAULT_GLOBS,
    separator: str = DEFAULT_SEPARATOR,
    language: str = "cc",
    ignore_limit: int = 1_000_000,
) -> MossResult:
    """Получить сохранённое сравнение MOSS для двух коммитов."""
    raise RuntimeError("MOSS доступен в вычислении с настроенным провайдером")


@dataclass(frozen=True)
class Preset:
    name: str
    caption: str
    handler: Callable[..., Any]
    modes: tuple[str, ...]
    condition: str

    def parameters(self) -> tuple[str, ...]:
        required = 1 if self.modes == (SINGLE,) else 2
        return tuple(signature(self.handler).parameters)[required:]


PRESETS = {
    item.name: item
    for item in (
        Preset("banwords", "Банворды", count_banwords, (SINGLE,), "value > 0"),
        Preset("regex", "Регулярные выражения", count_regex, (SINGLE,), "value > 0"),
        Preset("speed", "Строки в минуту", lines_per_minute, (WITHIN,), "value is not None and value > 20"),
        Preset("moss", "Сходство MOSS", moss, (BETWEEN, WITHIN), "result.reported and value >= 60"),
    )
}

FUNCTIONS: dict[str, Callable[..., Any]] = {
    "diff": diff,
    "find_banwords": find_banwords,
    "count_banwords": count_banwords,
    "count_regex": count_regex,
    "lines_per_minute": lines_per_minute,
    "moss": moss,
    "repository": filters.repository,
    "branch": filters.branch,
    "successful": filters.successful,
}

FILTERS = {name: FUNCTIONS[name] for name in ("repository", "branch", "successful")}


def describe_callable(function: Callable[..., Any]) -> dict[str, str]:
    return {"signature": str(signature(function)), "code": getsource(function)}
