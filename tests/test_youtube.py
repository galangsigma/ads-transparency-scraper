from adscraper.youtube import extract_youtube_id, hex_to_youtube_id


def test_hex_to_youtube_id():
    assert hex_to_youtube_id("9a7bae7a1df5a1d8") == "mnuueh31odg"


def test_extract_from_js_escaped_url():
    content = (
        'var x = "https://rr1---sn.googlevideo.com/videoplayback?expire\\x3d1\\x26'
        'id\\x3d9a7bae7a1df5a1d8\\x26itag\\x3d18";'
    )
    assert extract_youtube_id(content) == "mnuueh31odg"


def test_extract_from_plain_url():
    content = "https://r.googlevideo.com/videoplayback?itag=18&id=9a7bae7a1df5a1d8&x=1"
    assert extract_youtube_id(content) == "mnuueh31odg"


def test_extract_returns_none_without_cdn_url():
    assert extract_youtube_id("<div>display ad, no video</div>") is None
