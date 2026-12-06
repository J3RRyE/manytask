"""Настройки компонента, общие для веб-приложения и воркера."""

import os
from pathlib import Path
from urllib.parse import urlsplit


def data_root() -> Path:
    return Path(os.environ.get("ANTIPLAG_DIR", ".antiplag"))


def gitlab_hosts(configured_url: str = "") -> frozenset[str]:
    hosts = {"gitlab.manytask.org", "gitlab.com"}
    hosts.update(
        host.strip().lower() for host in os.environ.get("ANTIPLAG_GITLAB_HOSTS", "").split(",") if host.strip()
    )
    if configured_url:
        hosts.add(urlsplit(configured_url).netloc.lower())
    return frozenset(hosts)


def parse_moss_accounts(value: str, *, strict: bool = True) -> tuple[int, ...]:
    """Прочитать положительные числовые ID и убрать дубликаты с сохранением порядка."""
    accounts: dict[int, None] = {}
    for field in value.split(","):
        field = field.strip()
        if not field:
            continue
        try:
            if not field.isascii() or not field.isdecimal() or (account := int(field)) <= 0:
                raise ValueError
        except ValueError:
            if strict:
                raise ValueError("Укажите положительные числовые ID через запятую.") from None
            continue
        accounts[account] = None
    return tuple(accounts)


def moss_accounts(configured: tuple[int, ...] | None = None) -> tuple[int, ...]:
    if configured is not None:
        return configured
    return parse_moss_accounts(os.environ.get("ANTIPLAG_MOSS_ACCOUNTS", ""), strict=False)


def stash_hosts() -> frozenset[str]:
    hosts = {"ftp", "ftp:21"}
    hosts.update(host.strip().lower() for host in os.environ.get("ANTIPLAG_STASH_HOSTS", "").split(",") if host.strip())
    return frozenset(hosts)
