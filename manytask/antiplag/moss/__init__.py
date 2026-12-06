"""Формирование посылок и покрытие пар при ошибках MOSS."""

from collections.abc import Callable, Iterable, Iterator
from fnmatch import fnmatchcase
from itertools import combinations, combinations_with_replacement, product
from typing import Protocol

from ..models import Commit
from ..presets.moss import MossResult
from .transport import MossBatchRejected, MossOptions, MossUnavailable


DEFAULT_GLOBS = ("*.c", "*.cc", "*.cpp", "*.h", "*.hpp")
DEFAULT_SEPARATOR = "\n/* FILE: {path} */\n"


class MossTransport(Protocol):
    def compare(self, submissions: dict[int, str], options: MossOptions) -> dict[tuple[int, int], MossResult]: ...


def concatenate(commit: Commit, globs: Iterable[str], separator: str) -> str:
    """Собрать исходники выбранных масок в одну посылку."""
    separator = separator.replace("\\n", "\n").replace("\\t", "\t")
    patterns = tuple(globs)
    return "".join(
        separator.replace("{path}", path) + text
        for path, text in sorted(commit.files.items())
        if text.strip() and any(fnmatchcase(path, pattern) for pattern in patterns)
    )


class MossComparison:
    def __init__(self, transport: MossTransport, options: MossOptions, batch_size: int = 50):
        if batch_size < 2:
            raise ValueError("Пачка MOSS должна вмещать хотя бы два решения")
        self.transport = transport
        self.options = options
        self.batch_size = batch_size

    def compare(
        self,
        submissions: dict[int, str],
        pairs: set[tuple[int, int]],
    ) -> dict[tuple[int, int], MossResult]:
        """Покрыть выбранные пары блоками до batch_size решений."""
        return {
            pair: result
            for pair, result in self.results(submissions, pairs.__contains__)
            if result.reported or result.error
        }

    def results(
        self,
        submissions: dict[int, str],
        eligible: Callable[[tuple[int, int]], bool],
    ) -> Iterator[tuple[tuple[int, int], MossResult]]:
        """Хранить максимум одну пачку пар в памяти и выдавать результат сразу."""
        indexes = sorted(submissions)
        unavailable: MossResult | None = None
        for block in self._blocks(indexes):
            candidates = {key for key in block if eligible(key)}
            output: dict[tuple[int, int], MossResult] = {}
            if unavailable is None:
                try:
                    self._compare_batch(submissions, candidates, output)
                except MossUnavailable as error:
                    unavailable = MossResult(0, 0, 0, False, str(error))
            fallback = unavailable or MossResult(0, 0, 0, False)
            for pair in sorted(candidates):
                yield pair, output.get(pair, fallback)

    def _blocks(self, indexes: list[int]) -> Iterator[Iterator[tuple[int, int]]]:
        if len(indexes) <= self.batch_size:
            yield combinations(indexes, 2)
            return
        half = self.batch_size // 2
        chunks = [indexes[start : start + half] for start in range(0, len(indexes), half)]
        for left, right in combinations_with_replacement(range(len(chunks)), 2):
            yield combinations(chunks[left], 2) if left == right else product(chunks[left], chunks[right])

    def _compare_batch(
        self,
        submissions: dict[int, str],
        candidates: set[tuple[int, int]],
        output: dict[tuple[int, int], MossResult],
    ) -> None:
        if not candidates:
            return
        inputs = {index: submissions[index] for index in sorted({i for pair in candidates for i in pair})}
        try:
            matches = self.transport.compare(inputs, self.options)
        except MossBatchRejected as error:
            if len(inputs) <= 2:
                for pair in candidates:
                    output[pair] = MossResult(0, 0, 0, False, str(error))
            else:
                self._split_batch(submissions, tuple(inputs), candidates, output)
            return
        for (left, right), result in matches.items():
            pair = (min(left, right), max(left, right))
            if pair in candidates:
                if left > right:
                    result = result.reversed()
                output[pair] = result

    def _split_batch(
        self,
        submissions: dict[int, str],
        members: tuple[int, ...],
        candidates: set[tuple[int, int]],
        output: dict[tuple[int, int], MossResult],
    ) -> None:
        # Три части гарантируют уменьшение размера и сохраняют покрытие межблочных пар.
        step = max(1, len(members) // 3)
        chunks = [members[start : start + step] for start in range(0, len(members), step)]
        remaining = candidates.copy()
        for left, right in combinations_with_replacement(chunks, 2):
            group = tuple(sorted(set(left + right)))
            subset = {pair for pair in combinations(group, 2) if pair in remaining}
            self._compare_batch(submissions, subset, output)
            remaining.difference_update(subset)
