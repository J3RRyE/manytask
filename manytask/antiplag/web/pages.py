"""Чтение каталога, вкладок и описаний объектов."""

from dataclasses import fields
from typing import Any

from flask import abort, render_template, request
from flask.typing import ResponseReturnValue

from ..catalog import FILTERS, FUNCTIONS, MODES, PRESETS, describe_callable
from ..functions.commit_diff import DiffResult
from ..functions.find_banwords import BanwordMatch
from ..models import AddedLine, Commit, Job
from ..moss import MossComparison
from ..moss.transport import StanfordMoss
from ..presets.banwords import BanwordResult
from ..presets.moss import MossResult
from ..presets.regex import RegexResult
from ..presets.speed import SpeedResult
from . import bp, course, store
from .auth import csrf


TABS = {
    "runs": "Запуски",
    "presets": "Пресеты",
    "functions": "Функции",
    "filters": "Фильтры",
    "sources": "Источники",
    "moss": "MOSS",
    "types": "Типы данных",
}


FIELD_NOTES = {
    "sha": "Идентификатор Git-коммита",
    "repository": "Полный путь проекта",
    "student": "Логин владельца репозитория",
    "participant_id": "Идентификатор участника в источнике",
    "task": "Идентификатор задачи",
    "branches": "Ветки, в которых найден коммит",
    "committed_at": "Время коммита с часовым поясом",
    "url": "Ссылка на коммит или CI-джобу",
    "files": "Текстовые файлы снимка по путям",
    "parents": "Идентификаторы родительских коммитов",
    "jobs": "CI-джобы коммита",
    "metadata": "Происхождение и полнота архивного снимка",
    "path": "Путь файла в репозитории",
    "number": "Номер строки после изменения",
    "text": "Текст добавленной строки",
    "id": "Идентификатор CI-джобы",
    "name": "Имя CI-джобы",
    "status": "Статус CI-джобы, например success",
    "ref": "Git ref, для которого запустилась джоба",
    "word": "Найденное запрещённое слово",
    "line": "Строка, в которой найдено слово",
    "occurrences": "Количество вхождений слова в строку",
    "commit_sha": "Идентификатор проверяемого коммита",
    "commit_url": "Ссылка на проверяемый коммит",
    "matches": "Строки и детали обнаруженных совпадений",
    "value": "Значение, передаваемое в условие срабатывания",
    "deleted_lines": "Количество удалённых строк",
    "elapsed_minutes": "Интервал между коммитами в минутах",
    "left_percent": "Процент сходства левой посылки",
    "right_percent": "Процент сходства правой посылки",
    "matched_lines": "Число совпавших строк по оценке MOSS",
    "reported": "Пара присутствует в отчёте MOSS",
    "error": "Ошибка отправки или обработки пары",
    "batch": "Идентификатор сохранённой пачки посылок",
    "detail": "Имя страницы со сравнением пары",
    "left_alias": "Номер левой посылки в отчёте",
    "right_alias": "Номер правой посылки в отчёте",
    "added_lines": "Добавленные строки или их количество",
}

DATA_TYPES = (
    Commit,
    AddedLine,
    Job,
    DiffResult,
    BanwordMatch,
    BanwordResult,
    RegexResult,
    SpeedResult,
    MossResult,
)


def type_fields() -> dict[str, list[tuple[str, str, str]]]:
    return {
        cls.__name__: [
            (field.name, getattr(field.type, "__name__", str(field.type)), FIELD_NOTES[field.name])
            for field in fields(cls)
        ]
        for cls in DATA_TYPES
    }


def tasks() -> dict[str, tuple[str, ...]]:
    loaded = course().config
    if not loaded:
        return {}
    return {item.name: tuple(item.allow_change) for group in loaded.deadlines.schedule for item in group.tasks}


def render(section_name: str, template: str, **context: Any) -> str:
    return render_template(
        f"antiplag/{template}.html",
        csrf=csrf(),
        section=section_name,
        tabs=TABS,
        **context,
    )


@bp.get("")
@bp.get("/")
@bp.get("/section/<name>")
def section(name: str = "runs") -> ResponseReturnValue:
    if name not in TABS:
        abort(404)
    if name == "runs":
        template_id = request.args.get("template", "")
        template = store().templates().get(template_id)
        return render(
            name,
            "runs",
            jobs=store().jobs("run"),
            sources=store().sources(),
            presets=PRESETS,
            custom=store().scripts("preset"),
            modes=MODES,
            tasks=tasks(),
            templates=store().templates(),
            initial=template or {},
            initial_template=template_id if template else None,
        )
    if name == "sources":
        sources = store().sources()
        status = {source.id: next(iter(store().jobs("sync", target=source.id, limit=1)), None) for source in sources}
        return render(name, "sources", sources=sources, status=status, exports=store().jobs("export"), tasks=tasks())
    if name == "moss":
        accounts = store().load_moss_accounts()
        return render(name, "moss", account_count=None if accounts is None else len(accounts))
    if name == "types":
        return render(name, "types", types=type_fields())
    return catalog_section(name)


def catalog_section(name: str) -> str:
    kind = {"presets": "preset", "functions": "function", "filters": "filter"}[name]
    builtins: dict[str, Any]
    if kind == "preset":
        builtins = {key: {**describe_callable(item.handler), "title": item.caption} for key, item in PRESETS.items()}
    else:
        builtins = {key: describe_callable(fn) for key, fn in (FUNCTIONS if kind == "function" else FILTERS).items()}
    if "moss" in builtins:
        implementations = (MossComparison.results, MossComparison._compare_batch, StanfordMoss.send)
        builtins["moss"]["code"] += "\n" + "\n".join(describe_callable(fn)["code"] for fn in implementations)
    return render(name, "catalog", kind=kind, builtins=builtins, custom=store().scripts(kind))
