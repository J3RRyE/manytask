"""Автономная копия страниц сравнения Stanford MOSS."""

import re
from collections.abc import Callable
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin, urlsplit


MATCH_PAGE = re.compile(r"match[0-9]+(?:-(?:top|[01]))?\.html")
MATCH_FRAMESET = re.compile(r"match[0-9]+\.html")
BITMAP = re.compile(r"/bitmaps/(tm_[0-9]+_[0-9]+\.gif)")
TAGS = frozenset(
    "html head title body h1 h2 h3 p hr br a table tr th td pre font img frameset frame center b i span".split()
)
VOID_TAGS = frozenset({"hr", "br", "img", "frame"})
ATTRIBUTES = {
    "a": {"name", "target"},
    "body": {"bgcolor"},
    "font": {"color"},
    "img": {"alt", "border", "align"},
    "table": {"border", "cellspacing", "bgcolor"},
    "td": {"align"},
    "frame": {"name", "frameborder"},
    "frameset": {"rows", "cols"},
}
LINKS = {"a": "href", "frame": "src", "img": "src"}
HIDDEN = frozenset({"script", "style"})


class OfflinePage(HTMLParser):
    def __init__(self, base: str, filename: str):
        super().__init__()
        self.base = urlsplit(base)
        self.url = urljoin(base, filename)
        self.parts = ["<!doctype html>"]
        self.resources: dict[str, str] = {}
        self.hidden: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in HIDDEN:
            self.hidden = tag
        if tag not in TAGS:
            return
        allowed = ATTRIBUTES.get(tag, set()) | {"id"}
        attributes = {key: value for key, value in attrs if key in allowed and value is not None}
        link = LINKS.get(tag)
        if link:
            original = dict(attrs).get(link)
            local = self.local_link(tag, original) if original else None
            if local:
                attributes[link] = local
        rendered = "".join(f' {key}="{escape(value, quote=True)}"' for key, value in attributes.items())
        self.parts.append(f"<{tag}{rendered}>")

    def handle_endtag(self, tag: str) -> None:
        if self.hidden == tag:
            self.hidden = None
        if tag in TAGS and tag not in VOID_TAGS:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self.hidden is None:
            self.parts.append(escape(data, quote=False))

    def local_link(self, tag: str, value: str) -> str | None:
        try:
            target = urlsplit(urljoin(self.url, value))
        except ValueError:
            return None
        if target.netloc != self.base.netloc or target.scheme not in ("http", "https") or target.query:
            return None
        if tag == "img":
            bitmap = BITMAP.fullmatch(target.path)
            if bitmap is None:
                return None
            filename = bitmap[1]
        else:
            prefix = self.base.path
            if not target.path.startswith(prefix):
                return None
            filename = target.path.removeprefix(prefix) or "index.html"
            if filename != "index.html" and not MATCH_PAGE.fullmatch(filename):
                return None
        self.resources[filename] = target._replace(fragment="").geturl()
        return f"{filename}#{target.fragment}" if target.fragment else filename


class ReportCopyError(ValueError):
    """Страница или ресурс отчёта не получены."""


def save_report(
    batch: Path,
    url: str,
    index: str,
    matches: set[str | None],
    fetch_page: Callable[[str], str],
    fetch_bitmap: Callable[[str], bytes],
) -> None:
    if None in matches:
        raise ReportCopyError("Отчёт не содержит ссылку на страницу совпадения")
    base = urljoin(url, "./")
    pending = {"index.html": url}
    written = set()
    with TemporaryDirectory(dir=batch) as staging:
        report = Path(staging) / "report"
        report.mkdir()
        while pending:
            name, address = pending.popitem()
            if name in written:
                continue
            try:
                if name.endswith(".gif"):
                    (report / name).write_bytes(fetch_bitmap(address))
                else:
                    page = OfflinePage(base, name)
                    page.feed(index if name == "index.html" else fetch_page(address))
                    page.close()
                    if MATCH_FRAMESET.fullmatch(name):
                        frames = {f"{Path(name).stem}-{part}.html" for part in ("top", "0", "1")}
                        if frames - page.resources.keys():
                            raise ValueError("Отчёт не содержит все страницы сравнения")
                    (report / name).write_text("".join(page.parts), encoding="utf-8-sig")
                    pending.update(page.resources)
            except ValueError as error:
                raise ReportCopyError(f"Не удалось сохранить {name}") from error
            written.add(name)
        if matches - written:
            raise ReportCopyError("Отчёт содержит ссылку вне каталога совпадений")
        report.rename(batch / "report")
