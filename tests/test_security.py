import pytest

from ai_knowledge_bot.security import (
    extract_youtube_links,
    is_authorized,
    youtube_video_id,
)


def test_only_configured_user_is_authorized():
    assert is_authorized(42, "42")
    assert not is_authorized(43, "42")
    assert not is_authorized(42, None)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://youtu.be/abcdefghijk", "abcdefghijk"),
        ("https://www.youtube.com/watch?v=abcdefghijk&t=30", "abcdefghijk"),
        ("https://m.youtube.com/shorts/abcdefghijk", "abcdefghijk"),
    ],
)
def test_accepts_supported_youtube_urls(url, expected):
    assert youtube_video_id(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/watch?v=abcdefghijk",
        "http://youtube.com/watch?v=abcdefghijk",
        "https://youtube.com.evil.example/watch?v=abcdefghijk",
        "https://youtube.com/watch?v=short",
        "https://youtube.com/watch?v=abcdefghijk&v=zyxwvutsrqp",
        "file:///etc/passwd",
    ],
)
def test_rejects_untrusted_or_malformed_urls(url):
    with pytest.raises(ValueError):
        youtube_video_id(url)


def test_extracts_multiple_youtube_links_and_deduplicates():
    links = extract_youtube_links("Ввод https://youtu.be/abcdefghijk, затем youtube.com/watch?v=zyxwvutsrqp.")
    assert [youtube_video_id(link) for link in links] == ["abcdefghijk", "zyxwvutsrqp"]


def test_extract_rejects_non_youtube_links_even_when_youtube_is_also_present():
    with pytest.raises(ValueError):
        extract_youtube_links("https://youtu.be/abcdefghijk https://example.org")
