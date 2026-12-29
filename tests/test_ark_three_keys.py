# -*- coding: utf-8 -*-
from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import rss_ingest
import task_alerts
from tools.github_runtime_preflight import validate_ark_keys


class _FakeLLMResponse:
    def __init__(self, status_code: int = 200, text: str = "", payload: dict | None = None):
        self.status_code = status_code
        self.text = text
        self._payload = payload

    def json(self):
        if self._payload is not None:
            return self._payload
        if self.text:
            return json.loads(self.text)
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": '{"action":"pass","reason":"低价值","title_zh":"标题","summary":"摘要","keywords":[]}'
                    },
                }
            ]
        }


@pytest.fixture(autouse=True)
def _reset_ark_runtime_state():
    rss_ingest._PROVIDER_KEY_ROTATION_INDEX.clear()
    rss_ingest._PROVIDER_QUOTA_EXHAUSTED_KEYS.clear()
    rss_ingest.reset_llm_usage_stats()
    yield
    rss_ingest._PROVIDER_KEY_ROTATION_INDEX.clear()
    rss_ingest._PROVIDER_QUOTA_EXHAUSTED_KEYS.clear()
    rss_ingest.reset_llm_usage_stats()


def _configure_ark(monkeypatch, keys: tuple[str, str, str], *, retries: int = 3) -> None:
    monkeypatch.setattr(rss_ingest.config, "ARK_API_KEY", keys[0], raising=False)
    monkeypatch.setattr(rss_ingest.config, "ARK_API_KEY_2", keys[1], raising=False)
    monkeypatch.setattr(rss_ingest.config, "ARK_API_KEY_3", keys[2], raising=False)
    monkeypatch.setattr(
        rss_ingest.config,
        "ARK_BASE_URL",
        "https://ark.cn-beijing.volces.com/api/coding/v3",
        raising=False,
    )
    monkeypatch.setattr(rss_ingest.config, "ARK_MODEL", "ark-code-latest", raising=False)
    monkeypatch.setattr(rss_ingest.config, "ARK_RETRIES", retries, raising=False)
    monkeypatch.setattr(rss_ingest.config, "ARK_PARSE_RETRIES", 1, raising=False)
    monkeypatch.setattr(rss_ingest.config, "ARK_DISABLE_THINKING", True, raising=False)
    rss_ingest._PROVIDER_KEY_ROTATION_INDEX.clear()
    rss_ingest._PROVIDER_QUOTA_EXHAUSTED_KEYS.clear()
    rss_ingest.reset_llm_usage_stats()


def _sample_article(idx: int = 1) -> dict:
    return {
        "title": f"sample-{idx}",
        "content": "article body",
        "link": f"https://example.com/{idx}",
        "source": "src",
    }


def test_three_ark_keys_round_robin_evenly(monkeypatch):
    _configure_ark(monkeypatch, ("fake-ark-1", "fake-ark-2", "fake-ark-3"))
    seen_auth: list[str] = []

    def fake_post(*args, headers=None, **kwargs):
        seen_auth.append(headers["Authorization"])
        return _FakeLLMResponse()

    monkeypatch.setattr(rss_ingest, "_http_post", fake_post)

    assert rss_ingest.ark_api_keys_source() == ["fake-ark-1", "fake-ark-2", "fake-ark-3"]
    for i in range(9):
        res = rss_ingest.analyze_with_ark_prompt(_sample_article(i), "screen prompt")
        assert res["action"] == "pass"

    assert seen_auth == [
        "Bearer fake-ark-1",
        "Bearer fake-ark-2",
        "Bearer fake-ark-3",
    ] * 3


def test_quota_exhausted_key_hit_once_and_remaining_two_split_evenly(monkeypatch):
    # Case 1: Key 1 monthly quota exhausted -> hit once, remaining 10 requests split 5 / 5 across Key 2 and Key 3.
    _configure_ark(monkeypatch, ("fake-ark-1", "fake-ark-2", "fake-ark-3"), retries=3)
    sleeps: list[float] = []
    monkeypatch.setattr(rss_ingest.time, "sleep", lambda sec: sleeps.append(sec))

    seen_case1: list[str] = []
    quota_429_monthly = (
        '{"error":{"code":"AccountQuotaExceeded",'
        '"message":"You have exceeded the monthly usage quota. It will reset at 2027-01-12 00:00:00 +0800 CST."}}'
    )

    def fake_post_case1(*args, headers=None, **kwargs):
        auth = headers["Authorization"]
        seen_case1.append(auth)
        if auth == "Bearer fake-ark-1":
            return _FakeLLMResponse(429, quota_429_monthly)
        return _FakeLLMResponse(200)

    monkeypatch.setattr(rss_ingest, "_http_post", fake_post_case1)

    for i in range(10):
        res = rss_ingest.analyze_with_ark_prompt(_sample_article(i), "screen prompt")
        assert res["action"] == "pass"

    counts1 = Counter(seen_case1)
    assert counts1["Bearer fake-ark-1"] == 1
    assert counts1["Bearer fake-ark-2"] == 5
    assert counts1["Bearer fake-ark-3"] == 5
    assert sleeps == []

    # Case 2: Key 2 (middle slot) 5-hour quota exhausted -> hit once, remaining 10 requests split 5 / 5 across Key 1 and Key 3.
    _configure_ark(monkeypatch, ("fake-ark-a", "fake-ark-b", "fake-ark-c"), retries=3)
    seen_case2: list[str] = []
    quota_429_5h = (
        '{"error":{"code":"AccountQuotaExceeded",'
        '"message":"You have exceeded the 5-hour usage quota. It will reset at 2026-12-29 20:00:00 +0800 CST."}}'
    )

    def fake_post_case2(*args, headers=None, **kwargs):
        auth = headers["Authorization"]
        seen_case2.append(auth)
        if auth == "Bearer fake-ark-b":
            return _FakeLLMResponse(429, quota_429_5h)
        return _FakeLLMResponse(200)

    monkeypatch.setattr(rss_ingest, "_http_post", fake_post_case2)

    for i in range(10):
        res = rss_ingest.analyze_with_ark_prompt(_sample_article(i), "screen prompt")
        assert res["action"] == "pass"

    counts2 = Counter(seen_case2)
    assert counts2["Bearer fake-ark-b"] == 1
    assert counts2["Bearer fake-ark-a"] == 5
    assert counts2["Bearer fake-ark-c"] == 5
    assert sleeps == []


def test_ordinary_rate_limit_429_still_retries_with_backoff_and_keeps_key_in_rotation(monkeypatch):
    _configure_ark(monkeypatch, ("fake-ark-1", "fake-ark-2", "fake-ark-3"), retries=3)
    sleeps: list[float] = []
    monkeypatch.setattr(rss_ingest.time, "sleep", lambda sec: sleeps.append(sec))

    seen_auth: list[str] = []

    def fake_post(*args, headers=None, **kwargs):
        auth = headers["Authorization"]
        seen_auth.append(auth)
        if len(seen_auth) == 1:
            return _FakeLLMResponse(429, '{"error":{"message":"Too Many Requests"}}')
        return _FakeLLMResponse(200)

    monkeypatch.setattr(rss_ingest, "_http_post", fake_post)

    for i in range(4):
        res = rss_ingest.analyze_with_ark_prompt(_sample_article(i), "screen prompt")
        assert res["action"] == "pass"

    # Call 1 starts on key-1 (429), sleeps 1.2s, retries on key-2 (200).
    # Subsequent calls continue rotating across key-2, key-3, and key-1 (key-1 was NOT demoted).
    assert sleeps == [pytest.approx(1.2)]
    assert "Bearer fake-ark-3" in seen_auth
    assert seen_auth.count("Bearer fake-ark-1") == 2


def test_all_keys_quota_exhausted_still_fails_and_notifies_without_extra_backoff(monkeypatch):
    _configure_ark(monkeypatch, ("fake-ark-1", "fake-ark-2", "fake-ark-3"), retries=10)
    sleeps: list[float] = []
    notifications: list[tuple[str, str]] = []
    monkeypatch.setattr(rss_ingest.time, "sleep", lambda sec: sleeps.append(sec))
    monkeypatch.setattr(
        rss_ingest,
        "notify_rate_limit",
        lambda provider, detail: notifications.append((provider, detail)),
    )

    seen_auth: list[str] = []
    quota_429_weekly = (
        '{"error":{"code":"AccountQuotaExceeded",'
        '"message":"You have exceeded the weekly usage quota."}}'
    )

    def fake_post(*args, headers=None, **kwargs):
        seen_auth.append(headers["Authorization"])
        return _FakeLLMResponse(429, quota_429_weekly)

    monkeypatch.setattr(rss_ingest, "_http_post", fake_post)

    first = rss_ingest.analyze_with_ark_prompt(_sample_article(1), "screen prompt")
    assert first["categories"] == ["调用异常"]
    assert "rate_limit:" in first["summary"]
    assert "AccountQuotaExceeded" in first["summary"]
    assert len(seen_auth) == 3
    assert set(seen_auth) == {"Bearer fake-ark-1", "Bearer fake-ark-2", "Bearer fake-ark-3"}
    assert sleeps == []
    assert len(notifications) == 1

    # Subsequent item in the same run must also fail cleanly and never silently succeed.
    second = rss_ingest.analyze_with_ark_prompt(_sample_article(2), "screen prompt")
    assert second["categories"] == ["调用异常"]
    assert "AccountQuotaExceeded" in second["summary"]
    assert sleeps == []


def test_two_keys_without_third_key_preserves_behavior_and_demotes_quota_exhausted_key(monkeypatch):
    # Verify config.ARK_API_KEY_3 defaults to empty string when unset.
    for key in ("ARK_API_KEY", "ARK_API_KEY_2", "ARK_API_KEY_3"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RSS_INGEST_SKIP_LOCAL_ENV", "true")
    import config as cfg_module

    importlib.reload(cfg_module)
    assert cfg_module.ARK_API_KEY_3 == ""

    _configure_ark(monkeypatch, ("fake-two-1", "fake-two-2", ""), retries=3)
    sleeps: list[float] = []
    monkeypatch.setattr(rss_ingest.time, "sleep", lambda sec: sleeps.append(sec))
    assert rss_ingest.ark_api_keys_source() == ["fake-two-1", "fake-two-2"]

    seen_auth: list[str] = []
    exhaust_first = False

    def fake_post(*args, headers=None, **kwargs):
        auth = headers["Authorization"]
        seen_auth.append(auth)
        if exhaust_first and auth == "Bearer fake-two-1":
            return _FakeLLMResponse(
                429,
                '{"error":{"code":"AccountQuotaExceeded","message":"5-hour usage quota"}}',
            )
        return _FakeLLMResponse(
            200,
            payload={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": '{"action":"pass","reason":"低价值","title_zh":"标题","summary":"摘要","keywords":[]}'
                        },
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 10},
            },
        )

    monkeypatch.setattr(rss_ingest, "_http_post", fake_post)

    for i in range(4):
        assert rss_ingest.analyze_with_ark_prompt(_sample_article(i), "screen prompt")["action"] == "pass"
    assert seen_auth == [
        "Bearer fake-two-1",
        "Bearer fake-two-2",
        "Bearer fake-two-1",
        "Bearer fake-two-2",
    ]

    exhaust_first = True
    seen_auth.clear()
    for i in range(4):
        assert rss_ingest.analyze_with_ark_prompt(_sample_article(10 + i), "screen prompt")["action"] == "pass"
    assert seen_auth == [
        "Bearer fake-two-1",
        "Bearer fake-two-2",
        "Bearer fake-two-2",
        "Bearer fake-two-2",
        "Bearer fake-two-2",
    ]
    assert sleeps == []
    summary_line = rss_ingest.format_llm_usage_summary()
    assert "key1_calls=2" in summary_line
    assert "key2_calls=6" in summary_line
    assert "key3_calls" not in summary_line


def test_multithreaded_30_concurrency_balances_remaining_keys_after_quota_exceeded(monkeypatch):
    _configure_ark(monkeypatch, ("fake-mt-1", "fake-mt-2", "fake-mt-3"), retries=3)
    monkeypatch.setattr(rss_ingest.time, "sleep", lambda *a, **k: None)

    lock = threading.Lock()
    wave1_seen: list[str] = []
    wave2_seen: list[str] = []
    in_wave2 = False
    barrier = threading.Barrier(30)

    quota_429 = '{"error":{"code":"AccountQuotaExceeded","message":"monthly usage quota"}}'
    ok_payload = {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "content": '{"action":"pass","reason":"低价值","title_zh":"标题","summary":"摘要","keywords":[]}'
                },
            }
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 30,
            "prompt_tokens_details": {"cached_tokens": 40},
        },
    }

    def fake_post(*args, headers=None, **kwargs):
        auth = headers["Authorization"]
        with lock:
            if in_wave2:
                wave2_seen.append(auth)
            else:
                wave1_seen.append(auth)
        if auth == "Bearer fake-mt-1":
            return _FakeLLMResponse(429, quota_429)
        return _FakeLLMResponse(200, payload=ok_payload)

    monkeypatch.setattr(rss_ingest, "_http_post", fake_post)

    def run_wave1(idx: int):
        barrier.wait(timeout=5)
        return rss_ingest.analyze_with_ark_prompt(_sample_article(idx), "screen prompt")

    with ThreadPoolExecutor(max_workers=30) as pool:
        results1 = list(pool.map(run_wave1, range(30)))
    assert all(r["action"] == "pass" for r in results1)

    in_wave2 = True
    with ThreadPoolExecutor(max_workers=30) as pool:
        results2 = list(
            pool.map(
                lambda idx: rss_ingest.analyze_with_ark_prompt(_sample_article(100 + idx), "screen prompt"),
                range(60),
            )
        )
    assert all(r["action"] == "pass" for r in results2)

    # After wave 1 marks key-1 exhausted, wave 2 (60 concurrent calls across 30 threads) must never touch key-1.
    wave2_counts = Counter(wave2_seen)
    assert wave2_counts["Bearer fake-mt-1"] == 0
    assert wave2_counts["Bearer fake-mt-2"] == 30
    assert wave2_counts["Bearer fake-mt-3"] == 30

    total_counts = Counter(wave1_seen) + wave2_counts
    assert total_counts["Bearer fake-mt-2"] == 45
    assert total_counts["Bearer fake-mt-3"] == 45

    usage_line = rss_ingest.format_llm_usage_summary()
    assert "calls=90" in usage_line
    assert "input_tokens=9000" in usage_line
    assert "output_tokens=2700" in usage_line
    assert "cached_tokens=3600" in usage_line
    assert "key1_calls=0" in usage_line
    assert "key2_calls=45" in usage_line
    assert "key3_calls=45" in usage_line


def test_preflight_validates_three_distinct_keys_and_rejects_duplicates():
    calls: list[str] = []

    class OkResponse:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "OK"}}]}

    def post(url, *, headers, json, timeout):
        calls.append(headers["Authorization"])
        return OkResponse()

    env = {
        "ARK_API_KEY": "secret-alpha",
        "ARK_API_KEY_2": "secret-beta",
        "ARK_API_KEY_3": "secret-gamma",
    }
    assert validate_ark_keys(env, post=post) == (
        "ARK_API_KEY",
        "ARK_API_KEY_2",
        "ARK_API_KEY_3",
    )
    assert calls == [
        "Bearer secret-alpha",
        "Bearer secret-beta",
        "Bearer secret-gamma",
    ]

    dup_1_3 = {
        "ARK_API_KEY": "same-secret-val",
        "ARK_API_KEY_2": "different-secret",
        "ARK_API_KEY_3": "same-secret-val",
    }
    with pytest.raises(RuntimeError, match=r"ARK_API_KEY and ARK_API_KEY_3 must be distinct") as exc1:
        validate_ark_keys(dup_1_3, post=post)
    assert "same-secret-val" not in str(exc1.value)

    dup_2_3 = {
        "ARK_API_KEY": "first-secret",
        "ARK_API_KEY_2": "dup-two-three",
        "ARK_API_KEY_3": "dup-two-three",
    }
    with pytest.raises(RuntimeError, match=r"ARK_API_KEY_2 and ARK_API_KEY_3 must be distinct") as exc2:
        validate_ark_keys(dup_2_3, post=post)
    assert "dup-two-three" not in str(exc2.value)


def test_preflight_allows_partial_quota_exhausted_and_reports_which_key(capsys):
    class Resp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def json(self):
            return self._body

    def post_one_exhausted(url, *, headers, json, timeout):
        if headers["Authorization"] == "Bearer secret-slot-1":
            return Resp(429, {"error": {"code": "AccountQuotaExceeded", "message": "monthly usage quota"}})
        return Resp(200, {"choices": [{"message": {"content": "OK"}}]})

    env = {
        "ARK_API_KEY": "secret-slot-1",
        "ARK_API_KEY_2": "secret-slot-2",
        "ARK_API_KEY_3": "secret-slot-3",
    }
    healthy = validate_ark_keys(env, post=post_one_exhausted)
    out = capsys.readouterr().out
    assert healthy == ("ARK_API_KEY_2", "ARK_API_KEY_3")
    assert "ARK_API_KEY" in out
    assert "AccountQuotaExceeded" in out
    for secret in env.values():
        assert secret not in out

    # If ALL configured keys are quota-exhausted, preflight must fail.
    def post_all_exhausted(url, *, headers, json, timeout):
        return Resp(429, {"error": {"code": "AccountQuotaExceeded", "message": "monthly usage quota"}})

    with pytest.raises(RuntimeError, match=r"AccountQuotaExceeded") as exc:
        validate_ark_keys(env, post=post_all_exhausted)
    err_text = str(exc.value)
    assert "ARK_API_KEY" in err_text
    assert "ARK_API_KEY_2" in err_text
    assert "ARK_API_KEY_3" in err_text
    for secret in env.values():
        assert secret not in err_text


@pytest.mark.parametrize(
    "bad_status,bad_code,expected_match",
    [
        (401, "AuthenticationError", r"ARK_API_KEY_3 failed: HTTP 401 AuthenticationError"),
        (403, "Forbidden", r"ARK_API_KEY_3 failed: HTTP 403 Forbidden"),
        (400, "InvalidSubscription", r"ARK_API_KEY_3 failed: HTTP 400 InvalidSubscription"),
    ],
)
def test_preflight_still_fails_on_401_403_or_invalid_subscription_even_with_other_healthy_keys(
    bad_status: int,
    bad_code: str,
    expected_match: str,
):
    class Resp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def json(self):
            return self._body

    def post(url, *, headers, json, timeout):
        auth = headers["Authorization"]
        if auth == "Bearer secret-k1":
            return Resp(429, {"error": {"code": "AccountQuotaExceeded"}})
        if auth == "Bearer secret-k2":
            return Resp(200, {"choices": [{"message": {"content": "OK"}}]})
        return Resp(bad_status, {"error": {"code": bad_code}})

    env = {
        "ARK_API_KEY": "secret-k1",
        "ARK_API_KEY_2": "secret-k2",
        "ARK_API_KEY_3": "secret-k3",
    }
    with pytest.raises(RuntimeError, match=expected_match) as exc:
        validate_ark_keys(env, post=post)
    for secret in env.values():
        assert secret not in str(exc.value)


def test_main_logs_per_run_token_usage_by_key_slot_and_counts_missing_usage_separately(
    monkeypatch, capsys
):
    secrets = ("fake-secret-key-alpha", "fake-secret-key-beta", "fake-secret-key-gamma")
    _configure_ark(monkeypatch, secrets, retries=2)
    monkeypatch.setattr(rss_ingest.config, "LLM_PROVIDER", "ark", raising=False)
    monkeypatch.setattr(rss_ingest.config, "SCREEN_PROVIDER", "", raising=False)
    monkeypatch.setattr(rss_ingest.config, "LLM_CONCURRENCY", 1, raising=False)
    monkeypatch.setattr(rss_ingest.config, "FEISHU_APP_ID", "app", raising=False)
    monkeypatch.setattr(rss_ingest.config, "FEISHU_APP_SECRET", "secret", raising=False)
    monkeypatch.setattr(rss_ingest.config, "FEISHU_APP_TOKEN", "app-token", raising=False)
    monkeypatch.setattr(rss_ingest.config, "FEISHU_NEWS_TABLE_ID", "news", raising=False)
    monkeypatch.setattr(rss_ingest.config, "FEISHU_RSS_TABLE_ID", "rss", raising=False)
    monkeypatch.setattr(rss_ingest.config, "FEISHU_FILTERED_TABLE_ID", "", raising=False)
    monkeypatch.setattr(rss_ingest.config, "FEISHU_KEYWORD_TABLE_ID", "", raising=False)
    monkeypatch.setattr(rss_ingest.config, "ENABLE_SECONDARY_SYNC", False, raising=False)
    monkeypatch.setattr(rss_ingest, "ENABLE_TEXT_DEDUP", False, raising=False)
    monkeypatch.setattr(rss_ingest, "get_tenant_access_token", lambda *args: "tenant")
    monkeypatch.setattr(
        rss_ingest,
        "load_local_prompt_sections",
        lambda: {
            "keyword_name_blocklist": set(),
            "keyword_blocklist": [],
            "triage_prompt": "",
            "screen_prompt": "screen prompt",
            "summarize_prompt": "summary prompt",
            "path": "test",
        },
    )
    monkeypatch.setattr(
        rss_ingest,
        "list_bitable_records",
        lambda *args, **kwargs: [
            {"record_id": "source-1", "fields": {"enabled": True, "feed_url": "https://example.com/rss"}}
        ],
    )
    monkeypatch.setattr(rss_ingest, "prefetch_recent_item_keys_with_retries", lambda *args: set())
    monkeypatch.setattr(rss_ingest, "update_source_record_fields", lambda *args, **kwargs: True)

    queue = [
        {
            "source_id": "source-1",
            "item_key": f"item-{idx}",
            "entry_ts": idx,
            "entry_ts_ms": idx * 1000,
            "from_failed": False,
            "article": _sample_article(idx),
        }
        for idx in (1, 2, 3)
    ]
    source_states = {
        "source-1": {
            "source": {"record_id": "source-1", "name": "src", "feed_url": "https://example.com/rss"},
            "now_ms": 5000,
            "latest_pub_ms": 3000,
            "latest_key": "item-3",
            "updated_failed_items": [],
            "retired_failed_items": [],
            "new_count": 0,
            "watch_state": None,
        }
    }
    monkeypatch.setattr(
        rss_ingest,
        "split_sources_and_queue",
        lambda *args, **kwargs: (
            queue,
            source_states,
            {
                "queue_total": 3,
                "sources_processed": 1,
                "sources_skipped": 0,
                "sources_failed": 0,
                "entries_fetched": 3,
            },
        ),
    )

    pass_msg = {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "content": '{"action":"pass","reason":"低价值","title_zh":"标题","summary":"摘要","keywords":[]}'
                },
            }
        ]
    }

    def fake_post(*args, headers=None, **kwargs):
        auth = headers["Authorization"]
        if auth == f"Bearer {secrets[0]}":
            return _FakeLLMResponse(
                200,
                payload={
                    **pass_msg,
                    "usage": {
                        "prompt_tokens": 120,
                        "completion_tokens": 30,
                        "total_tokens": 150,
                        "prompt_tokens_details": {"cached_tokens": 50},
                    },
                },
            )
        if auth == f"Bearer {secrets[1]}":
            return _FakeLLMResponse(
                200,
                payload={
                    **pass_msg,
                    "usage": {
                        "prompt_tokens": 200,
                        "completion_tokens": 45,
                        "total_tokens": 245,
                        "prompt_tokens_details": {"cached_tokens": 80},
                    },
                },
            )
        # Third key returns HTTP 200 without usage field.
        return _FakeLLMResponse(200, payload=dict(pass_msg))

    monkeypatch.setattr(rss_ingest, "_http_post", fake_post)

    assert rss_ingest.main() == 0
    out = capsys.readouterr().out
    usage_lines = [line for line in out.splitlines() if line.startswith("[Usage] ")]
    assert len(usage_lines) == 1
    usage_line = usage_lines[0]

    fields = dict(re.findall(r"\b([a-z0-9_]+)=([a-z0-9]+)\b", usage_line))
    assert fields["calls"] == "3"
    assert fields["usage_ok"] == "2"
    assert fields["usage_missing"] == "1"
    assert fields["input_tokens"] == "320"
    assert fields["output_tokens"] == "75"
    assert fields["cached_tokens"] == "130"

    assert fields["key1_calls"] == "1"
    assert fields["key1_usage_missing"] == "0"
    assert fields["key1_input_tokens"] == "120"
    assert fields["key1_output_tokens"] == "30"
    assert fields["key1_cached_tokens"] == "50"

    assert fields["key2_calls"] == "1"
    assert fields["key2_usage_missing"] == "0"
    assert fields["key2_input_tokens"] == "200"
    assert fields["key2_output_tokens"] == "45"
    assert fields["key2_cached_tokens"] == "80"

    assert fields["key3_calls"] == "1"
    assert fields["key3_usage_missing"] == "1"
    assert fields["key3_input_tokens"] == "0"
    assert fields["key3_output_tokens"] == "0"
    assert fields["key3_cached_tokens"] == "0"

    # Must never expose raw keys or hash fingerprints.
    for secret in secrets:
        assert secret not in out
        for algo in (hashlib.md5, hashlib.sha1, hashlib.sha256):
            assert algo(secret.encode("utf-8")).hexdigest()[:8] not in out

    # Must not confuse task_alerts error excerpt extraction.
    sample_failed_log = "[Feishu] create record error: HTTP 502\n" + usage_line
    assert "[Usage]" not in task_alerts._clean_error_excerpt(sample_failed_log)


def test_workflows_and_env_example_wire_ark_api_key_3():
    rss_workflow = (ROOT / ".github/workflows/rss-ingest.yml").read_text(encoding="utf-8")
    alias_workflow = (ROOT / ".github/workflows/keyword-alias-daily.yml").read_text(encoding="utf-8")
    env_example = (ROOT / "rss-ingest-local.env.example").read_text(encoding="utf-8")

    assert rss_workflow.count("ARK_API_KEY_3: ${{ secrets.ARK_API_KEY_3 }}") == 2
    assert alias_workflow.count("ARK_API_KEY_3: ${{ secrets.ARK_API_KEY_3 }}") == 1
    assert "ARK_API_KEY_3 =" in env_example
