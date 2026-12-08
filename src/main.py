"""
Main code of the nikuda website
"""

import bisect
import datetime as dt
import difflib
import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, Any

import onnxruntime
from flask import Flask, abort, jsonify, redirect, request, send_from_directory
from flask.wrappers import Response
from flask_compress import Compress
from nakdimon import predict as nakdimon_predict
from nakdimon.config import MAIN_MODEL as NAKDIMON_MODEL

if TYPE_CHECKING:
    from werkzeug.wrappers.response import Response

HERE = os.path.dirname(os.path.abspath(__file__))
# build_info.json is written next to src/, at the repo (and image) root.
BUILD_INFO = os.path.join(os.path.dirname(HERE), "build_info.json")
# build_time is written next to it when the image is built (Dockerfile).
BUILD_TIME = os.path.join(os.path.dirname(HERE), "build_time")

# Dicta's Nakdan API (doc/nakdan_api.txt) is optional: it is enabled only when
# both its URL and API key arrive in the environment. Dicta asks that neither
# be published, so they are set at deploy time (.gcp.conf), never committed.
NAKDAN_MAX_CHARS = 30000
NAKDAN_TIMEOUT = 60
# Dicta asks for 10-20 seconds between requests and none in parallel.
NAKDAN_LOCK = threading.Lock()

# Nakdimon (https://github.com/elazarg/nakdimon) runs in process. It pads
# every chunk of text to maxlen, and predict()'s default of 10000 made even
# one word cost seconds; 80 is the chunk length it was trained on, at the
# same accuracy (scripts/nikud_compare.py). That runs about 2s per 10000
# characters on one CPU.
NAKDIMON_MAXLEN = 80
# onnxruntime starts a thread per host core, but Cloud Run grants one CPU;
# the surplus threads fight over it and made a long text 8x slower.
NAKDIMON_THREADS = 1
NAKDIMON_MAX_CHARS = 10000
# The dictionary method sends a paragraph one word per entry.
NAKED_MAX_WORDS = 10000

# Vowels, dagesh, shin dots and cantillation, but not the Hebrew punctuation
# (maqaf, paseq, sof pasuq, nun hafukha) that shares the block.
MARKS = "\u0591-\u05bd\u05bf\u05c1\u05c2\u05c4\u05c5\u05c7"
# A Hebrew word: letters with any marks on them (as nikudABRegExp in nikuda.js).
HEBREW_WORD = re.compile(f"[\u05d0-\u05ea][\u05d0-\u05ea{MARKS}]*")
HEBREW_MARK = re.compile(f"[{MARKS}]")

# Flask serves src/static/ over /static/. Everything else under src/
# (main.py, data/, html/) is not reachable over HTTP except by a route here.
app = Flask(__name__)
# Compress text replies (HTML, CSS, JS, JSON over 500 bytes) with brotli or
# gzip, whichever the browser accepts: Cloud Run sends replies as the app
# gives them, and the page's text assets shrink to about a quarter. Files
# from send_from_directory are streamed replies, for which flask-compress
# leaves gzip out by default; it is the one every browser and proxy knows.
app.config["COMPRESS_ALGORITHM_STREAMING"] = ["br", "gzip"]
Compress(app)


# Registered after Compress, so it runs before it (Flask runs after_request
# handlers last-registered first). flask-compress replaces a streamed reply's
# body with a compressing generator and so drops the body's close(): the file
# send_from_directory opened would stay open until garbage collection. The
# reply closes it itself instead.
@app.after_request
def close_streamed_body(response: Response):
    """Keep the close() of a streamed body that flask-compress may replace."""
    body = response.response
    if response.is_streamed and hasattr(body, "close"):
        response.call_on_close(body.close)
    return response


def load_data() -> None:
    """Load the nikud dictionary once at startup rather than per request."""
    with open(os.path.join(HERE, "data", "all.json"), encoding="UTF8") as fp:
        d = json.load(fp)
    app.config["dict"] = d
    app.config["sorted"] = sorted(d.keys())


def load_build_info() -> None:
    """Load the deploy stamp written by gcloud_deploy.sh and built_at, when the image was built; both absent in dev."""
    try:
        with open(BUILD_INFO, encoding="UTF8") as fp:
            info = json.load(fp)
    except FileNotFoundError:
        info = {"deploy_date": "unknown", "git_describe": "dev"}
    try:
        with open(BUILD_TIME, encoding="UTF8") as fp:
            info["built_at"] = fp.read().strip()
    except FileNotFoundError:
        info["built_at"] = "unknown"
    app.config["build_info"] = info
    # when this server started (UTC)
    app.config["started_at"] = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def load_nakdan_config() -> None:
    """Read the optional Nakdan settings from the environment."""
    app.config["nakdan_url"] = os.environ.get("NAKDAN_URL")
    app.config["nakdan_api_key"] = os.environ.get("NAKDAN_API_KEY")
    app.config["nakdan_interval"] = float(os.environ.get("NAKDAN_MIN_INTERVAL", "10"))
    app.config["nakdan_last"] = float("-inf")


def load_hosts_config() -> None:
    """Read the hostnames the site is served on from the environment."""
    # The hostname the service is meant to be reached on (gcp_domain in
    # .gcp.conf); empty in dev.
    app.config["canonical_host"] = os.environ.get("CANONICAL_HOST", "")
    # More hostnames the site is served on as it is (gcp_alias_domains in
    # .gcp.conf), space separated.
    app.config["alias_hosts"] = frozenset(os.environ.get("ALIAS_HOSTS", "").split())


def nakdan_enabled() -> bool:
    return bool(app.config["nakdan_url"] and app.config["nakdan_api_key"])


def strip_nikud(word: str) -> str:
    return HEBREW_MARK.sub("", word)


def with_dictionary(word: str, nikudim: list[str]) -> list[str]:
    """nikudim followed by the dictionary's other forms of word."""
    result = []
    for raw_form in nikudim + app.config["dict"].get(strip_nikud(word), []):
        # Mark order differs between sources; compare in NFC.
        form = unicodedata.normalize("NFC", raw_form)
        if form not in result:
            result.append(form)
    return result


def load_nakdimon() -> None:
    """Load the model now rather than on the first request."""
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = NAKDIMON_THREADS
    options.inter_op_num_threads = NAKDIMON_THREADS
    app.config["nakdimon"] = onnxruntime.InferenceSession(str(NAKDIMON_MODEL), options, providers=["CPUExecutionProvider"])


load_data()
load_build_info()
load_nakdan_config()
load_hosts_config()
load_nakdimon()


# What a page may load and do (the Content-Security-Policy of every HTML page).
# Everything is the site's own, but the fonts, which are Google Fonts.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "style-src 'self' https://fonts.googleapis.com; "
    "font-src https://fonts.gstatic.com; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


@app.after_request
def security_headers(response: Response) -> Response:
    """
    Headers every response carries. The CSP goes on HTML pages only: an SVG
    under /static has its own inline <style>, which the policy would block.
    A response that already set one of these (a user's file, served
    sandboxed) keeps its own.
    """
    headers = response.headers
    if response.mimetype == "text/html":
        headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    # browsers remember to use https only; said on Cloud Run, never in development
    if "K_SERVICE" in os.environ:
        headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


# Cloud Run also answers on its run.app hostnames. Send those to the custom
# domain, path and query kept, so the site has one address. The alias hosts
# are served as they are. /app/version is exempt, so the deploy stamp of the
# service (or of one tagged revision) can still be asked for directly.
@app.before_request
def redirect_to_canonical_host() -> Response | None:
    host = app.config["canonical_host"]
    if (
        not host
        or request.host == host
        or request.host in app.config["alias_hosts"]
        or request.path in ("/app/health", "/app/version")
    ):
        return None
    url = urllib.parse.urlsplit(request.url)._replace(scheme="https", netloc=host).geturl()
    # 302, not a permanent 301/308: browsers cache a permanent redirect indefinitely, so
    # when gcp_domain changes they would keep sending people to the old hostname.
    return redirect(url, code=302)


@app.route("/", methods=["GET"])
def index() -> Response:
    return send_from_directory("html", "index.html")


@app.route("/favicon.ico", methods=["GET"])
def favicon() -> Response:
    """
    The site's icon at the address browsers and other clients ask for without
    reading a page's <link rel="icon">: the same SVG the pages name, which
    every current browser takes at this address too. Kept a day.
    """
    response = app.send_static_file("favicon.svg")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.route("/app/health", methods=["GET"])
def health() -> Response:
    """The server is up and answering."""
    return jsonify({"status": "ok"})


@app.route("/app/version", methods=["GET"])
def version() -> Response:
    """The build serving: deploy_date and git_describe (the deploy stamp), built_at, started_at and revision."""
    info = dict(app.config["build_info"])
    # Cloud Run injects the serving revision name at runtime.
    info["revision"] = os.environ.get("K_REVISION", "local")
    info["started_at"] = app.config["started_at"]
    return jsonify(info)


@app.route("/app/features", methods=["GET"])
def features() -> Response:
    return jsonify({"nakdan": nakdan_enabled()})


def nakdan_request(text: str):
    """Send text to the Nakdan API and return its list of tokens."""
    params = {
        "task": "nakdan",
        "useTokenization": True,
        "genre": "modern",
        "data": text,
        "addmorph": False,
        "matchpartial": True,
        "keepmetagim": False,
        "keepqq": False,
        "apiKey": app.config["nakdan_api_key"],
    }
    req = urllib.request.Request(
        app.config["nakdan_url"],
        data=json.dumps(params).encode("UTF8"),
        headers={"Content-Type": "text/plain;charset=UTF-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=NAKDAN_TIMEOUT) as response:
        reply = json.loads(response.read().decode("UTF8"))
    # The documented reply is {"data": [token, ...]}; older API versions
    # returned the bare list.
    if isinstance(reply, dict):
        reply = reply["data"]
    return reply


def nakdan_option_word(option: Any):
    """The vocalized word of one option, without the prefix separator."""
    # An option is {"w": ..., "lex": ..., "morph": ...}; without addmorph some
    # API versions send the word alone or as the first item of a list.
    if isinstance(option, dict):
        option = option["w"]
    elif isinstance(option, list):
        option = option[0]
    return option.replace("|", "")


def nakdan_tokens(tokens: list[dict[str, Any]]):
    """Reduce Nakdan tokens to what the page needs: text and options."""
    result: list[dict[str, Any]] = []
    for token in tokens:
        analysis = token.get("nakdan", token)
        nikudim = []
        if not token.get("sep"):
            for option in analysis.get("options", []):
                word = nakdan_option_word(option)
                if word not in nikudim:
                    nikudim.append(word)
        text = token["str"] if "str" in token else analysis["word"]
        result.append(
            {
                "Str": text,
                "Sep": bool(token.get("sep")),
                "Nikudim": [] if token.get("sep") else with_dictionary(text, nikudim),
            }
        )
    return result


@app.route("/app/nakdan", methods=["POST"])
def nakdan() -> Response | tuple[Response, int]:
    if not nakdan_enabled():
        abort(404)
    obj = request.get_json(silent=True)
    if not isinstance(obj, dict) or not isinstance(obj.get("Text"), str):
        abort(400)
    text = obj["Text"]
    if len(text) > NAKDAN_MAX_CHARS:
        abort(413)
    # Each process sends at most one request at a time, spaced by the
    # interval; anything else is turned away rather than queued.
    if not NAKDAN_LOCK.acquire(blocking=False):
        return jsonify({"RetryAfter": app.config["nakdan_interval"]}), 429
    try:
        wait = app.config["nakdan_last"] + app.config["nakdan_interval"] - time.monotonic()
        if wait > 0:
            return jsonify({"RetryAfter": wait}), 429
        try:
            result = nakdan_tokens(nakdan_request(text))
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, TypeError, AttributeError) as e:
            app.logger.warning("nakdan request failed: %s", e)
            abort(502)
        finally:
            app.config["nakdan_last"] = time.monotonic()
        return jsonify(result)
    finally:
        NAKDAN_LOCK.release()


def nakdimon_tokens(text: str):
    """Split text into separators and words, each word with Nakdimon's
    vocalization first, then the dictionary's."""
    words = HEBREW_WORD.findall(text)
    naked = [strip_nikud(w) for w in words]
    vocalized = HEBREW_WORD.findall(
        nakdimon_predict.predict(strip_nikud(text), model=app.config["nakdimon"], maxlen=NAKDIMON_MAXLEN)
    )
    # Pair output words with input words by their letters, so a word the
    # model changed or dropped falls back to the dictionary alone.
    choice = {}
    matcher = difflib.SequenceMatcher(None, naked, [strip_nikud(v) for v in vocalized], autojunk=False)
    for block in matcher.get_matching_blocks():
        for k in range(block.size):
            choice[block.a + k] = vocalized[block.b + k]

    result: list[dict[str, Any]] = []
    pos = 0
    for i, match in enumerate(HEBREW_WORD.finditer(text)):
        if match.start() > pos:
            result.append({"Str": text[pos : match.start()], "Sep": True, "Nikudim": []})
        nikudim = [choice[i]] if i in choice else []
        result.append(
            {
                "Str": match.group(),
                "Sep": False,
                "Nikudim": with_dictionary(match.group(), nikudim),
            }
        )
        pos = match.end()
    if pos < len(text):
        result.append({"Str": text[pos:], "Sep": True, "Nikudim": []})
    return result


@app.route("/app/nakdimon", methods=["POST"])
def nakdimon() -> Response:
    obj = request.get_json(silent=True)
    if not isinstance(obj, dict) or not isinstance(obj.get("Text"), str):
        abort(400)
    text = obj["Text"]
    if len(text) > NAKDIMON_MAX_CHARS:
        abort(413)
    return jsonify(nakdimon_tokens(text))


@app.route("/app/suggest", methods=["POST"])
def suggest() -> Response:
    obj = request.get_json(silent=True)
    if not isinstance(obj, dict) or not isinstance(obj.get("Naked"), str):
        abort(400)
    p_naked = obj["Naked"]
    pos = bisect.bisect_left(app.config["sorted"], p_naked)
    raw_results = app.config["sorted"][pos : pos + 10]
    obj["Nakeds"] = raw_results
    return jsonify(obj)


@app.route("/app/naked", methods=["POST"])
def naked() -> Response:
    jsonobject = request.get_json(silent=True)
    if not isinstance(jsonobject, list) or not all(
        isinstance(obj, dict) and isinstance(obj.get("Naked"), str) for obj in jsonobject
    ):
        abort(400)
    if len(jsonobject) > NAKED_MAX_WORDS:
        abort(413)
    for obj in jsonobject:
        p_naked = obj["Naked"]
        d = app.config["dict"]
        results = d.get(p_naked, [])
        obj["Nikudim"] = results
    return jsonify(jsonobject)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8080, debug=True)
