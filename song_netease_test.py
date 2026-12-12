"""Offline self-check, with an optional live probe using a provided audio sample."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from song_netease import NeteaseClient, NeteaseError, SongMatch, _parse_match


def self_check() -> None:
    assert _parse_match({"code": 200, "data": {"result": None}}) is None
    result = {"startTime": 7250, "score": 95, "song": {
        "id": 42, "name": "样例歌曲", "duration": 180000,
        "artists": [{"name": "歌手甲"}, {"name": "歌手乙"}],
    }}
    assert _parse_match({"code": 200, "data": {"result": [result]}}) == SongMatch(
        42, "样例歌曲", "歌手甲 / 歌手乙", 180.0, 7.25, 95.0)
    try:
        _parse_match({"code": 403})
    except NeteaseError:
        pass
    else:
        raise AssertionError("Service denial must be distinguishable from no match")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--media", type=Path)
    parser.add_argument("--expected-id", type=int)
    parser.add_argument("--lyric-id", type=int, help="Probe timed lyrics for this public song ID")
    parser.add_argument("--start", type=float, default=0.0)
    parser.add_argument("--end", type=float, default=5.0)
    parser.add_argument("--temp-dir", type=Path)
    parser.add_argument("--ffmpeg", type=Path, default=Path(__file__).parent / "tools" / "ffmpeg.exe")
    parser.add_argument("--recognizer", type=Path)
    args = parser.parse_args()
    if bool(args.media) != bool(args.expected_id):
        parser.error("--media and --expected-id must be supplied together")
    self_check()
    if args.media:
        client = NeteaseClient(args.ffmpeg, args.recognizer, temp_dir=args.temp_dir)
        match = client.recognize(args.media, args.start, args.end)
        assert match is not None and match.song_id == args.expected_id, match
        print(match)
    if args.lyric_id:
        lyrics = NeteaseClient.lyrics(args.lyric_id)
        assert re.search(r"(?m)^\[\d{1,3}:\d{2}(?:\.\d+)?\]", lyrics), "Expected timed lyrics"
        print("Timed LRC characters:", len(lyrics))
    print("NetEase recognizer checks passed")


if __name__ == "__main__":
    main()
