"""Результат попарного сравнения MOSS."""

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class MossResult:
    left_percent: int
    right_percent: int
    matched_lines: int
    reported: bool = True
    error: str | None = None
    batch: str | None = None
    detail: str | None = None
    left_alias: int | None = None
    right_alias: int | None = None

    def reversed(self) -> "MossResult":
        return replace(
            self,
            left_percent=self.right_percent,
            right_percent=self.left_percent,
            left_alias=self.right_alias,
            right_alias=self.left_alias,
        )

    @property
    def value(self) -> int:
        return max(self.left_percent, self.right_percent)

    @property
    def max_percent(self) -> int:
        return self.value
