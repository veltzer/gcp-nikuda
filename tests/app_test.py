""" Test the nikuda flask app end to end with webtest. """

import json
import pathlib
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import webtest

import main

if TYPE_CHECKING:
    import pytest


def test_get() -> None:
    """ GET / serves the static index page. """
    application = webtest.TestApp(main.app)

    response = application.get('/')
    assert response.status_int == 200
    assert b"html" in response.body.lower()


def test_canonical_host_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    """ Any hostname but the custom domain and its aliases is redirected. """
    monkeypatch.setitem(main.app.config, "canonical_host", "nikuda.example")
    monkeypatch.setitem(main.app.config, "alias_hosts", frozenset({"www.nikuda.example"}))
    application = webtest.TestApp(main.app)
    run_app = {"HTTP_HOST": "nikuda-123.us-central1.run.app"}

    # the run.app hostnames are sent to the custom domain, path and query kept
    response = application.get('/static/css/nikuda.css?x=1', extra_environ=run_app)
    assert response.status_int == 302
    assert response.location == "https://nikuda.example/static/css/nikuda.css?x=1"
    # a POST is sent there too; the page itself is always on the custom domain, and posts to it
    response = application.post_json('/app/suggest', {"Naked": ""}, extra_environ=run_app, status=302)
    assert response.location == "https://nikuda.example/app/suggest"
    # the custom domain and its alias are served as usual
    for host in ("nikuda.example", "www.nikuda.example"):
        assert application.get('/', extra_environ={"HTTP_HOST": host}).status_int == 200
    # the deploy stamp can still be asked of the service directly
    assert "git_describe" in application.get('/app/version', extra_environ=run_app).json


def test_no_canonical_host() -> None:
    """ Without CANONICAL_HOST (dev) the app answers on any hostname. """
    application = webtest.TestApp(main.app)

    assert application.get('/', extra_environ={"HTTP_HOST": "127.0.0.1:8080"}).status_int == 200


def test_favicon() -> None:
    """ GET /favicon.ico serves the SVG icon the page names, for clients that ask without reading the page. """
    application = webtest.TestApp(main.app)

    assert b'<link rel="icon" type="image/svg+xml" href="/static/favicon.svg" />' in application.get('/').body
    response = application.get('/favicon.ico')
    assert response.content_type == "image/svg+xml"
    assert response.body == application.get('/static/favicon.svg').body
    assert "max-age=86400" in response.headers["Cache-Control"]


def test_social_card() -> None:
    """ GET / links a 1200x630 PNG preview card that is actually served. """
    application = webtest.TestApp(main.app)

    page = application.get('/').text
    url = "https://nikuda.co.il/static/social-card.png"
    assert f'<meta property="og:image" content="{url}" />' in page
    # X draws its large card from the og: tags above
    assert '<meta name="twitter:card" content="summary_large_image" />' in page
    response = application.get('/static/social-card.png')
    assert response.content_type == "image/png"
    assert response.body[:8] == b"\x89PNG\r\n\x1a\n"
    assert int.from_bytes(response.body[16:20], "big") == 1200
    assert int.from_bytes(response.body[20:24], "big") == 630


def test_compression() -> None:
    """ Text replies are compressed with whatever the browser accepts. """
    # Flask's client, not webtest: webtest tries to decode replies and has
    # no brotli decoder.
    client = main.app.test_client()

    for path in ('/', '/static/js/nikuda.js', '/static/css/nikuda.css'):
        with client.get(path) as plain:
            assert "Content-Encoding" not in plain.headers
            for encoding in ("br", "gzip"):
                with client.get(path, headers={"Accept-Encoding": encoding}) as response:
                    assert response.headers["Content-Encoding"] == encoding
                    assert len(response.data) < len(plain.data) / 2


JS_DIR = pathlib.Path(main.HERE) / "js"


def page_strings():
    """ The #Strings JSON block of index.html, which the scripts read. """
    page = (pathlib.Path(main.HERE) / "html" / "index.html").read_text(encoding="UTF8")
    block = re.search(r'<script type="application/json" id="Strings">(.*?)</script>', page, re.DOTALL)
    assert block is not None
    return json.loads(block.group(1))


def test_js_is_ascii() -> None:
    """ The scripts carry no Hebrew: texts live in index.html's #Strings. """
    for path in JS_DIR.glob("*.js"):
        path.read_bytes().decode("ascii")


def test_js_strings_exist() -> None:
    """ Every S('key') the scripts use is in the #Strings block. """
    strings = page_strings()
    code = "".join(path.read_text(encoding="ascii") for path in JS_DIR.glob("*.js"))
    keys = set(re.findall(r"\bS\('(\w+)'\s*[,)]", code))
    # keys built at run time: S('theme_' + mode), REMOTE_METHODS names
    keys |= {"theme_os", "theme_light", "theme_dark"}
    keys |= set(re.findall(r"name: '(\w+)'", code))
    assert keys
    assert keys <= set(strings), keys - set(strings)


def test_version() -> None:
    """ GET /app/version reports the deploy stamp, when the image was built, when the server started and the serving revision. """
    application = webtest.TestApp(main.app)

    response = application.get('/app/version')
    assert response.status_int == 200
    for key in ("deploy_date", "git_describe", "built_at", "revision"):
        assert key in response.json
    assert response.json["started_at"].endswith("+00:00")


def test_suggest() -> None:
    """ POST /app/suggest completes a prefix from the dictionary. """
    application = webtest.TestApp(main.app)

    response = application.post_json('/app/suggest', {"Naked": ""})
    assert response.status_int == 200
    assert "Nakeds" in response.json


def test_suggest_bad_request() -> None:
    """ POST /app/suggest rejects a body without a string prefix. """
    application = webtest.TestApp(main.app)

    application.post_json('/app/suggest', {"Text": "של"}, status=400)
    application.post_json('/app/suggest', ["של"], status=400)
    application.post_json('/app/suggest', {"Naked": 5}, status=400)


def test_naked() -> None:
    """ POST /app/naked returns the dictionary forms of each word. """
    application = webtest.TestApp(main.app)

    words = application.post_json('/app/naked', [{"Naked": "שלום", "ID": 1}]).json
    assert words[0]["ID"] == 1
    assert words[0]["Nikudim"]
    for form in words[0]["Nikudim"]:
        assert main.strip_nikud(form) == "שלום"


def test_naked_bad_request() -> None:
    """ POST /app/naked rejects anything but a list of words, and long lists. """
    application = webtest.TestApp(main.app)

    application.post_json('/app/naked', {"Naked": "שלום"}, status=400)
    application.post_json('/app/naked', [{"Text": "שלום"}], status=400)
    application.post_json('/app/naked', ["שלום"], status=400)
    words = [{"Naked": "א"}] * (main.NAKED_MAX_WORDS + 1)
    application.post_json('/app/naked', words, status=413)


def test_features() -> None:
    """ GET /app/features reports Nakdan off when it is not configured. """
    application = webtest.TestApp(main.app)

    response = application.get('/app/features')
    assert response.status_int == 200
    assert response.json == {"nakdan": False}


def test_nakdan_disabled() -> None:
    """ POST /app/nakdan does not exist when Nakdan is not configured. """
    application = webtest.TestApp(main.app)

    application.post_json('/app/nakdan', {"Text": "שלום"}, status=404)


NAKDAN_REPLY = {"data": [
    {"sep": False, "str": "שלום", "nakdan": {
        "word": "שלום",
        "options": [{"w": "שָׁלוֹם"}, {"w": "שָׁלוֹם"}, {"w": "שְׁלוֹם"}]}},
    {"sep": True, "str": " ", "nakdan": {"word": " "}},
    {"sep": False, "str": "לעולם", "nakdan": {
        "word": "לעולם",
        "options": [{"w": "לָ|עוֹלָם"}]}},
]}


def enable_nakdan(monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any]) -> None:
    """ Configure Nakdan and replace the remote API with a canned reply. """
    monkeypatch.setitem(main.app.config, "nakdan_url", "https://nakdan.invalid/")
    monkeypatch.setitem(main.app.config, "nakdan_api_key", "key")
    monkeypatch.setitem(main.app.config, "nakdan_last", float("-inf"))
    monkeypatch.setattr(main, "nakdan_request", Mock(return_value=reply["data"]))


def test_nakdan(monkeypatch: pytest.MonkeyPatch) -> None:
    """ POST /app/nakdan returns each token with its distinct options. """
    enable_nakdan(monkeypatch, NAKDAN_REPLY)
    application = webtest.TestApp(main.app)

    assert application.get('/app/features').json == {"nakdan": True}
    tokens = application.post_json('/app/nakdan', {"Text": "שלום לעולם"}).json
    assert [(t["Str"], t["Sep"]) for t in tokens] == [("שלום", False), (" ", True), ("לעולם", False)]
    # Dicta's distinct options come first, then the dictionary's other forms.
    assert tokens[0]["Nikudim"][:2] == ["שָׁלוֹם", "שְׁלוֹם"]
    assert len(tokens[0]["Nikudim"]) > 2
    assert tokens[1]["Nikudim"] == []
    assert tokens[2]["Nikudim"][0] == "לָעוֹלָם"


def test_nakdan_throttle(monkeypatch: pytest.MonkeyPatch) -> None:
    """ A second request inside the interval is turned away with 429. """
    enable_nakdan(monkeypatch, NAKDAN_REPLY)
    application = webtest.TestApp(main.app)

    application.post_json('/app/nakdan', {"Text": "שלום"})
    response = application.post_json('/app/nakdan', {"Text": "שלום"}, status=429)
    assert response.json["RetryAfter"] > 0


def test_nakdan_bad_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """ POST /app/nakdan rejects a body without text, and oversized text. """
    enable_nakdan(monkeypatch, NAKDAN_REPLY)
    application = webtest.TestApp(main.app)

    application.post_json('/app/nakdan', {"Naked": "שלום"}, status=400)
    text = "א" * (main.NAKDAN_MAX_CHARS + 1)
    application.post_json('/app/nakdan', {"Text": text}, status=413)


def test_nakdimon() -> None:
    """ POST /app/nakdimon keeps the text and vocalizes every word. """
    application = webtest.TestApp(main.app)

    text = "שלום עולם!\nזה Test, ארץ־ישראל."
    tokens = application.post_json('/app/nakdimon', {"Text": text}).json
    assert "".join(t["Str"] for t in tokens) == text
    words = [t for t in tokens if not t["Sep"]]
    assert [t["Str"] for t in words] == ["שלום", "עולם", "זה", "ארץ", "ישראל"]
    for t in words:
        assert t["Nikudim"]
        assert main.strip_nikud(t["Nikudim"][0]) == t["Str"]
        assert t["Nikudim"][0] != t["Str"]
    assert words[0]["Nikudim"][0] == "שָׁלוֹם"


def test_nakdimon_bad_request() -> None:
    """ POST /app/nakdimon rejects a body without text, and oversized text. """
    application = webtest.TestApp(main.app)

    application.post_json('/app/nakdimon', {"Naked": "שלום"}, status=400)
    text = "א" * (main.NAKDIMON_MAX_CHARS + 1)
    application.post_json('/app/nakdimon', {"Text": text}, status=413)


def test_security_headers() -> None:
    """ Every page says what it may load and that it may not be framed; the other headers go on every response. """
    application = webtest.TestApp(main.app)

    page = application.get('/')
    csp = page.headers["Content-Security-Policy"]
    assert csp.startswith("default-src 'self'; ")
    assert csp.endswith("object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
    icon = application.get('/static/favicon.svg')
    # an SVG keeps its inline styles: no CSP on what is not a page
    assert "Content-Security-Policy" not in icon.headers
    for response in (page, icon):
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
        # https only is said on Cloud Run, never in development
        assert "Strict-Transport-Security" not in response.headers


def test_health() -> None:
    """ GET /app/health says the server is up, on any hostname. """
    application = webtest.TestApp(main.app)

    assert application.get('/app/health').json == {"status": "ok"}
