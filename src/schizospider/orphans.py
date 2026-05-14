"""Cross-run orphan discovery.

A page on domain D is "orphan" from D's perspective if it isn't reachable by
spidering from D's homepage, but some *other* run of the crawler has already
seen it (e.g. as a one-hop off-domain target from a different seed). This
module scans sibling runs under the same ``out/`` root and surfaces those
URLs so the target run can enqueue them as additional depth=0 seeds.

The discovery itself is pure SQL against sibling DBs; enqueueing happens via
the existing :class:`schizospider.store.Store` API in the caller.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from schizospider.urls import same_site


@dataclass(frozen=True)
class OrphanDiscovery:
    target_seed: str
    scanned_runs: tuple[str, ...]
    candidates: tuple[str, ...]
    by_source: dict[str, tuple[str, ...]] = field(default_factory=dict)
    already_known: int = 0


def _read_meta_seed(db_path: Path) -> Optional[str]:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.DatabaseError:
        return None
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='seed'").fetchone()
        return row[0] if row else None
    except sqlite3.DatabaseError:
        return None
    finally:
        conn.close()


def _read_pages_urls(db_path: Path) -> list[str]:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.DatabaseError:
        return []
    try:
        rows = conn.execute("SELECT url_canonical FROM pages").fetchall()
        return [r[0] for r in rows if r[0]]
    except sqlite3.DatabaseError:
        return []
    finally:
        conn.close()


def discover_orphans(
    target_run_id: str,
    out_root: Path,
    host_mode: str = "registrable",
) -> OrphanDiscovery:
    """Find URLs in sibling runs that live on the target run's seed domain.

    Args:
        target_run_id: the run whose seed domain we want to enrich.
        out_root: directory containing all run subdirectories.
        host_mode: ``"registrable"`` treats subdomains as same-site (default,
            matching the crawler's default). ``"strict"`` requires an exact
            host match.

    Returns:
        :class:`OrphanDiscovery` listing all URLs known to sibling runs that
        match the target seed's domain and are *not* already present in the
        target run's pages table.

    Raises:
        FileNotFoundError: if the target run's db doesn't exist.
        ValueError: if the target run's db has no ``seed`` meta row.
    """
    target_dir = out_root / target_run_id
    target_db = target_dir / "db.sqlite"
    if not target_db.exists():
        raise FileNotFoundError(f"target run not found: {target_db}")

    target_seed = _read_meta_seed(target_db)
    if not target_seed:
        raise ValueError(f"target run {target_run_id!r} has no 'seed' in meta")

    target_urls = set(_read_pages_urls(target_db))

    candidates: dict[str, list[str]] = {}
    scanned: list[str] = []

    if out_root.exists():
        for child in sorted(out_root.iterdir()):
            if not child.is_dir() or child.name == target_run_id:
                continue
            sibling_db = child / "db.sqlite"
            if not sibling_db.exists():
                continue
            scanned.append(child.name)
            for url in _read_pages_urls(sibling_db):
                if url in target_urls:
                    continue
                if not same_site(url, target_seed, host_mode):
                    continue
                candidates.setdefault(url, []).append(child.name)

    by_source: dict[str, list[str]] = {}
    for url, sources in candidates.items():
        for src in sources:
            by_source.setdefault(src, []).append(url)

    return OrphanDiscovery(
        target_seed=target_seed,
        scanned_runs=tuple(scanned),
        candidates=tuple(sorted(candidates.keys())),
        by_source={k: tuple(sorted(v)) for k, v in by_source.items()},
        already_known=len(target_urls),
    )


async def import_orphans_into_store(store, candidates) -> int:
    """Enqueue each candidate URL at depth=0 via the store. Returns count newly enqueued."""
    new = 0
    for url in candidates:
        pid = await store.enqueue(url, depth=0)
        if pid is not None:
            new += 1
    return new
