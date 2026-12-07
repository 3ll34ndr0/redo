"""YouTube video search for song requests (song_requests.py): YouTube Data API v3 search.list.

Key: YOUTUBE_API_KEY (none: requests are stored without videos). The default quota allows about
100 searches a day, so the app keeps the results with the request and never makes more than
MAX_PER_DAY; after a quota error it stops for QUOTA_PAUSE_S.
"""

import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

URL = "https://www.googleapis.com/youtube/v3/search"
TIMEOUT_S = 6
MAX_RESULTS = 3
MAX_PER_DAY = int(os.getenv("YOUTUBE_MAX_PER_DAY", "90"))
QUOTA_PAUSE_S = 3600
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_lock = threading.Lock()
_state = {"day": None, "calls": 0, "paused_until": 0.0}


class Unavailable(Exception):
    """No answer from YouTube (the reason, for the log only)."""


def configured():
    return bool(os.getenv("YOUTUBE_API_KEY"))


def _take_call():
    now = time.time()
    # a UTC day, not Google's Pacific one: Google's own quota error (pause) covers the difference
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    with _lock:
        if now < _state["paused_until"]:
            raise Unavailable("paused after a quota error")
        if _state["day"] != day:
            _state.update(day=day, calls=0)
        if _state["calls"] >= MAX_PER_DAY:
            raise Unavailable("daily limit")
        _state["calls"] += 1


def search(text):
    """[{"id", "title", "channel"}], the most probable first; only videos that play embedded here."""
    _take_call()
    params = urllib.parse.urlencode({
        "part": "snippet", "type": "video", "q": text, "maxResults": MAX_RESULTS, "videoEmbeddable": "true",
        "videoSyndicated": "true", "safeSearch": "moderate", "regionCode": "AR", "relevanceLanguage": "es"})
    # the key goes in a header: never in a URL that an error or a trace could show
    req = urllib.request.Request(f"{URL}?{params}", headers={"X-Goog-Api-Key": os.environ["YOUTUBE_API_KEY"]})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            items = json.load(resp)["items"]
        out = []
        for item in items:
            video, snippet = item["id"].get("videoId") or "", item["snippet"]
            if VIDEO_ID.fullmatch(video):
                out.append({"id": video, "title": html.unescape(snippet["title"])[:200],      # the API escapes them
                            "channel": html.unescape(snippet["channelTitle"])[:200]})
        return out[:MAX_RESULTS]
    except urllib.error.HTTPError as e:
        body = e.read()[:2000].decode(errors="replace")
        if e.code == 429 or (e.code == 403 and re.search(r"quota|limitExceeded", body, re.I)):
            _state["paused_until"] = time.time() + QUOTA_PAUSE_S
        raise Unavailable(f"HTTP {e.code}: {' '.join(body.split())[:300]}") from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise Unavailable(repr(e)) from None
