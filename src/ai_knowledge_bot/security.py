"""Fail-closed access and URL validation helpers."""

import re
from urllib.parse import parse_qs, urlsplit

_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
_YOUTUBE_LINK = re.compile(r"(?i)(?:(?:https?://)?(?:www\.)?(?:youtube\.com|m\.youtube\.com|youtu\.be)/[^\s<>()]+)")
_WEB_LINK = re.compile(r"(?i)(?:https?://|www\.)[^\s<>()]+")


def is_authorized(telegram_user_id: int, allowed_user_id: str | None) -> bool:
    """Return true only when a valid configured owner ID matches."""
    if allowed_user_id is None or not allowed_user_id.isdecimal():
        return False
    return telegram_user_id == int(allowed_user_id)


def youtube_video_id(url: str) -> str:
    """Extract a video ID from supported HTTPS YouTube URL forms."""
    try:
        if not url.lower().startswith(("https://", "http://")):
            url = "https://" + url
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host not in _YOUTUBE_HOSTS or parsed.username or parsed.password:
            raise ValueError
        if parsed.port not in (None, 443):
            raise ValueError
        parts = [segment for segment in parsed.path.split("/") if segment]
        if host == "youtu.be":
            video_id = parts[0] if len(parts) == 1 else None
        elif parts == ["watch"]:
            values = parse_qs(parsed.query, strict_parsing=True).get("v", [])
            video_id = values[0] if len(values) == 1 else None
        elif len(parts) == 2 and parts[0] in {"shorts", "embed", "live"}:
            video_id = parts[1]
        else:
            video_id = None
    except (ValueError, TypeError):
        video_id = None
    if not video_id or not _VIDEO_ID.fullmatch(video_id):
        raise ValueError("invalid YouTube URL")
    return video_id


def extract_youtube_links(text: str) -> list[str]:
    """Extract distinct YouTube URLs and reject messages containing other web URLs."""
    links = [match.rstrip(".,;!?)}]") for match in _YOUTUBE_LINK.findall(text)]
    other_links = [match.rstrip(".,;!?)}]") for match in _WEB_LINK.findall(text)]
    if any(not _is_youtube_host(link) for link in other_links):
        raise ValueError("only YouTube links are accepted")
    unique: dict[str, str] = {}
    for link in links:
        video_id = youtube_video_id(link)
        unique.setdefault(video_id, f"https://www.youtube.com/watch?v={video_id}")
    return list(unique.values())


def _is_youtube_host(url: str) -> bool:
    candidate = url if "://" in url else f"https://{url}"
    try:
        return (urlsplit(candidate).hostname or "").lower() in _YOUTUBE_HOSTS
    except ValueError:
        return False
