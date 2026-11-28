from pathlib import Path

import pytest

from ai_knowledge_bot.youtube import YouTubeSource, parse_vtt


def test_parse_vtt_keeps_timecodes_and_deduplicates_lines():
    text = """WEBVTT

00:00:01.000 --> 00:00:03.000
<c>Привет</c>
Привет

00:00:04.000 --> 00:00:06.000
Вторая мысль
"""

    assert parse_vtt(text) == "[00:01] Привет\n[00:04] Вторая мысль"


def test_source_fetches_metadata_without_media_download(monkeypatch, tmp_path):
    calls = []

    class FakeYoutubeDL:
        def __init__(self, options):
            calls.append(options)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download):
            return {"id": "abcdefghijk", "title": "Demo", "uploader": "Channel", "duration": 93}

    monkeypatch.setattr("ai_knowledge_bot.youtube.yt_dlp.YoutubeDL", FakeYoutubeDL)
    metadata = YouTubeSource(tmp_path, outbound_proxy_url="http://host.docker.internal:10809").fetch_metadata(
        "https://youtu.be/abcdefghijk"
    )

    assert (metadata.video_id, metadata.title, metadata.channel, metadata.duration_sec) == (
        "abcdefghijk", "Demo", "Channel", 93
    )
    assert calls[0]["skip_download"] is True
    assert calls[0]["proxy"] == "http://host.docker.internal:10809"
    assert calls[0]["js_runtimes"] == {"node": {}}
    assert calls[0].get("writesubtitles") is not True


@pytest.mark.parametrize("language", ["ru", "en"])
def test_source_downloads_subtitles_only_and_cleans_temporary_files(monkeypatch, tmp_path, language):
    output_templates = []

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options
            output_templates.append(options["outtmpl"])

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download):
            assert download is True
            assert self.options["skip_download"] is True
            assert self.options["writesubtitles"] is True
            assert self.options["writeautomaticsub"] is True
            assert self.options["ignoreerrors"] is True
            output = Path(self.options["outtmpl"].replace("%(id)s", "abcdefghijk"))
            output.with_suffix(f".{language}.vtt").write_text(
                f"WEBVTT\n\n00:00:05.000 --> 00:00:07.000\n{language} sample\n", encoding="utf-8"
            )
            return {"id": "abcdefghijk"}

    monkeypatch.setattr("ai_knowledge_bot.youtube.yt_dlp.YoutubeDL", FakeYoutubeDL)
    source = YouTubeSource(tmp_path, outbound_proxy_url="http://host.docker.internal:10809")
    transcript = source.fetch_transcript("https://youtu.be/abcdefghijk")

    assert transcript == f"[00:05] {language} sample"
    assert output_templates
    assert source.outbound_proxy_url == "http://host.docker.internal:10809"
    assert list(tmp_path.iterdir()) == []


def test_rejects_missing_subtitles(monkeypatch, tmp_path):
    class FakeYoutubeDL:
        def __init__(self, options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download):
            return {"id": "abcdefghijk"}

    monkeypatch.setattr("ai_knowledge_bot.youtube.yt_dlp.YoutubeDL", FakeYoutubeDL)
    with pytest.raises(LookupError, match="subtitles"):
        YouTubeSource(tmp_path).fetch_transcript("https://youtu.be/abcdefghijk")


def test_audio_download_is_temporary_and_size_limited(monkeypatch, tmp_path):
    captured = {}

    class FakeYoutubeDL:
        def __init__(self, options):
            captured.update(options)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download):
            assert download is True
            assert url == "https://www.youtube.com/watch?v=abcdefghijk"
            output = Path(captured["outtmpl"].replace("%(id)s", "abcdefghijk"))
            output.with_suffix(".m4a").write_bytes(b"audio")
            return {"id": "abcdefghijk", "duration": 120}

    monkeypatch.setattr("ai_knowledge_bot.youtube.yt_dlp.YoutubeDL", FakeYoutubeDL)
    source = YouTubeSource(tmp_path, max_video_duration_sec=600, max_video_size_mb=20)

    with source.download_audio("https://youtu.be/abcdefghijk") as audio:
        assert audio.is_file()
        assert captured["max_filesize"] == 20 * 1024 * 1024

    assert list(tmp_path.iterdir()) == []


def test_transcript_or_asr_uses_subtitles_before_audio(monkeypatch, tmp_path):
    source = YouTubeSource(tmp_path)
    calls = []
    monkeypatch.setattr(source, "fetch_transcript", lambda _url: calls.append("captions") or "[00:01] текст")

    class Transcriber:
        def transcribe(self, _path):
            calls.append("asr")
            raise AssertionError("ASR must not run when captions exist")

    result = source.fetch_transcript_or_asr("https://youtu.be/abcdefghijk", Transcriber())

    assert result.text == "[00:01] текст"
    assert result.confidence == 1.0
    assert calls == ["captions"]


def test_transcript_or_asr_falls_back_to_local_transcription(monkeypatch, tmp_path):
    source = YouTubeSource(tmp_path)
    monkeypatch.setattr(source, "fetch_transcript", lambda _url: (_ for _ in ()).throw(LookupError("no subtitles")))
    audio = tmp_path / "audio.m4a"
    audio.touch()

    class Transcriber:
        def transcribe(self, path):
            assert path == audio
            return type("Result", (), {"text": "[00:01] распознано", "language": "ru", "confidence": 0.7})()

    class AudioContext:
        def __enter__(self):
            return audio

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(source, "download_audio", lambda _url: AudioContext())

    assert source.fetch_transcript_or_asr("https://youtu.be/abcdefghijk", Transcriber()).text == "[00:01] распознано"
