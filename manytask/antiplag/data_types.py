"""Проверка схем и создание пользовательских записей для правил."""

import keyword
from dataclasses import dataclass, fields, make_dataclass
from typing import cast

from .functions.commit_diff import DiffResult
from .functions.find_banwords import BanwordMatch
from .models import AddedLine, Commit, Job
from .presets.banwords import BanwordResult
from .presets.moss import MossResult
from .presets.regex import RegexResult
from .presets.speed import SpeedResult


BUILTIN_TYPES = (Commit, AddedLine, Job, DiffResult, BanwordMatch, BanwordResult, RegexResult, SpeedResult, MossResult)
FIELD_TYPES = {kind.__name__: kind for kind in (str, int, float, bool, list, tuple, dict)}
MAX_FIELDS = 32


def parse_fields(definition: str) -> dict[str, type]:
    """Принять по одному полю с простым Python-типом на строку."""
    if len(definition) > 4096:
        raise ValueError("Слишком длинное описание типа")
    parsed: dict[str, type] = {}
    for line in definition.splitlines():
        if not line.strip():
            continue
        raw_name, _, raw_type = line.partition(":")
        name, type_name = raw_name.strip(), raw_type.strip()
        if not name.isascii() or not name.isidentifier() or name.startswith("_") or keyword.iskeyword(name):
            raise ValueError("Имена полей должны быть Python-идентификаторами без начального подчёркивания")
        if name in parsed:
            raise ValueError(f"Поле «{name}» указано несколько раз")
        if type_name not in FIELD_TYPES:
            raise ValueError(f"Для поля «{name}» укажите один из типов: {', '.join(FIELD_TYPES)}")
        parsed[name] = FIELD_TYPES[type_name]
    if not 1 <= len(parsed) <= MAX_FIELDS:
        raise ValueError(f"В типе должно быть от 1 до {MAX_FIELDS} полей")
    return parsed


@dataclass(frozen=True, slots=True)
class UserRecord:
    def __post_init__(self) -> None:
        for field in fields(self):
            expected = cast(type, field.type)
            if type(getattr(self, field.name)) is not expected:
                raise ValueError(f"Поле «{field.name}» ожидает тип {expected.__name__}")


def make_record(name: str, definition: str) -> type[UserRecord]:
    members = parse_fields(definition)
    record = make_dataclass(name, list(members.items()), bases=(UserRecord,), frozen=True, slots=True)
    return cast(type[UserRecord], record)


def record_field(record: object, name: str) -> object:
    if isinstance(record, UserRecord) and any(field.name == name for field in fields(record)):
        return getattr(record, name)
    raise ValueError(f"Поле «{name}» недоступно для этого объекта")
