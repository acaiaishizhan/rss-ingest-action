import json
import threading
import config
import rss_ingest


def test_disable_feishu_keyword_table_skips_feishu_calls(monkeypatch):
    monkeypatch.setattr(config, "FEISHU_KEYWORD_TABLE_ID", "tblKeywordFull")
    monkeypatch.setattr(config, "ENABLE_FEISHU_KEYWORD_TABLE", False)
    called = []
    monkeypatch.setattr(rss_ingest, "list_bitable_records", lambda *a, **kw: called.append(1))
    assert rss_ingest.prefetch_keyword_index_for_ingest("tok") == {}
    assert rss_ingest.ensure_keyword_records([{"name": "OpenAI", "type": "org"}], "tok", {}, threading.Lock()) == []
    assert called == []


def test_dedup_alias_snapshot_merges_d1_keyword_snapshot(tmp_path, monkeypatch):
    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({"version": "v1", "groups": [{"group_id": "g1", "canonical": "NVIDIA", "aliases": ["英伟达"]}]}), encoding="utf-8")
    snap = tmp_path / "keyword_snapshot.json"
    snap.write_text(json.dumps({
        "schema_version": 2,
        "generated_at": "2026-11-21T06:00:00Z",
        "entry_count": 2,
        "entries": [
            {"record_id": "kw_1", "canonical_name": "Anthropic", "type": "org", "aliases": ["Anthropic AI", "Claude母公司"]},
            {"record_id": "kw_2", "canonical_name": "SoloWord", "type": "topic", "aliases": []},
        ],
    }), encoding="utf-8")
    monkeypatch.setattr(config, "LOCAL_DEDUP_ALIAS_GROUPS_PATH", str(seed))
    monkeypatch.setattr(config, "KEYWORD_SNAPSHOT_PATH", str(snap))
    loaded = rss_ingest.load_dedup_alias_snapshot()
    store = rss_ingest.DedupCandidateStore(alias_snapshot=loaded)
    store.add("k1", "Anthropic 发布新模型", "摘要", "Claude母公司")
    hits = store.select_candidates(keywords=["Anthropic AI"])
    assert len(hits) == 1
    assert hits[0].item_key == "k1"
