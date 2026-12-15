"""Proste struktury danych współdzielone przez wszystkie moduły."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import List, Optional

__all__ = ["FileType", "Action", "FileInfo", "Entry", "DuplicateGroup"]


class FileType(str, Enum):
    """Typ pliku na podstawie rozszerzenia: photo / video / doc / other."""

    PHOTO = "photo"
    VIDEO = "video"
    DOC = "doc"
    OTHER = "other"


class Action(str, Enum):
    """Akcja proponowana dla wpisu w grupie duplikatów (tylko sugestia, nie rozkaz usunięcia)."""

    KEEP = "keep"   # proponowany oryginał
    COPY = "copy"   # kopia do rozważenia (NIGDY nie "rozkaz usunięcia")


@dataclass(frozen=True)
class FileInfo:
    """Metadane pliku: ścieżka, rozmiar, czas modyfikacji oraz opcjonalnie st_dev/st_ino."""

    path: str
    size: int
    mtime_ns: int
    st_dev: int = 0
    st_ino: int = 0


@dataclass
class Entry:
    """Jeden plik w grupie duplikatów z akcją (KEEP/COPY) i listą wskazówek."""

    file: FileInfo
    action: Action
    hints: List[str] = field(default_factory=list)


@dataclass
class DuplicateGroup:
    """Grupa duplikatów o tym samym trawie SHA-256 i rozmiarze; dokładnie jeden KEEP."""

    digest: str
    size: int
    entries: List[Entry]

    @property
    def wasted(self) -> int:
        """Miejsce do odzyskania po usunięciu wszystkich kopii poza jedną."""
        return self.size * (len(self.entries) - 1)

    @property
    def keeper(self) -> Optional[Entry]:
        for e in self.entries:
            if e.action is Action.KEEP:
                return e
        return None
