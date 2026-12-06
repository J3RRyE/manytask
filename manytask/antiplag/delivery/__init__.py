"""Сборка адаптеров источников с единым контрактом чтения."""

from pathlib import Path

from ..settings import stash_hosts
from .archive import ArchiveDelivery
from .base import Delivery, Source
from .ftp import FtpDelivery
from .gitlab import GitLabDelivery


def delivery_for(root: Path, source: Source, allowed_hosts: frozenset[str]) -> Delivery:
    if source.kind == "gitlab":
        return GitLabDelivery(root, source, allowed_hosts)
    if source.kind == "ftp":
        return FtpDelivery(root, source, stash_hosts())
    if source.kind == "zip":
        return ArchiveDelivery(root / "solutions.zip")
    raise ValueError("Неизвестный тип источника")
