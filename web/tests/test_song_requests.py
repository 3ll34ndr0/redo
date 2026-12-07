"""Songs visitors ask for: POST /request-song, the form on the page, the store."""

import io
import json
import os
import sys
import urllib.error

import pytest

import app as app_module
import youtube
from song_requests import SongRequests
from test_app import client, metric  # noqa: F401  (client: the fixture)



VIDEOS = [{"id": c * 11, "title": f"Video {c}", "channel": "Canal"} for c in "abc"]


@pytest.fixture
def found(monkeypatch):
    """YouTube answers VIDEOS; returns the searches made."""
    calls = []
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-key")
    monkeypatch.setattr(youtube, "search", lambda text: calls.append(text) or VIDEOS)
    return calls


def ask(client, **body):
    return client.post("/request-song", json=body)


def stored(request_id):
    return [r for r in app_module.song_requests.all() if r["id"] == request_id][0]


def test_form_is_offered_only_without_an_exact_result(client):
    has_form = lambda q: 'id="request-song"' in client.get("/search?lyric=" + q).get_data(as_text=True)
    assert has_form("xyzzy+qwerty")               # nothing found
    assert has_form("la+luna+zale+zobre+el+puerto")     # only something similar
    assert not has_form("sale+sobre")             # found
    assert not has_form("")                       # nothing searched
    assert 'id="request-song"' not in client.get("/").get_data(as_text=True)


def test_request_is_stored_once_and_counted(client):
    new, again = (metric("extractos_song_requests_total", result=r) for r in ("new", "repeated"))
    r = ask(client, title="Tema  Inventado", artist="Los Ejemplo", query="una frase")
    assert r.status_code == 201
    row = stored(r.get_json()["id"])
    assert (row["title"], row["artist"], row["query"], row["times"], row["status"]) == \
        ("Tema Inventado", "Los Ejemplo", "una frase", 1, "open")
    r2 = ask(client, title="TEMA inventado!", artist="los ejémplo", query="otra")      # the same song, typed otherwise
    assert r2.get_json()["id"] == row["id"] and stored(row["id"])["times"] == 2
    assert ask(client, title="Tema Inventado", artist="Otra Banda").get_json()["id"] != row["id"]
    assert metric("extractos_song_requests_total", result="new") == new + 2
    assert metric("extractos_song_requests_total", result="repeated") == again + 1


def test_artist_is_optional_and_text_is_cleaned(client):
    row = stored(ask(client, title="a\x1b[31m\nb" + "x" * 500).get_json()["id"])
    assert row["artist"] == "" and len(row["title"]) == 120 and row["title"].startswith("a [31m b")


@pytest.mark.parametrize("body", [{}, {"title": "  "}, {"title": "?!"}, {"title": 5}, {"title": None}, {"title": ["x"]}])
def test_bad_requests_are_refused(client, body):
    n = len(app_module.song_requests.all())
    assert ask(client, **body).status_code == 400
    assert len(app_module.song_requests.all()) == n


def test_only_from_our_page(client):
    assert client.post("/request-song", data={"title": "x"}).status_code == 403
    assert client.post("/request-song", data="{}", content_type="text/plain").status_code == 403
    assert client.post("/request-song", json={"title": "x"}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/request-song", data="nope", content_type="application/json").status_code == 400


def test_without_storage(client, monkeypatch):
    monkeypatch.setattr(app_module, "song_requests", None)
    assert ask(client, title="x").status_code == 503
    assert 'id="request-song"' not in client.get("/search?lyric=xyzzy").get_data(as_text=True)


def test_tool_lists_and_closes(tmp_path, monkeypatch, capsys):
    import subprocess
    import song_requests as _web     # tools/song_requests.py has the same name: load it by path
    import importlib.util
    path = os.path.join(os.path.dirname(_web.__file__), "..", "tools", "song_requests.py")
    spec = importlib.util.spec_from_file_location("song_requests_tool", path)
    import types
    db = str(tmp_path / "r.db")
    store = SongRequests(db)
    first, _ = store.add("Uno", "Banda", "q")
    fake = types.SimpleNamespace(in_pod=lambda cmd, stdin=None: subprocess.run(
        [sys.executable, "-"], input=stdin.replace("/reports/reports.db", db), capture_output=True, text=True))
    monkeypatch.setitem(sys.modules, "reports", fake)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    run = lambda *a: (monkeypatch.setattr(sys, "argv", ["x", *a]), tool.main(), capsys.readouterr().out)[2]
    store.set_videos(first, [VIDEOS[0], VIDEOS[1]])
    assert store.confirm(first, VIDEOS[1]["id"])
    out = run("list")
    assert "Uno — Banda" in out and "confirmed 1x  https://www.youtube.com/watch?v=bbbbbbbbbbb" in out
    assert "aaaaaaaaaaa" not in out                       # offered, not confirmed
    assert "1 of 1 closed as published" in run("close", str(first), "--as", "published")
    assert run("list").startswith("0 requests")
    assert "[published]" in run("list", "--all")
    assert store.add("Uno", "Banda", "q")[1]              # closed: asking again is a new request


# --- YouTube videos to confirm

def test_videos_are_offered_searched_once_and_confirmed(client, found):
    r = ask(client, title="Con Video", artist="Banda").get_json()
    assert r["videos"] == VIDEOS and found == ["Con Video Banda"]
    assert ask(client, title="con video", artist="banda").get_json() == r and len(found) == 1     # kept
    confirm = lambda body, id=r["id"]: client.post(f"/request-song/{id}/video", json=body).status_code
    assert confirm({"video_id": "bbbbbbbbbbb"}) == 204
    assert confirm({"video_id": "zzzzzzzzzzz"}) == 404             # not one of the offered
    assert confirm({"video_id": "bbbbbbbbbbb"}, 999999) == 404
    for bad in ({}, {"video_id": 5}, {"video_id": "x"}, {"video_id": "../../../etc"}, []):
        assert confirm(bad) == 400
    assert client.post(f"/request-song/{r['id']}/video", data={"video_id": "bbbbbbbbbbb"}).status_code == 403


def test_old_results_are_searched_again_keeping_the_confirmed(client, found):
    id = ask(client, title="Viejo").get_json()["id"]
    store = app_module.song_requests
    store.confirm(id, "ccccccccccc")
    with store._connect() as conn:
        conn.execute("UPDATE song_request_videos SET found_at = '2020-01-01T00:00:00Z' WHERE request_id = ?", (id,))
    assert store.videos(id) == []
    ask(client, title="Viejo")
    assert len(found) == 2
    with store._connect() as conn:
        assert conn.execute("SELECT confirmed FROM song_request_videos WHERE request_id = ? AND video_id = 'ccccccccccc'",
                            (id,)).fetchall() == [(1,)]


def test_request_is_stored_when_youtube_fails_or_has_no_key(client, monkeypatch):
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    assert ask(client, title="Sin clave").get_json()["videos"] == []
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-key")
    def fail(text):
        raise youtube.Unavailable("HTTP 500")
    monkeypatch.setattr(youtube, "search", fail)
    r = ask(client, title="Caido")
    assert r.status_code == 201 and r.get_json()["videos"] == [] and stored(r.get_json()["id"])


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-key")
    monkeypatch.setattr(youtube, "_state", {"day": None, "calls": 0, "paused_until": 0.0})
    def answer(f):
        seen = []
        monkeypatch.setattr(youtube.urllib.request, "urlopen", lambda req, timeout: seen.append(req) or f())
        return seen
    return answer


def test_youtube_answer(api):
    item = lambda id, title: {"id": {"videoId": id}, "snippet": {"title": title, "channelTitle": "Tom &amp; Co"}}
    seen = api(lambda: io.BytesIO(json.dumps({"items": [item("aaaaaaaaaaa", "It&#39;s"), item("\"><script>", "x")]}).encode()))
    assert youtube.search("uno dos") == [{"id": "aaaaaaaaaaa", "title": "It's", "channel": "Tom & Co"}]
    assert "q=uno+dos" in seen[0].full_url and "test-key" not in seen[0].full_url
    assert seen[0].get_header("X-goog-api-key") == "test-key"


def test_youtube_quota_and_daily_limit(api, monkeypatch):
    def quota():
        raise urllib.error.HTTPError("u", 403, "x", {}, io.BytesIO(b'{"reason": "quotaExceeded"}'))
    seen = api(quota)
    for _ in range(2):
        with pytest.raises(youtube.Unavailable):
            youtube.search("x")
    assert len(seen) == 1                                  # paused after the quota error
    youtube._state["paused_until"] = 0
    seen = api(lambda: io.BytesIO(b'{"items": []}'))
    monkeypatch.setattr(youtube, "MAX_PER_DAY", 2)         # one already made
    assert youtube.search("x") == []
    with pytest.raises(youtube.Unavailable, match="daily limit"):
        youtube.search("x")


@pytest.mark.parametrize("body", [b"not json", b"[]", b"{}", b'{"items": [{"id": 1}]}'])
def test_youtube_unexpected_answers(api, body):
    api(lambda: io.BytesIO(body))
    with pytest.raises(youtube.Unavailable):
        youtube.search("x")
