"""Подготовка правил и поток вычислений для одного запуска."""

from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from datetime import datetime
from json import dumps
from typing import Any

from .catalog import PRESETS, moss
from .comparison import candidates, pair_selection
from .data_types import UserRecord
from .delivery.base import TaskScope
from .models import Commit
from .moss import DEFAULT_GLOBS, DEFAULT_SEPARATOR, MossComparison, MossTransport, concatenate
from .moss.transport import MossOptions
from .presets.moss import MossResult
from .python_rules import PythonRules
from .run_spec import RunSpec, bound_preset, preset_arguments


@dataclass(frozen=True)
class Calculation:
    commits: tuple[Commit, ...]
    result: Any
    matches: bool
    skipped: bool = False


def public_result(result: Any) -> Any:
    if is_dataclass(result) and not isinstance(result, (type, UserRecord)):
        return json_value({**asdict(result), "value": getattr(result, "value", None)})
    return json_value(result)


def json_value(value: Any) -> Any:
    """Сохранить поддерживаемые Python-значения в стабильной JSON-форме."""
    if isinstance(value, UserRecord):
        return {field.name: json_value(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [json_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((json_value(item) for item in value), key=lambda item: dumps(item, sort_keys=True))
    return value


class Evaluation:
    def __init__(
        self,
        spec: RunSpec,
        scripts: Mapping[str, Mapping[str, str]],
        transport: MossTransport | None = None,
        *,
        moss_paths: tuple[str, ...] = (),
    ):
        self.spec = spec
        self.transport = transport
        self.moss_scope = TaskScope(spec.task, moss_paths)
        self.rules = PythonRules(scripts["function"], overrides={"moss": self._direct_moss}, types=scripts.get("type"))
        for name, script in scripts["filter"].items():
            self.rules.namespace[name] = self.rules.function(script)
        item = PRESETS.get(spec.preset)
        if item:
            if spec.mode not in item.modes:
                raise ValueError("Этот пресет недоступен в выбранном режиме")
            self.handler = item.handler
        else:
            custom = scripts["preset"].get(spec.preset)
            if custom is None:
                raise ValueError("Пресет не найден")
            self.handler = self.rules.function(custom)
        bound_preset(self.handler, spec)
        self.args, self.kwargs = preset_arguments(spec.args)
        self.condition = self.rules.predicate(spec.condition)
        self.left = self.rules.predicate(spec.left)
        self.right = self.rules.predicate(spec.right)

    def calculate(self, commits: list[Commit]) -> Iterator[Calculation]:
        if self.handler is moss:
            yield from self._moss_calculations(commits)
            return
        for indices in candidates(commits, self.spec, self.left, self.right):
            subjects = tuple(commits[index] for index in indices)
            if self.spec.preset in ("banwords", "regex") and subjects[0].added_lines is None:
                yield Calculation(subjects, None, False, skipped=True)
            else:
                result = self.handler(*subjects, *self.args, **self.kwargs)
                yield self._calculation(subjects, result)

    def _calculation(self, subjects: tuple[Commit, ...], result: Any) -> Calculation:
        context = {"commit": subjects[0]} if len(subjects) == 1 else {"left": subjects[0], "right": subjects[1]}
        value = getattr(result, "value", result)
        if isinstance(result, MossResult) and result.error:
            return Calculation(subjects, result, False)
        return Calculation(subjects, result, self.condition(value=value, result=result, **context))

    def _direct_moss(
        self,
        left: Commit,
        right: Commit,
        file_globs: tuple[str, ...] = DEFAULT_GLOBS,
        separator: str = DEFAULT_SEPARATOR,
        language: str = "cc",
        ignore_limit: int = 1_000_000,
    ) -> MossResult:
        provider = self._moss_provider(language, ignore_limit, {0: left, 1: right})
        submissions = {i: self._submission(commit, file_globs, separator) for i, commit in enumerate((left, right))}
        if not all(submissions.values()):
            return MossResult(0, 0, 0, False)
        return provider.compare(submissions, {(0, 1)}).get((0, 1), MossResult(0, 0, 0, False))

    def _moss_calculations(self, commits: list[Commit]) -> Iterator[Calculation]:
        bound = bound_preset(moss, self.spec).arguments
        selected = pair_selection(commits, self.spec, self.left, self.right)
        participants = selected.left | selected.right
        provider = self._moss_provider(
            bound["language"], bound["ignore_limit"], {index: commits[index] for index in participants}
        )
        submissions = {
            index: text
            for index in participants
            if (text := self._submission(commits[index], bound["file_globs"], bound["separator"]))
        }

        def eligible(pair: tuple[int, int]) -> bool:
            return selected.orient(*pair) is not None

        for pair, result in provider.results(submissions, eligible):
            orientation = selected.orient(*pair)
            assert orientation is not None
            left, right = orientation
            if left > right:
                result = result.reversed()
            yield self._calculation((commits[left], commits[right]), result)
        if participants - submissions.keys():
            for left, right in selected.pairs():
                if left not in submissions or right not in submissions:
                    yield Calculation((commits[left], commits[right]), None, False, skipped=True)

    def _submission(self, commit: Commit, globs: tuple[str, ...], separator: str) -> str:
        # Разрешены только файлы, опубликованные CI для выбранной задачи.
        named_branch = any(self.moss_scope.branch_matches(branch) for branch in commit.branches)
        files = {
            path: text
            for path, text in commit.files.items()
            if self.moss_scope.includes(path, task_branch=named_branch or commit.task == self.spec.task)
        }
        return concatenate(replace(commit, files=files), globs, separator)

    def _moss_provider(self, language: str, ignore_limit: int, commits: Mapping[int, Commit]) -> MossComparison:
        if not self.moss_scope.paths or not self.moss_scope.name:
            raise ValueError("Для MOSS нужна задача с опубликованными масками allow_change")
        if self.transport is None:
            raise ValueError("MOSS требует настроенного аккаунта")
        identities = {
            index: {"repository": commit.repository, "sha": commit.sha, "student": commit.student}
            for index, commit in commits.items()
        }
        return MossComparison(self.transport, MossOptions(language, ignore_limit, identities))
