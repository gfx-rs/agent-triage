import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from agent_docs import config, fetch

from triage import docs


def test_the_store(tmp_path, monkeypatch):
    cfg = SimpleNamespace(var=tmp_path, docs_hours=24)
    listed = [config.Doc("a", "A"), config.Doc("b", "B")]
    monkeypatch.setattr(config, "load", lambda: listed)
    monkeypatch.setattr(fetch, "_pool", lambda: ThreadPoolExecutor(1))
    monkeypatch.setattr(fetch, "_state", lambda doc: "s")
    texts = {"a": "x"}
    monkeypatch.setattr(fetch, "fetch", lambda doc: ("v", {"f.txt": texts[doc.name]}))
    now = datetime.now(UTC)
    assert docs.stale(cfg, now) and docs.stored(tmp_path) == {}
    assert docs.build(cfg) == ["b"]
    assert docs.stored(tmp_path) == {"a": ("v", "A")}
    # The refresh is due until each doc has a copy.
    assert docs.stale(cfg, now)
    texts["b"] = "y"
    assert docs.build(cfg) == [] and list(docs.stored(tmp_path)) == ["a", "b"]
    assert not docs.stale(cfg, now + timedelta(hours=23))
    assert docs.stale(cfg, now + timedelta(hours=25))
    # The copy of `b` has its old time after a fetch that failed.
    os.utime(tmp_path / "docs/b" / fetch.STATE, (0, 0))
    monkeypatch.setattr(fetch, "_state", lambda doc: "t")
    del texts["b"]
    assert docs.build(cfg) == ["b"] and docs.stale(cfg, now)
    # A doc that is in the store but no longer in the list is not offered.
    del listed[0]
    assert docs.stored(tmp_path) == {"b": ("v", "B")}
