"""Unit tests for chat translation target resolution, batching, and budget cap."""

import hashlib
from unittest.mock import AsyncMock, patch

import pytest

from amc.chat_translation import (
    LANGUAGE_LABELS,
    TARGET_CODES,
    reset_translation_budget_cache,
    resolve_chat_target,
    resolve_target,
    translate_texts,
)
from amc.models import ChatTranslation


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_language_labels_cover_all_targets_and_preserve_settings_labels():
    assert set(TARGET_CODES) == {
        "en",
        "id",
        "zh-hans",
        "ms",
        "th",
        "vi",
        "tl",
        "ja",
        "ko",
        "ru",
    }
    for code in TARGET_CODES:
        assert code in LANGUAGE_LABELS
        assert LANGUAGE_LABELS[code]
    # dashboard_settings_routes depends on these exact labels.
    assert LANGUAGE_LABELS["en"] == "English"
    assert LANGUAGE_LABELS["zh-hans"] == "Simplified Chinese"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("en", "en"),
        ("en-gb", "en"),
        ("en-us", "en"),
        ("en_GB", "en"),
        ("id", "id"),
        ("id-id", "id"),
        ("zh", "zh-hans"),
        ("zh-hans", "zh-hans"),
        ("zh-cn", "zh-hans"),
        ("ms", "ms"),
        ("ms-my", "ms"),
        ("ms_MY", "ms"),
        ("th", "th"),
        ("th-th", "th"),
        ("vi", "vi"),
        ("vi-vn", "vi"),
        ("tl", "tl"),
        ("tl-ph", "tl"),
        ("fil", "tl"),
        ("fil-ph", "tl"),
        ("ja", "ja"),
        ("ja-jp", "ja"),
        ("ko", "ko"),
        ("ko-kr", "ko"),
        (None, "en"),
        ("", "en"),
        ("xx", "en"),
        # Backward-compatible: resolve_target does not return "off" by default.
        ("off", "en"),
        ("none", "en"),
    ],
)
def test_resolve_target_mappings(raw, expected):
    assert resolve_target(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("off", "off"),
        ("OFF", "off"),
        ("none", "off"),
        (" None ", "off"),
        ("ms-my", "ms"),
        ("fil", "tl"),
        ("ja-jp", "ja"),
        ("ko-kr", "ko"),
        ("unknown", "en"),
        (None, "en"),
    ],
)
def test_resolve_chat_target_allows_off(raw, expected):
    assert resolve_chat_target(raw) == expected
    assert resolve_target(raw, allow_off=True) == expected


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_translate_texts_off_bypasses_llm_and_db():
    with (
        patch("amc.chat_translation._load_cached", new=AsyncMock()) as load_cached,
        patch("amc.chat_translation._call_llm", new=AsyncMock()) as llm,
    ):
        result = await translate_texts(["Halo dunia"], "off")
    assert result == {}
    load_cached.assert_not_awaited()
    llm.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_translate_texts_processes_50_uncached_messages_newest_first():
    reset_translation_budget_cache()
    messages = [f"pesan-{i:02d}" for i in range(1, 51)]
    hashes = [_hash(m) for m in messages]
    calls: list[list[str]] = []

    async def fake_llm(batch: list[str], target: str):
        assert target == "en"
        calls.append(list(batch))
        return {idx: ("id", f"tr:{text}") for idx, text in enumerate(batch, start=1)}

    try:
        with patch("amc.chat_translation._call_llm", side_effect=fake_llm):
            result = await translate_texts(messages, "en")

        assert len(calls) == 4
        # Chunks are newest-first (15 items each), so newest 15 are in chunk 0.
        assert calls[0] == list(reversed(messages[35:]))
        assert calls[1] == list(reversed(messages[20:35]))
        assert calls[2] == list(reversed(messages[5:20]))
        assert calls[3] == list(reversed(messages[:5]))
        assert len(result) == 50
        for msg in messages:
            assert result[msg].text == f"tr:{msg}"
            assert result[msg].translated is True
    finally:
        await ChatTranslation.objects.filter(source_hash__in=hashes).adelete()
        reset_translation_budget_cache()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_translate_texts_prioritizes_newest_when_budget_remaining_is_small():
    reset_translation_budget_cache()
    messages = [f"cap-msg-{i:02d}" for i in range(1, 51)]
    hashes = [_hash(m) for m in messages]
    calls: list[list[str]] = []

    async def fake_llm(batch: list[str], target: str):
        calls.append(list(batch))
        return {idx: ("id", f"tr:{text}") for idx, text in enumerate(batch, start=1)}

    try:
        with (
            patch("amc.chat_translation.DAILY_TRANSLATION_CAP", 100),
            patch(
                "amc.chat_translation.outbound_translations_today",
                new=AsyncMock(return_value=90),
            ),
            patch("amc.chat_translation._call_llm", side_effect=fake_llm),
        ):
            result = await translate_texts(messages, "en")

        assert len(calls) == 1
        assert calls[0] == list(reversed(messages[40:]))
        assert set(result.keys()) == set(messages[40:])
    finally:
        await ChatTranslation.objects.filter(source_hash__in=hashes).adelete()
        reset_translation_budget_cache()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_translate_texts_cached_only_skips_llm_and_returns_cached():
    hashes = [_hash("Sudah ada"), _hash("Belum ada")]
    await ChatTranslation.objects.acreate(
        source_hash=hashes[0],
        source_language="id",
        language="en",
        text="Already cached",
        model="test-model",
    )
    try:
        with patch("amc.chat_translation._call_llm", new=AsyncMock()) as llm:
            result = await translate_texts(
                ["Sudah ada", "Belum ada"], "en", cached_only=True
            )
        llm.assert_not_awaited()
        assert list(result.keys()) == ["Sudah ada"]
        assert result["Sudah ada"].text == "Already cached"
    finally:
        await ChatTranslation.objects.filter(source_hash__in=hashes).adelete()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_translate_texts_deduplicates_concurrent_inflight_calls():
    import asyncio

    reset_translation_budget_cache()
    text = "Concurrent line"
    h = _hash(text)
    calls = 0

    async def fake_llm(batch: list[str], target: str):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return {idx: ("en", f"{target}:{item}") for idx, item in enumerate(batch, start=1)}

    try:
        with patch("amc.chat_translation._call_llm", side_effect=fake_llm):
            res1, res2 = await asyncio.gather(
                translate_texts([text], "ru"),
                translate_texts([text], "ru"),
            )
        assert calls == 1
        assert res1[text].text == "ru:Concurrent line"
        assert res2[text].text == "ru:Concurrent line"
    finally:
        await ChatTranslation.objects.filter(source_hash=h).adelete()
        reset_translation_budget_cache()
