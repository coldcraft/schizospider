from pathlib import Path

import pytest

from schizospider.events import Bus
from schizospider.orphans import discover_orphans, import_orphans_into_store
from schizospider.store import QUEUED, Store


async def _make_run(out_root: Path, run_id: str, seed: str, urls: list[str]) -> None:
    """Build a real-schema run dir + db with the given seed and URLs."""
    db = out_root / run_id / "db.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    store = Store(db, seed_url=seed, host_mode="registrable", bus=Bus())
    await store.open()
    await store.set_meta("seed", seed)
    await store.set_meta("run_id", run_id)
    for url in urls:
        await store.enqueue(url, depth=0)
    await store.close()


async def test_discover_orphans_finds_urls_from_siblings(tmp_path: Path):
    out = tmp_path / "out"
    await _make_run(out, "target", "https://33-c.cc/", ["https://33-c.cc/"])
    await _make_run(
        out,
        "sib1",
        "https://sitcomtheory.org/",
        ["https://sitcomtheory.org/", "https://33-c.cc/Chapter_33"],
    )
    await _make_run(
        out,
        "sib2",
        "https://example.com/",
        ["https://example.com/", "https://example.com/page"],
    )

    result = discover_orphans("target", out)
    assert result.target_seed == "https://33-c.cc/"
    assert "https://33-c.cc/Chapter_33" in result.candidates
    # Already in target — must not be a candidate.
    assert "https://33-c.cc/" not in result.candidates
    # URL on an unrelated domain — must not be a candidate.
    assert "https://example.com/page" not in result.candidates
    assert "sib1" in result.scanned_runs
    assert "sib2" in result.scanned_runs
    assert "sib1" in result.by_source
    assert "sib2" not in result.by_source


async def test_discover_orphans_no_siblings(tmp_path: Path):
    out = tmp_path / "out"
    await _make_run(out, "target", "https://example.com/", ["https://example.com/"])
    result = discover_orphans("target", out)
    assert result.candidates == ()
    assert result.scanned_runs == ()


async def test_discover_orphans_missing_target(tmp_path: Path):
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(FileNotFoundError):
        discover_orphans("nonexistent", out)


async def test_discover_orphans_registrable_includes_subdomains(tmp_path: Path):
    out = tmp_path / "out"
    await _make_run(
        out,
        "target",
        "https://sitcomtheory.neocities.org/",
        ["https://sitcomtheory.neocities.org/"],
    )
    # Sibling sees a URL on the same subdomain AND one on a different subdomain
    # under the same registrable domain.
    await _make_run(
        out,
        "sib1",
        "https://elsewhere.com/",
        [
            "https://elsewhere.com/",
            "https://sitcomtheory.neocities.org/cereal",
            "https://other.neocities.org/page",
        ],
    )

    # Registrable-domain mode treats subdomains as same-site — both match.
    reg = discover_orphans("target", out, host_mode="registrable")
    assert "https://sitcomtheory.neocities.org/cereal" in reg.candidates
    assert "https://other.neocities.org/page" in reg.candidates

    # Strict mode requires exact host — only the same-host URL matches.
    strict = discover_orphans("target", out, host_mode="strict")
    assert "https://sitcomtheory.neocities.org/cereal" in strict.candidates
    assert "https://other.neocities.org/page" not in strict.candidates


async def test_discover_orphans_dedupes_across_siblings(tmp_path: Path):
    out = tmp_path / "out"
    await _make_run(out, "target", "https://t.test/", ["https://t.test/"])
    await _make_run(
        out, "a", "https://a.test/", ["https://a.test/", "https://t.test/orphan"]
    )
    await _make_run(
        out, "b", "https://b.test/", ["https://b.test/", "https://t.test/orphan"]
    )

    result = discover_orphans("target", out)
    # Each candidate URL appears at most once in the deduplicated list.
    assert result.candidates.count("https://t.test/orphan") == 1
    # Both siblings credited as sources.
    assert "https://t.test/orphan" in result.by_source["a"]
    assert "https://t.test/orphan" in result.by_source["b"]


async def test_import_orphans_enqueues_at_depth_zero_as_seed_domain(tmp_path: Path):
    out = tmp_path / "out"
    await _make_run(out, "target", "https://33-c.cc/", ["https://33-c.cc/"])
    await _make_run(
        out,
        "sib1",
        "https://sitcomtheory.org/",
        ["https://33-c.cc/Chapter_33", "https://33-c.cc/Other"],
    )

    result = discover_orphans("target", out)
    assert len(result.candidates) == 2

    db = out / "target" / "db.sqlite"
    store = Store(db, seed_url="https://33-c.cc/", host_mode="registrable", bus=Bus())
    await store.open()
    try:
        new = await import_orphans_into_store(store, result.candidates)
        assert new == 2
        # Re-running discovery should yield zero (everything's now in target).
        rediscover = discover_orphans("target", out)
        assert rediscover.candidates == ()
        # Re-importing the same set must not double-count.
        again = await import_orphans_into_store(store, result.candidates)
        assert again == 0

        pages = {p.url_canonical: p for p in await store.list_pages()}
        chapter = pages["https://33-c.cc/Chapter_33"]
        assert chapter.state == QUEUED
        assert chapter.depth == 0
        # Enqueued as on-domain because they ARE on the target's seed domain.
        assert chapter.is_seed_domain is True
    finally:
        await store.close()
