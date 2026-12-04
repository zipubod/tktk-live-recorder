import json

from tiktok_recorder.tiktok import parse_room_id, parse_streams, pick_stream


def test_parse_room_id():
    assert parse_room_id({"data": {"user": {"roomId": "123", "status": 2}}}) == ("123", 2)
    assert parse_room_id({"data": {"user": {"roomId": "0", "status": 4}}}) == (None, 4)
    assert parse_room_id({"data": None}) == (None, None)
    assert parse_room_id({}) == (None, None)


def test_parse_and_pick_streams():
    sdk = json.dumps({"data": {"sd": {"main": {"flv": "http://x/sd.flv"}}, "origin": {"main": {"flv": "http://x/o.flv"}},
                               "hd": {"main": {"hls": "http://x/hd.m3u8"}}}})
    streams = parse_streams({"live_core_sdk_data": {"pull_data": {"stream_data": sdk}},
                             "flv_pull_url": {"SD1": "http://x/sd1.flv", "FULL_HD1": "http://x/fhd.flv"}})
    assert [s.name for s in streams][:2] == ["origin", "FULL_HD1"]
    assert pick_stream(streams, "best").url == "http://x/o.flv"
    assert pick_stream(streams, "sd").url == "http://x/sd.flv"
    assert pick_stream(streams, "nonexistent").name == "origin"  # falls back to best


def test_hls_only_fallback_and_empty():
    streams = parse_streams({"hls_pull_url_map": {"HD1": "http://x/a.m3u8"}})
    assert streams[0].url == "http://x/a.m3u8"
    assert parse_streams({}) == ()
    assert pick_stream((), "best") is None


def test_broken_stream_data_is_ignored():
    assert parse_streams({"live_core_sdk_data": {"pull_data": {"stream_data": "{not json"}}}) == ()
