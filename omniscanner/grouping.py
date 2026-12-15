"""Potok wykrywania duplikatów (rozmiar -> próbka -> pełny hash) i wybór proponowanego oryginału."""
from __future__ import annotations

import os
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from . import hashing
from .hashing import HashCache
from .models import Action, DuplicateGroup, Entry, FileInfo
from .progress import Progress, fmt_bytes, fmt_eta
from .scanner import ScanStats

# --- Heurystyka "który plik jest oryginałem" ---------------------------------------------------
# Porównujemy CAŁE nazwy folderów (nie podciągi): "Templates_wesele" ani "Copyright" nie wpadają.
JUNK_FOLDERS = frozenset({
    "temp", "tmp", "downloads", "pobrane", "desktop", "pulpit",
    "copy", "kopia", "kopie", "copies", "cache", "trash", "kosz",
    "backup", "backups",
})
_SPLIT = re.compile(r"[\\/]+")
# "kopia_foto", "foto - Copy", "foto (1)" – ale nie "Copyright" ani "Contemporary"
_COPY_NAME = re.compile(r"(?i)(^|[^a-z0-9])(copy|kopia|kopie)([^a-z0-9]|$)|\(\d+\)\s*$")

__all__ = ["JUNK_FOLDERS", "analyze_path", "build_group", "find_duplicates"]


def analyze_path(path: str) -> Tuple[List[str], bool]:
    """Rozbij ścieżkę na foldery i nazwę; zwróć listę folderów-śmieci oraz flagę nazwy-kopii.

    Porównuje CAŁE nazwy folderów (nie podciągi), więc np. "Templates_wesele"
    ani "Copyright" nie są błędnie rozpoznawane.
    """
    *folders, name = _SPLIT.split(path)       # niezależnie od systemu: obsługuje / i \
    stem = os.path.splitext(name)[0]
    junk = [seg for seg in folders if seg.lower() in JUNK_FOLDERS]
    return junk, bool(_COPY_NAME.search(stem))


def build_group(digest: str, size: int, files: List[FileInfo]) -> DuplicateGroup:
    """Zawsze dokładnie JEDEN plik dostaje KEEP – to gwarantuje, że żadna grupa nie zostanie
    w całości oznaczona jako kopie."""
    scored = []
    for fi in files:
        junk, copy_name = analyze_path(fi.path)
        score = (len(junk), int(copy_name), fi.mtime_ns, len(fi.path), fi.path)
        scored.append((score, fi, junk, copy_name))
    scored.sort(key=lambda t: t[0])

    entries: List[Entry] = []
    for i, (_, fi, junk, copy_name) in enumerate(scored):
        hints = [f"folder „{j}”" for j in junk]
        if copy_name:
            hints.append("nazwa wygląda jak kopia")
        if i == 0:
            entries.append(Entry(fi, Action.KEEP, ["proponowany oryginał"] + hints))
        else:
            entries.append(Entry(fi, Action.COPY, hints))
    # kopie po keeperze, posortowane ścieżką – raport jest deterministyczny
    entries[1:] = sorted(entries[1:], key=lambda e: e.file.path)
    return DuplicateGroup(digest, size, entries)


# --- Potok --------------------------------------------------------------------------------------
def _drop_hardlinks(files: List[FileInfo]) -> Tuple[List[FileInfo], int]:
    """Twarde linki to ten sam plik na dysku – usunięcie "kopii" nic nie odzyska."""
    seen = set()
    unique: List[FileInfo] = []
    for fi in files:
        if fi.st_dev and fi.st_ino:
            key = (fi.st_dev, fi.st_ino)
            if key in seen:
                continue
            seen.add(key)
        unique.append(fi)
    return unique, len(files) - len(unique)


def _digest(
    fi: FileInfo, kind: str, cache: HashCache, stats: ScanStats,
    on_bytes: Optional[Callable[[int], None]] = None,
) -> Optional[str]:
    """Zwróć digest (z cache lub przez full_hash/sample_hash) dla jednego pliku.

    Przy błędzie OSError zapisuje błąd w stats i zwraca None.
    """
    cached = cache.get(fi, kind)
    if cached:
        if on_bytes and kind == "full":
            on_bytes(fi.size)
        return cached
    try:
        if kind == "full":
            digest = hashing.full_hash(fi.path, on_bytes)
        else:
            digest = hashing.sample_hash(fi.path, fi.size)
    except OSError as exc:
        stats.record_error(fi.path, exc)
        return None
    cache.put(fi, kind, digest)
    return digest


def _full_hash_worker(path: str) -> Optional[str]:
    """Worker function for parallel full-hash verification. Runs in a subprocess."""
    try:
        return hashing.full_hash(path)
    except OSError:
        return None


def find_duplicates(
    files: Iterable[FileInfo],
    cache: HashCache,
    stats: ScanStats,
    *,
    progress: bool = False,
    say: Callable[[str], None] = lambda _m: None,
    workers: int = 1,
) -> List[DuplicateGroup]:
    """Główny potok wykrywania duplikatów (rozmiar → próbka → pełny hash).

    Zwraca listę DuplicateGroup posortowanych malejąco po odzyskiwalnym miejscu.
    workers > 1 włącza równoległą weryfikację full-hash w podprocesach.
    """
    by_size: Dict[int, List[FileInfo]] = defaultdict(list)
    for fi in files:
        by_size[fi.size].append(fi)

    candidates: Dict[int, List[FileInfo]] = {}
    for size, group in by_size.items():
        if len(group) < 2:
            continue
        unique, skipped = _drop_hardlinks(group)
        stats.hardlinks_skipped += skipped
        if len(unique) > 1:
            candidates[size] = unique

    todo = [fi for g in candidates.values() for fi in g]
    say(f"KROK 2/3: Hash wstępny ({len(todo)} plików o powtarzającym się rozmiarze)...")
    prog = Progress("Hash wstępny", len(todo), "files", enabled=progress)
    stage2: Dict[Tuple[int, str, str], List[FileInfo]] = defaultdict(list)
    for fi in todo:
        kind = "full" if fi.size <= hashing.FULL_ONLY_MAX else "sample"
        d = _digest(fi, kind, cache, stats)
        if d:
            stage2[(fi.size, kind, d)].append(fi)
        prog.advance()
    prog.finish()

    confirmed: List[Tuple[str, int, List[FileInfo]]] = []
    need_full: List[Tuple[int, List[FileInfo]]] = []
    for (size, kind, digest), group in stage2.items():
        if len(group) < 2:
            continue
        if kind == "full":
            confirmed.append((digest, size, group))
        else:
            need_full.append((size, group))

    total_bytes = sum(size * len(g) for size, g in need_full)
    say(f"KROK 3/3: Pełna weryfikacja SHA-256 ({len(need_full)} grup, "
        f"{total_bytes / 1024**3:.2f} GB do odczytania)...")

    if workers > 1:
        _verify_parallel(need_full, cache, stats, total_bytes, progress, confirmed)
    else:
        prog = Progress("Weryfikacja", total_bytes, "bytes", enabled=progress)
        for size, group in need_full:
            by_digest: Dict[str, List[FileInfo]] = defaultdict(list)
            for fi in group:
                d = _digest(fi, "full", cache, stats, on_bytes=prog.advance)
                if d:
                    by_digest[d].append(fi)
            for digest, same in by_digest.items():
                if len(same) > 1:
                    confirmed.append((digest, size, same))
        prog.finish()

    groups = [build_group(d, s, f) for d, s, f in confirmed]
    groups.sort(key=lambda g: (-g.wasted, g.digest))
    return groups


def _verify_parallel(
    need_full: List[Tuple[int, List[FileInfo]]],
    cache: HashCache,
    stats: ScanStats,
    total_bytes: int,
    progress: bool,
    confirmed: List[Tuple[str, int, List[FileInfo]]],
) -> None:
    """Pełna weryfikacja SHA-256 z wykorzystaniem wielu procesów."""
    # Faza 1: sprawdź cache, zebierz pliki do zahashowania.
    uncached: List[FileInfo] = []
    cached_results: Dict[str, str] = {}  # path -> digest
    for size, group in need_full:
        for fi in group:
            cached = cache.get(fi, "full")
            if cached:
                cached_results[fi.path] = cached
            else:
                uncached.append(fi)

    # Faza 2: hashuj pliki do zahashowania równolegle.
    if not uncached:
        if progress:
            sys.stdout.write("\n")
            sys.stdout.flush()
    else:
        bytes_done = 0
        start = time.time()
        max_workers = min(os.cpu_count() or 1, len(uncached))
        with ProcessPoolExecutor(max_workers=max_workers) as executor:
            future_to_fi = {executor.submit(_full_hash_worker, fi.path): fi for fi in uncached}
            for future in as_completed(future_to_fi):
                fi = future_to_fi[future]
                try:
                    digest = future.result()
                except Exception:
                    digest = None
                if digest:
                    cached_results[fi.path] = digest
                    cache.put(fi, "full", digest)
                bytes_done += fi.size
                if progress:
                    now = time.time()
                    frac = min(bytes_done / total_bytes, 1.0) if total_bytes else 1.0
                    elapsed = now - start
                    eta = fmt_eta(elapsed / frac - elapsed) if frac > 0.01 else "--:--"
                    sys.stdout.write(
                        f"\r  Weryfikacja: {fmt_bytes(bytes_done)} / {fmt_bytes(total_bytes)} "
                        f"({frac:4.0%})  ETA {eta}      "
                    )
                    sys.stdout.flush()

    if progress:
        sys.stdout.write("\n")
        sys.stdout.flush()

    # Faza 3: pogrupuj wyniki po trawie.
    for size, group in need_full:
        by_digest: Dict[str, List[FileInfo]] = defaultdict(list)
        for fi in group:
            d = cached_results.get(fi.path)
            if d:
                by_digest[d].append(fi)
        for digest, same in by_digest.items():
            if len(same) > 1:
                confirmed.append((digest, size, same))
