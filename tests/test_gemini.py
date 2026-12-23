#!/usr/bin/env python3
"""Offline unit tests for gemini.py — no network, no browser, no cookies.

Network calls (`_validate_auth`) and cookie stores (`_browser_cookie_jars`) are
monkeypatched so the tests pin the wrapper's own decisions: which credential is
chosen, how a cookie jar is assembled, and how pointer/error JSON is shaped.

Run:  python3 -m pytest tests/ -q      (or: python3 tests/test_gemini.py)
"""
import importlib.util
import inspect
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("gemini", ROOT / "gemini.py")
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)


def _load_cli():
    """Load gem-cli.py as a second module (None when gemini-webapi is
    absent — gem-cli.py exits DEP_MISSING on import without it, unlike
    gemini.py which degrades; the thoughts tests skip in that case)."""
    spec_cli = importlib.util.spec_from_file_location("gem_cli", ROOT / "gem-cli.py")
    cli = importlib.util.module_from_spec(spec_cli)
    try:
        spec_cli.loader.exec_module(cli)
    except (SystemExit, ImportError):
        return None
    return cli


CLI = _load_cli()


def _jar(sid, ts=None, n=25):
    jar = {"__Secure-1PSID": sid, "SAPISID": "sap", "SID": "sid",
           "__Secure-1PAPISID": "pap"}
    if ts:
        jar["__Secure-1PSIDTS"] = ts
    return jar


class TestAuthSelection(unittest.TestCase):
    """A pair can satisfy StreamGenerate (chat) while failing every SNlM0e path
    (Gem CRUD, list-gems, list-chats). Selection must prefer a live one."""

    def setUp(self):
        self._orig = (g._auth_candidates, g._probe_live, g._save_auth_cache)
        g._save_auth_cache = lambda *a, **k: None
        g._PROBE_CACHE.clear()
        g._WARNED_NO_LIVE[0] = False

    def tearDown(self):
        g._auth_candidates, g._probe_live, g._save_auth_cache = self._orig

    def test_prefers_live_candidate_over_stale_cache(self):
        g._auth_candidates = lambda preferred=None: [
            ("cache", "dead-sid", "dead-ts"),
            ("browser:firefox", "live-sid", "live-ts"),
        ]
        g._probe_live = lambda sid, ts: sid == "live-sid"
        sid, ts = g.resolve_auth()
        self.assertEqual(sid, "live-sid")

    def test_falls_back_to_first_candidate_when_none_live(self):
        g._auth_candidates = lambda preferred=None: [("cache", "a", "b"),
                                                     ("browser:chrome", "c", "d")]
        g._probe_live = lambda sid, ts: False
        sid, ts = g.resolve_auth()
        self.assertEqual(sid, "a")           # chat may still work with it

    def test_env_short_circuits(self):
        os.environ["GEMINI_SID"] = "env-sid"
        os.environ["GEMINI_TS"] = "env-ts"
        try:
            g._auth_candidates = lambda preferred=None: [("cache", "x", "y")]
            self.assertEqual(g.resolve_auth(), ("env-sid", "env-ts"))
        finally:
            os.environ.pop("GEMINI_SID")
            os.environ.pop("GEMINI_TS")

    def test_no_candidates_exits(self):
        g._auth_candidates = lambda preferred=None: []
        with self.assertRaises(SystemExit):
            g.resolve_auth()


class TestCookieJarConsistency(unittest.TestCase):
    """Mixing one source's 1PSID with another's 1PSIDTS yields a jar the server
    treats as signed out — that broke --list-chats while chat kept working."""

    def setUp(self):
        self._orig = g._browser_cookie_jars

    def tearDown(self):
        g._browser_cookie_jars = self._orig

    def test_matching_jar_wins(self):
        g._browser_cookie_jars = lambda preferred=None: [
            ("browser:chrome", _jar("chrome-sid", "chrome-ts")),
            ("browser:firefox", _jar("ff-sid", "ff-ts")),
        ]
        src, jar = g._cookie_jar_for("ff-sid")
        self.assertEqual(src, "browser:firefox")
        self.assertEqual(jar["__Secure-1PSIDTS"], "ff-ts")

    def test_no_match_falls_back_to_a_whole_jar(self):
        g._browser_cookie_jars = lambda preferred=None: [("browser:firefox", _jar("ff-sid", "ff-ts"))]
        src, jar = g._cookie_jar_for("cache-sid")
        self.assertEqual(src, "browser:firefox")
        self.assertEqual(jar["__Secure-1PSID"], "ff-sid")
        self.assertEqual(jar["__Secure-1PSIDTS"], "ff-ts")   # pair stays together

    def test_no_jars_at_all(self):
        g._browser_cookie_jars = lambda preferred=None: []
        src, jar = g._cookie_jar_for("cache-sid")
        self.assertEqual(jar, {})


class TestLabelsAndHelpers(unittest.TestCase):
    def test_default_model_label_is_not_None_string(self):
        self.assertEqual(g.friendly_model_label(None), "default")

    def test_known_labels(self):
        self.assertEqual(g.friendly_model_label({"model_name": "gemini-3-flash"}), "flash")
        self.assertEqual(g.friendly_model_label("gemini-3-pro"), "pro")
        self.assertEqual(g.friendly_model_label({"model_name": "Flash-Lite"}), "lite")

    def test_supports_detects_missing_kwarg(self):
        def fn(a, b=1):
            return a
        self.assertTrue(g._supports(fn, "b"))
        self.assertFalse(g._supports(fn, "on_status"))   # the DR bug: kwarg does not exist

    def test_error_kind_classification(self):
        self.assertEqual(g.error_kind("UNAUTHENTICATED: session is not authenticated"),
                         "AUTH_EXPIRED")
        self.assertEqual(g.error_kind("error code: 1097 quota exceeded"), "RATE_LIMIT")
        self.assertEqual(g.error_kind("something else entirely"), "GEN_FAILED")

    def test_extract_gem_id(self):
        self.assertEqual(g.extract_gem_id("https://gemini.google.com/gem/abc123def456"),
                         "abc123def456")
        self.assertEqual(g.extract_gem_id("abc123def456"), "abc123def456")
        with self.assertRaises(ValueError):
            g.extract_gem_id("https://example.com/notagem")


class TestArgSurface(unittest.TestCase):
    """Guards the documented flags against accidental removal."""

    def test_flags_present_in_source(self):
        src = inspect.getsource(g)
        for flag in ("--doctor", "--list-gems", "--list-chats", "--read-chat",
                     "--deep-research-status", "--create-gem", "--delete-gem",
                     "--save-images", "--save-videos", "--save-media",
                     "--extract-canvas", "--show-thoughts",
                     "--temporary", "--stream", "--fetch-latest",
                     "--video", "--music", "--aspect"):
            self.assertIn('"%s"' % flag, src, "missing flag %s" % flag)

    def test_dr_status_takes_a_chat_id_not_a_task_id(self):
        src = inspect.getsource(g.GeminiCLI.run)
        self.assertIn("fetch_latest_chat_response", src)
        self.assertNotIn("get_deep_research_status", src)   # method never existed

    def test_read_chat_emits_conversation_order(self):
        """The library returns turns NEWEST-first; the CLI must reverse whole turn
        pairs (flattened reversal would swap user/model inside each turn)."""
        src = inspect.getsource(g.GeminiCLI.run)
        self.assertIn("reversed(history.turns)", src)
        self.assertIn("reversed(pairs)", src)
        self.assertIn('"order": "oldest-first"', src)


class TestThoughtsExtraction(unittest.TestCase):
    """--show-thoughts in gem-cli.py: chain of thought comes from
    gemini-webapi's ModelOutput.thoughts (candidate_data[37][0][0]),
    the same source gemini.py reads. None is normal for non-thinking
    models/tiers, not an error."""

    def setUp(self):
        if CLI is None:
            self.skipTest("gem-cli.py needs gemini-webapi installed")

    def test_extracts_thoughts_from_model_output(self):
        resp = SimpleNamespace(thoughts="Step 1: parse the question.\nStep 2: answer.")
        self.assertEqual(CLI._extract_thoughts(resp),
                         "Step 1: parse the question.\nStep 2: answer.")

    def test_none_when_no_thoughts(self):
        self.assertIsNone(CLI._extract_thoughts(SimpleNamespace(thoughts=None)))
        self.assertIsNone(CLI._extract_thoughts(SimpleNamespace()))

    def test_blank_thoughts_is_none(self):
        self.assertIsNone(CLI._extract_thoughts(SimpleNamespace(thoughts="   \n")))

    def test_candidates_fallback_when_thoughts_property_raises(self):
        class _BrokenOutput:
            candidates = [SimpleNamespace(thoughts="fallback trace")]
            chosen = 0

            @property
            def thoughts(self):
                raise RuntimeError("no candidates")

        self.assertEqual(CLI._extract_thoughts(_BrokenOutput()), "fallback trace")

    def test_show_thoughts_flag_present(self):
        self.assertIn('"--show-thoughts"', inspect.getsource(CLI))

    def test_pointer_emits_thoughts_flag(self):
        import io
        import contextlib
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".md", delete=False) as tf:
            tf.write(b"answer")
            path = Path(tf.name)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                CLI.GemCLI().pointer(path, thoughts=True)
            self.assertTrue(json.loads(buf.getvalue())["thoughts"])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                CLI.GemCLI().pointer(path, thoughts=False)
            self.assertNotIn("thoughts", json.loads(buf.getvalue()))
        finally:
            path.unlink(missing_ok=True)


class TestModelResolution(unittest.TestCase):
    """-m must resolve against the LIVE registry, not the old gemini-3-* names.

    Live-verified 2026-11-14 against server build 20261113: the registry
    lists only "gemini-自動", so every shorthand used to reach
    generate_content as an unregistered string and fail with
    "Unknown model name". The enum fallback lets the library map the
    shorthand onto the account's equivalent registered model."""

    class _FakeModel:
        def __init__(self, model_id, display):
            self.model_id = model_id
            self._display = display
        def __str__(self):
            return self._display

    class _StubClient:
        def __init__(self, models):
            self._models = models
        def list_models(self):
            return self._models

    def _auto_only(self):
        return self._StubClient([self._FakeModel("auto-id-1", "gemini-自動")])

    def test_shorthands_fall_back_to_enum_on_auto_only_registry(self):
        if g.GeminiModel is None:
            self.skipTest("gemini-webapi not importable here")
        self.assertEqual(g.resolve_model_string(self._auto_only(), "flash").name, "BASIC_FLASH")
        self.assertEqual(g.resolve_model_string(self._auto_only(), "pro").name, "BASIC_PRO")

    def test_thinking_has_no_enum_member_in_this_library(self):
        # gemini-webapi 2.1.1's Model enum has no *THINKING members, so
        # there is nothing to fall back to: the name passes through and
        # the library fails fast naming the available models, rather than
        # the CLI silently substituting a different model.
        self.assertEqual(g.resolve_model_string(self._auto_only(), "thinking"), "thinking")

    def test_lite_keeps_dict_spec_on_auto_only_registry(self):
        self.assertIsInstance(g.resolve_model_string(self._auto_only(), "lite"), dict)

    def test_unknown_name_passes_through_for_library_error(self):
        # A future name (e.g. a new model family) must not be silently rewritten:
        # either the registry lists it one day, or the library fails fast
        # naming the available models. ("hydrogen" used to be the example
        # here; it is now a known web name that resolves to the default.)
        self.assertEqual(g.resolve_model_string(self._auto_only(), "quantum"), "quantum")

    def test_registry_match_still_wins_when_registered(self):
        client = self._StubClient([self._FakeModel("56fdd199312815e2", "gemini-3-flash")])
        self.assertEqual(g.resolve_model_string(client, "flash"), "gemini-3-flash")

    def test_web_picker_names(self):
        # Web picker (2026-11-14): "Quick answers" = 3.5 Flash-Lite,
        # "Everyday help" = 4 Hydrogen. Hydrogen is not a registered WebAPI
        # name, so it resolves to the registry's single default (auto).
        if g.GeminiModel is None:
            self.skipTest("gemini-webapi not importable here")
        self.assertEqual(g.resolve_model_string(self._auto_only(), "3.5 flash-lite").name,
                         "BASIC_LITE")
        self.assertEqual(g.resolve_model_string(self._auto_only(), "hydrogen"), "gemini-自動")
        self.assertEqual(g.resolve_model_string(self._auto_only(), "4 hydrogen"), "gemini-自動")
        self.assertEqual(g.friendly_model_label("gemini-自動"), "auto")

    def test_thinking_level_web_names(self):
        # Web picker "Thinking level": Low / Medium / High.
        if g.GeminiModel is None:
            self.skipTest("gemini-webapi not importable here")
        self.assertEqual(g.resolve_model_enum("flash", "high").name, "ADVANCED_FLASH")
        self.assertEqual(g.resolve_model_enum("flash", "low").name, "BASIC_FLASH")
        self.assertEqual(g.resolve_model_enum("pro", "medium").name, "PLUS_PRO")

    def test_hydrogen_with_thinking_resolves_to_auto_plus_extended_flag(self):
        # Regression (2026-11-16): `-m hydrogen --thinking high` failed with
        # GEN_FAILED "Unknown model name: 'hydrogen'" because the thinking
        # path went through resolve_model_enum, which returns the raw string
        # for names outside _MODEL_ALIASES. Hydrogen has no enum variant, so
        # it must resolve to the registry default and carry the high tier as
        # the library's extended_thinking flag instead.
        if g.GeminiModel is None:
            self.skipTest("gemini-webapi not importable here")
        model, ext = g.resolve_model(self._auto_only(), "hydrogen", "high")
        self.assertEqual(model, "gemini-自動")
        self.assertTrue(ext)
        model, ext = g.resolve_model(self._auto_only(), "hydrogen", "low")
        self.assertEqual(model, "gemini-自動")
        self.assertFalse(ext)
        model, ext = g.resolve_model(self._auto_only(), "4 hydrogen", "extended")
        self.assertEqual(model, "gemini-自動")
        self.assertTrue(ext)

    def test_resolve_model_keeps_enum_path_for_flash(self):
        # Non-Hydrogen models must keep the exact enum path they had before.
        if g.GeminiModel is None:
            self.skipTest("gemini-webapi not importable here")
        model, ext = g.resolve_model(self._auto_only(), "flash", "high")
        self.assertEqual(model.name, "ADVANCED_FLASH")
        self.assertFalse(ext)
        model, ext = g.resolve_model(self._auto_only(), "flash", None)
        self.assertEqual(model.name, "BASIC_FLASH")
        self.assertFalse(ext)
        self.assertEqual(g.resolve_model(None, None), (None, False))


class TestStdinRead(unittest.TestCase):
    """_read_stdin_if_piped must not hang forever on an open pipe.

    Live-verified 2026-11-14: direct chat with -p hung with zero output
    when spawned with an open stdin pipe, because sys.stdin.read() waits
    for EOF; stdin=/dev/null answered in seconds."""

    def test_open_idle_pipe_returns_empty_fast(self):
        r, w = os.pipe()
        old = sys.stdin
        try:
            sys.stdin = os.fdopen(r, "r")
            t0 = __import__("time").monotonic()
            self.assertEqual(g._read_stdin_if_piped(timeout=0.2), "")
            self.assertLess(__import__("time").monotonic() - t0, 1.5)
        finally:
            sys.stdin = old
            os.close(w)

    def test_piped_data_is_still_consumed(self):
        r, w = os.pipe()
        os.write(w, b"piped words")
        os.close(w)
        old = sys.stdin
        try:
            sys.stdin = os.fdopen(r, "r")
            self.assertEqual(g._read_stdin_if_piped(timeout=0.2), "piped words")
        finally:
            sys.stdin = old


class TestDrStub(unittest.TestCase):
    """A stub is not a report: --deep-research must fail DR_FAILED instead
    of ok:true when plan creation fails and the fallback returns only a
    plan-acknowledgement sentence (live-verified 2026-11-14: 78 chars)."""

    def test_stub_detection(self):
        self.assertTrue(g._dr_is_stub(None))
        self.assertTrue(g._dr_is_stub(""))
        self.assertTrue(g._dr_is_stub("Here's my plan to tackle that topic. "
                                      "Let me know if you need to make changes."))
        self.assertFalse(g._dr_is_stub("x" * 200))
        self.assertFalse(g._dr_is_stub("## Report\n\n" + "detail. " * 100))


class TestDrReportText(unittest.TestCase):
    """The finished report is the attached document, not the reply notice
    (live 2026-11-16: 91-char notice vs 28,225-char document). The run path
    must prefer the document or it fails a run that worked."""

    def _doc(self, content):
        return SimpleNamespace(content=content, title="T", id="im_x",
                               sources=[1, 2])

    def test_prefers_document_on_result(self):
        doc = self._doc("## Report\n\n" + "detail. " * 100)
        result = SimpleNamespace(document=doc,
                                 text="I've completed your research.")
        self.assertEqual(g._dr_report_text(result), doc.content)

    def test_prefers_document_on_model_output(self):
        doc = self._doc("## Report\n\n" + "detail. " * 100)
        out = SimpleNamespace(deep_research_document=doc,
                              text="I've completed your research.")
        self.assertEqual(g._dr_report_text(out), doc.content)

    def test_falls_back_to_reply_text(self):
        out = SimpleNamespace(text="plain reply " * 30)
        self.assertEqual(g._dr_report_text(out), "plain reply " * 30)

    def test_empty_document_falls_back(self):
        out = SimpleNamespace(deep_research_document=self._doc(""),
                              text="reply text " * 30)
        self.assertEqual(g._dr_report_text(out), "reply text " * 30)


class TestSupports(unittest.TestCase):
    """Library signatures drift across gemini-webapi versions; callers must
    probe before passing optional kwargs (live 2026-11-14: gem-cli.py
    passed on_status to wait_for_deep_research, which 2.1.1 rejects)."""

    def test_supports(self):
        def f(a, b=1):
            pass
        self.assertTrue(g._supports(f, "a"))
        self.assertTrue(g._supports(f, "b"))
        self.assertFalse(g._supports(f, "on_status"))
        self.assertFalse(g._supports(None, "x"))


class TestRpcErrorMessage(unittest.TestCase):
    """A read-RPC that returns no payloads is a failed read, not 'no data':
    the server answers with a BardErrorInfo envelope (live 2026-11-14:
    MaZiqc 1041, Gemini Activity off)."""

    def test_activity_off_envelope(self):
        raw = ('[["wrb.fr","MaZiqc",null,null,null,[9,null,'
               '[["type.googleapis.com/assistant.boq.bard.application.BardErrorInfo",'
               '[1041,null,"Turn on Gemini Activity to use this feature. (1041)"]]]],'
               '"generic"]]')
        self.assertEqual(g._rpc_error_message(raw),
                         "Turn on Gemini Activity to use this feature. (1041) (1041)")

    def test_no_error(self):
        self.assertIsNone(g._rpc_error_message(")]}'\n\n[[\"wrb.fr\",\"MaZiqc\",\"ok\"]]"))


class TestImportSafety(unittest.TestCase):
    def test_import_without_optional_deps_does_not_exit(self):
        """The CLI exits(1) with DEP_MISSING when run without gemini-webapi, but
        importing the module for tooling/tests must not kill the process."""
        import subprocess
        code = (
            "import sys, importlib.util\n"
            "sys.modules['gemini_webapi'] = None\n"
            "sys.modules['gemini_webapi.client'] = None\n"
            "spec = importlib.util.spec_from_file_location('g2', %r)\n"
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
            "print('SURVIVED', m.GeminiClient is None)\n" % str(ROOT / "gemini.py")
        )
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        self.assertIn("SURVIVED True", r.stdout)


class TestMediaGeneration(unittest.TestCase):
    """The video/music tool-flag injection must rewrite exactly the
    StreamGenerate payload shape, only while the media contextvar is set,
    and never touch other serialisations."""

    def _payload(self):
        # Library payload shape in gemini-webapi 2.1.1: 81 wide, first
        # element is message_content, inner[17] is the image selector.
        p = [None] * 81
        p[0] = [None] * 10
        p[17] = [[0]]
        return p

    class _FakeJson:
        def dumps(self, obj, *a, **k):
            return b"{}"

    def _run_proxy(self, mode, aspect=g._ASPECT_LANDSCAPE):
        p = self._payload()
        proxy = g._MediaJsonProxy(self._FakeJson())
        t1 = g._media_ctx.set(mode)
        t2 = g._media_aspect.set(aspect)
        try:
            proxy.dumps(p)
        finally:
            g._media_ctx.reset(t1)
            g._media_aspect.reset(t2)
        return p

    def test_payload_shape_detection(self):
        self.assertTrue(g._is_generate_payload(self._payload()))
        self.assertFalse(g._is_generate_payload([None] * 68))
        self.assertFalse(g._is_generate_payload(["x"] + [None] * 80))
        self.assertFalse(g._is_generate_payload({"a": 1}))
        self.assertFalse(g._is_generate_payload("not a payload"))

    def test_video_landscape_rewrite(self):
        p = self._run_proxy("video")
        self.assertEqual(p[0][9], g._MEDIA_TOOL)
        self.assertEqual(p[17], [[1]])
        self.assertEqual(p[54], [])
        self.assertEqual(p[55], [[g._ASPECT_LANDSCAPE]])

    def test_video_portrait_rewrite(self):
        p = self._run_proxy("video", aspect=g._ASPECT_PORTRAIT)
        self.assertEqual(p[0][9], g._MEDIA_TOOL_PORTRAIT)
        self.assertEqual(p[55], [[g._ASPECT_PORTRAIT]])

    def test_music_sets_flag_but_no_video_selectors(self):
        p = self._run_proxy("music")
        self.assertEqual(p[0][9], g._MEDIA_TOOL)
        self.assertEqual(p[17], [[1]])
        self.assertIsNone(p[54])
        self.assertIsNone(p[55])

    def test_no_contextvar_means_no_rewrite(self):
        p = self._payload()
        g._MediaJsonProxy(self._FakeJson()).dumps(p)
        self.assertIsNone(p[0][9])
        self.assertEqual(p[17], [[0]])

    def test_non_generate_payload_passes_through(self):
        other = {"rpc": "CNgdBe", "data": [1, 2, 3]}
        tok = g._media_ctx.set("video")
        try:
            g._MediaJsonProxy(self._FakeJson()).dumps(other)
        finally:
            g._media_ctx.reset(tok)
        self.assertEqual(other, {"rpc": "CNgdBe", "data": [1, 2, 3]})

    def test_quota_text_detection(self):
        for t in ("You've reached your usage limit for music generation",
                  "I can create that video if you upgrade your subscription",
                  "quota exceeded, resets at 7:40 AM"):
            self.assertTrue(g._looks_like_quota(t), t)
        self.assertFalse(g._looks_like_quota("Here's your video!"))
        self.assertFalse(g._looks_like_quota(""))

    def test_poll_ignores_older_prime_turn_text(self):
        """Regression (live 2026-11-14): the prime turn's 'READY' leaked
        into the verdict when the media turn had no text, so a quota-starved
        run reported MEDIA_FAILED 'READY'. Only the newest model turn's
        text is the verdict."""
        import asyncio

        class _Out:
            def __init__(self): self.videos = []; self.media = []
        class _Turn:
            def __init__(self, role, text):
                self.role = role; self.text = text; self.model_output = _Out()
        class _Hist:
            def __init__(self, turns): self.turns = turns
        class _Client:
            async def read_chat(self, cid, limit=2):
                # Newest-first: media turn (no text yet), then prime turn.
                return _Hist([_Turn("model", ""), _Turn("model", "READY")])
        media, text = asyncio.run(g._poll_media(_Client(), "c_x", "music",
                                                timeout=0.3, interval=0.1))
        self.assertIsNone(media)
        self.assertEqual(text, "")

    def test_poll_stops_early_on_repeated_quota_verdict(self):
        """A quota/subscription verdict repeated on the newest turn ends
        the poll early instead of burning the whole timeout."""
        import asyncio
        import time

        class _Out:
            def __init__(self): self.videos = []; self.media = []
        class _Turn:
            def __init__(self, role, text):
                self.role = role; self.text = text; self.model_output = _Out()
        class _Hist:
            def __init__(self, turns): self.turns = turns
        class _Client:
            async def read_chat(self, cid, limit=2):
                return _Hist([_Turn("model", "usage limit reached, resets at 7:40 AM")])
        t0 = time.monotonic()
        media, text = asyncio.run(g._poll_media(_Client(), "c_x", "music",
                                                timeout=60, interval=0.05))
        self.assertIsNone(media)
        self.assertIn("limit", text)
        self.assertLess(time.monotonic() - t0, 5.0)

    def test_media_stopped_carries_cid(self):
        """A stalled media turn must report its conversation id so the
        turn can be re-read with --read-chat afterwards."""
        import asyncio

        class _Out:
            def __init__(self): self.videos = []; self.media = []
        class _Turn:
            def __init__(self, role, text):
                self.role = role; self.text = text; self.model_output = _Out()
        class _Hist:
            def __init__(self, turns): self.turns = turns
        class _Chat:
            cid = "c_test123"
            model = None
            async def send_message(self, prompt):
                return None
        class _Client:
            def start_chat(self):
                return _Chat()
            async def read_chat(self, cid, limit=2):
                return _Hist([_Turn("model", "usage limit reached")])
        with self.assertRaises(g.MediaStopped) as cm:
            asyncio.run(g._generate_media(_Client(), "a song", "music",
                                          timeout=60))
        self.assertEqual(cm.exception.cid, "c_test123")
        self.assertIn("limit", str(cm.exception))


class TestAgentWeb(unittest.TestCase):
    """Web Agent (/agent, live 2026-12-22): send = featureMode 40,
    reads/mutations bundle-evidenced payloads."""

    def test_flags_present_in_source(self):
        src = inspect.getsource(g)
        for flag in ("--agent-web", "--agent-list", "--agent-get",
                     "--agent-search", "--agent-schedules", "--agent-tasks",
                     "--agent-vega-tasks", "--agent-skills",
                     "--agent-connectors", "--agent-pause", "--agent-resume",
                     "--agent-confirm"):
            self.assertIn('"%s"' % flag, src, "missing flag %s" % flag)

    def test_rpc_specs(self):
        self.assertEqual(g._agent_rpc_spec("list"),
                         ("GS7W1", "ListRemyGoals", [], True))
        self.assertEqual(g._agent_rpc_spec("get", "g1")[:3],
                         ("mXV10b", "GetRemyGoal", ["g1"]))
        self.assertEqual(g._agent_rpc_spec("search", "cal")[:3],
                         ("cf1Ioc", "SearchRemyGoals", ["cal"]))
        for action, rpcid, payload, proven in (
                ("schedules", "Ey90Ac", [], True),
                ("tasks", "XPSWpd", [], True),
                ("vega-tasks", "kSgaZb", [], False),
                ("skills", "cCSu7", [], True),
                ("connectors", "SFvMZb", [100, None, True, False], True)):
            rid, _m, pl, pv = g._agent_rpc_spec(action)
            self.assertEqual((rid, pl, pv), (rpcid, payload, proven))

    def test_mutation_rpcids_named(self):
        self.assertEqual(g.AGENT_WEB_MUTATIONS["pause"], ("DH63Df", "PauseTask"))
        self.assertEqual(g.AGENT_WEB_MUTATIONS["resume"], ("uFEB7", "ResumeTask"))
        self.assertEqual(g.AGENT_WEB_MUTATIONS["confirm"], ("ttdQDb", "ConfirmTask"))

    def test_items_dict_shape(self):
        payloads = [[{"goals": [
            {"id": "g1", "title": "Check calendar", "state": "completed"},
            {"goal_id": "g2", "name": "Tidy Drive", "status": 3}]}]]
        items = g._agent_items(payloads)
        self.assertEqual(items[0], {"id": "g1", "title": "Check calendar",
                                    "state": "completed"})
        self.assertEqual(items[1]["id"], "g2")

    def test_items_positional_shape_and_dedupe(self):
        payloads = [[[["g1", "Check calendar", "completed", 1700000000],
                      ["g1", "Check calendar", "completed", 1700000000],
                      ["https://example.com", "not a goal", None]]]]
        items = g._agent_items(payloads)
        self.assertEqual(items, [{"id": "g1", "title": "Check calendar",
                                  "state": "completed"}])

    def test_items_empty_payload_is_empty_not_crash(self):
        self.assertEqual(g._agent_items([]), [])
        self.assertEqual(g._agent_items([[[]]]), [])

    def test_error_classification(self):
        self.assertEqual(g._agent_error_kind(
            "AUTH_EXPIRED: no SNlM0e in /app HTML"), "AUTH_EXPIRED")
        self.assertEqual(g._agent_error_kind("UNAUTHENTICATED"), "AUTH_EXPIRED")
        self.assertEqual(g._agent_error_kind(
            "RPC GS7W1 failed: HTTP 401"), "AUTH_EXPIRED")  # live 2026-12-22
        self.assertEqual(g._agent_error_kind(
            "TIMEOUT: ListRemyGoals (GS7W1) exceeded 15s"), "TIMEOUT")
        self.assertEqual(g._agent_error_kind(
            "ListRemyGoals (GS7W1) returned no data"), "AGENT_RPC_FAILED")

    def test_source_path_default_and_agent(self):
        self.assertEqual(g.BrowserBatchRPC("sid").source_path, "/app")
        self.assertEqual(
            g.BrowserBatchRPC("sid", source_path="/agent").source_path, "/agent")
        self.assertEqual(
            g.BrowserBatchRPC("sid", source_path="agent").source_path, "/agent")

    def test_rpc_body_uses_source_path(self):
        import asyncio
        rpc = g.BrowserBatchRPC("sid", source_path="/agent")
        rpc.at, rpc.bl = "tok", "bl1"
        captured = {}
        class _Resp:
            status_code = 200
            text = '[[["wrb.fr","GS7W1","[[]]",null,null,null,"generic"]]]'
        class _Session:
            async def post(self, url, data=None, headers=None):
                captured.update(data=data, headers=headers)
                return _Resp()
        rpc.session = _Session()
        asyncio.run(rpc.rpc("GS7W1", [], retries=0))
        self.assertIn("source-path=%2Fagent", captured["data"])
        self.assertEqual(captured["headers"]["Referer"],
                         "https://gemini.google.com/agent")

    def test_empty_payloads_fail_not_success(self):
        import asyncio
        orig = g.BrowserBatchRPC
        class _FakeRPC:
            def __init__(self, *a, **k): pass
            async def init(self): return self
            async def rpc(self, rpcid, payload, retries=0):
                return "garbage-no-payload"
            async def close(self): pass
        g.BrowserBatchRPC = _FakeRPC
        try:
            with self.assertRaises(RuntimeError) as cm:
                asyncio.run(g._agent_web_read("sid", "ts", "list", None, 5))
            self.assertIn("GS7W1", str(cm.exception))
        finally:
            g.BrowserBatchRPC = orig

    def test_pointer_shape_source(self):
        src = inspect.getsource(g.GeminiCLI.run)
        for token in ('"agent_web": True', '"payload_proven"',
                      "_agent_web_send", "_agent_mutation"):
            self.assertIn(token, src)



class TestSkillsAndAgentSend(unittest.TestCase):
    """Bundle discovery 2026-12-22: skill CRUD rpcids/payloads,
    Agent send featureMode 40 at inner[49]."""

    def test_skill_rpcids(self):
        self.assertEqual(g.SKILL_RPCS["create"], ("JnAqpb", "CreateManagedSkill"))
        self.assertEqual(g.SKILL_RPCS["delete"], ("SL49ud", "DeleteManagedSkill"))
        self.assertEqual(g.SKILL_RPCS["get"], ("pvBRnd", "GetManagedSkill"))
        self.assertEqual(g.SKILL_RPCS["list"], ("cCSu7", "ListManagedSkills"))

    def test_skill_slug(self):
        self.assertEqual(g._skill_slug("CLI Test 2026!"), "cli-test-2026")
        self.assertEqual(g._skill_slug("MyGem"), "mygem")
        self.assertEqual(g._skill_slug("!!!"), "")

    def test_skill_items_parse(self):
        payloads = [[[[ "uuid-1", "cli-test", "desc", "", True, "/v/1",
                        [[["SKILL.md", "body", "text/markdown"]]]]]]]
        items = g._skill_items(payloads)
        self.assertEqual(items, [{"id": "uuid-1", "name": "cli-test",
                                  "description": "desc", "enabled": True}])
        self.assertEqual(g._skill_items([[[]]]), [])

    def test_feature_mode_injection(self):
        self.assertEqual(g.AGENT_FEATURE_MODE, 40)
        proxy = g._MediaJsonProxy(__import__("json"))
        payload = [[ "prompt" ]] + [None] * 68
        token = g._feature_ctx.set(40)
        try:
            out = proxy.dumps(payload)
        finally:
            g._feature_ctx.reset(token)
        self.assertEqual(json.loads(out)[49], 40)

    def test_skill_flags_present(self):
        src = inspect.getsource(g)
        for flag in ("--create-skill", "--list-skills", "--get-skill",
                     "--delete-skill", "--recommended-skills"):
            self.assertIn('"%s"' % flag, src)


class TestPositionalPromptRegressions(unittest.TestCase):
    """Deep test 2026-12-22: single-word positional prompts were eaten as
    Gem ids; missing upload files surfaced as AUTH_EXPIRED."""

    def _env(self):
        """Subprocess env with a stub gemini_webapi/loguru on PYTHONPATH.

        CI runs without gemini-webapi installed, so both CLIs exit
        DEP_MISSING at import before argument parsing is reached — the
        regressions below then fail for the wrong reason. The stub is
        enough for these auth-failure paths (no client is constructed),
        and makes the tests deterministic with or without the real dep."""
        import tempfile
        home = tempfile.mkdtemp()
        stub = Path(home) / "stub"
        (stub / "gemini_webapi").mkdir(parents=True)
        (stub / "gemini_webapi" / "__init__.py").write_text(
            "class GeminiClient:\n    pass\n")
        (stub / "gemini_webapi" / "client.py").write_text(
            "class Model:\n    BASIC_FLASH = BASIC_LITE = BASIC_THINKING = None\n")
        (stub / "loguru.py").write_text(
            "class _Logger:\n"
            "    def remove(self, *a, **k): pass\n"
            "    def add(self, *a, **k): pass\n"
            "logger = _Logger()\n")
        env = dict(os.environ, HOME=home,
                   PYTHONPATH=str(stub) + os.pathsep + os.environ.get("PYTHONPATH", ""))
        env.pop("GEMINI_SID", None); env.pop("GEMINI_TS", None)
        env.pop("GEMINI_COOKIES_FILE", None)
        return env

    def _run(self, cli, *args):
        import subprocess
        r = subprocess.run([sys.executable, str(ROOT / cli), *args],
                           capture_output=True, text=True, timeout=30,
                           env=self._env(), stdin=subprocess.DEVNULL)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_gem_flag_single_word_prompt(self):
        out = self._run("gemini.py", "-g", "abc123def456", "hello")
        self.assertEqual(out["err"], "AUTH_EXPIRED")   # prompt parsed, no auth

    def test_standalone_deep_research_topic(self):
        for cli in ("gemini.py", "gem-cli.py"):
            out = self._run(cli, "--deep-research", "topic")
            self.assertEqual(out["err"], "AUTH_EXPIRED", cli)

    def test_missing_file_before_auth(self):
        out = self._run("gemini.py", "-f", "/tmp/nope-xyz.pdf", "-p", "sum")
        self.assertEqual(out["err"], "FILE_NOT_FOUND")

    def test_gem_cli_noargs_stdout_is_pure_json(self):
        import subprocess
        r = subprocess.run([sys.executable, str(ROOT / "gem-cli.py")],
                           capture_output=True, text=True, timeout=30,
                           env=self._env(), stdin=subprocess.DEVNULL)
        self.assertEqual(json.loads(r.stdout)["err"], "NO_URL")


class TestCookiesFile(unittest.TestCase):
    """Full-jar import (--cookies-file / GEMINI_COOKIES_FILE), synthetic jars."""

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        self._flag = g._COOKIES_FILE[0]
        self._env = os.environ.pop("GEMINI_COOKIES_FILE", None)
        self._sid = os.environ.pop("GEMINI_SID", None)
        g._COOKIES_FILE[0] = None
        g._COOKIES_JAR_CACHE.clear()

    def tearDown(self):
        g._COOKIES_FILE[0] = self._flag
        g._COOKIES_JAR_CACHE.clear()
        for k, v in (("GEMINI_COOKIES_FILE", self._env), ("GEMINI_SID", self._sid)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _write(self, name, text):
        p = Path(self.dir) / name
        p.write_text(text)
        return str(p)

    def test_header_format(self):
        jar = g._parse_cookies_text(
            "__Secure-1PSID=AAA; __Secure-1PSIDTS=BBB; SAPISID=CCC; SID=DDD")
        self.assertEqual(jar["__Secure-1PSID"], "AAA")
        self.assertEqual(jar["SAPISID"], "CCC")
        jar2 = g._parse_cookies_text("Cookie: __Secure-1PSID=AAA; X=Y=Z")
        self.assertEqual(jar2["X"], "Y=Z")

    def test_netscape_format(self):
        text = ("# Netscape HTTP Cookie File\n"
                ".google.com\tTRUE\t/\tTRUE\t1893456000\t__Secure-1PSID\tAAA\n"
                "#HttpOnly_.google.com\tTRUE\t/\tTRUE\t1893456000\t__Secure-1PSIDTS\tBBB\n"
                ".example.com\tTRUE\t/\tTRUE\t1893456000\tOTHER\tZZZ\n")
        jar = g._parse_cookies_text(text)
        self.assertEqual(jar, {"__Secure-1PSID": "AAA", "__Secure-1PSIDTS": "BBB"})

    def test_json_dict_and_list(self):
        self.assertEqual(g._parse_cookies_text('{"__Secure-1PSID": "AAA", "SID": "S"}')
                         ["__Secure-1PSID"], "AAA")
        jar = g._parse_cookies_text(json.dumps([
            {"name": "__Secure-1PSID", "value": "AAA", "domain": ".google.com"},
            {"name": "X", "value": "1", "domain": ".example.com"},
            {"name": "bad"}]))
        self.assertEqual(jar, {"__Secure-1PSID": "AAA"})

    def test_mangled_underscore_repaired(self):
        # Real export seen 2026-12-22: _Secure-1PSID (one underscore eaten).
        jar = g._parse_cookies_text("_Secure-1PSID=AAA; __Secure-1PSIDTS=BBB")
        self.assertEqual(jar["__Secure-1PSID"], "AAA")
        self.assertNotIn("_Secure-1PSID", jar)

    def test_missing_1psid_rejected(self):
        p = self._write("bad.txt", "SID=only; SAPISID=x")
        with self.assertRaises(ValueError):
            g._load_cookies_file(p)
        with self.assertRaises(ValueError):
            g._load_cookies_file(str(Path(self.dir) / "nope.txt"))

    def test_resolve_precedence_env_then_file_then_cache(self):
        p = self._write("jar.txt", "__Secure-1PSID=FILE; __Secure-1PSIDTS=FTS; SID=S")
        os.environ["GEMINI_COOKIES_FILE"] = p
        self.assertEqual(g.resolve_auth(), ("FILE", "FTS"))
        self.assertEqual(g._LAST_AUTH_SRC, "cookies-file")
        os.environ["GEMINI_SID"] = "ENV"
        self.assertEqual(g.resolve_auth()[0], "ENV")   # explicit env wins
        del os.environ["GEMINI_SID"]
        # flag wins over env file
        p2 = self._write("jar2.txt", "__Secure-1PSID=FLAG; __Secure-1PSIDTS=GTS")
        g._COOKIES_FILE[0] = p2
        self.assertEqual(g.resolve_auth(), ("FLAG", "GTS"))

    def test_jar_for_mismatch_rejected(self):
        p = self._write("jar.txt", "__Secure-1PSID=FILE; SID=S; SAPISID=P")
        os.environ["GEMINI_COOKIES_FILE"] = p
        src, jar = g._cookie_jar_for("FILE")
        self.assertEqual(src, "cookies-file")
        self.assertEqual(jar["SAPISID"], "P")
        # Different session resolved: file jar must not be mixed in.
        orig = g._browser_cookie_jars
        g._browser_cookie_jars = lambda preferred=None: []
        try:
            src, jar = g._cookie_jar_for("OTHER")
        finally:
            g._browser_cookie_jars = orig
        self.assertNotEqual(src, "cookies-file")
        self.assertEqual(jar, {})

    def test_candidates_include_file_after_env(self):
        p = self._write("jar.txt", "__Secure-1PSID=FILE; __Secure-1PSIDTS=FTS")
        os.environ["GEMINI_COOKIES_FILE"] = p
        orig = (g._load_auth_cache, g._local_browser_candidates, g._cdp_cookies)
        g._load_auth_cache = lambda: ("CACHE", "CTS")
        g._local_browser_candidates = lambda preferred=None: []
        g._cdp_cookies = lambda: (None, None)
        try:
            srcs = [s for s, _, _ in g._auth_candidates()]
        finally:
            g._load_auth_cache, g._local_browser_candidates, g._cdp_cookies = orig
        self.assertEqual(srcs, ["cookies-file", "cache"])

    def test_make_client_seeds_full_jar_only_on_match(self):
        p = self._write("jar.txt", "__Secure-1PSID=FILE; __Secure-1PSIDTS=FTS; SAPISID=P")
        os.environ["GEMINI_COOKIES_FILE"] = p

        class FakeCookies:
            def __init__(self): self.sets = {}
            def set(self, k, v, domain=None, secure=None): self.sets[k] = v

        class FakeClient:
            def __init__(self, secure_1psid=None, secure_1psidts=None):
                self._cookies = FakeCookies()

        orig = g.GeminiClient
        g.GeminiClient = FakeClient
        try:
            c = g._make_client("FILE", "FTS")
            self.assertEqual(c._cookies.sets.get("SAPISID"), "P")
            c2 = g._make_client("OTHER", "X")
            self.assertEqual(c2._cookies.sets, {})
        finally:
            g.GeminiClient = orig

    @unittest.skipIf(CLI is None, "gem-cli.py needs gemini-webapi")
    def test_gem_cli_parity(self):
        p = self._write("jar.txt", "__Secure-1PSID=FILE; __Secure-1PSIDTS=FTS")
        os.environ["GEMINI_COOKIES_FILE"] = p
        CLI._COOKIES_JAR_CACHE.clear()
        self.assertEqual(CLI.resolve_auth(), ("FILE", "FTS"))


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestCyc236haLiveFixes(unittest.TestCase):
    """Live cyc236ha 2026-12-22: real Remy rows, get/search payloads proven,
    media poll deadline, DR pointer cid."""

    def test_get_search_payloads_proven(self):
        self.assertTrue(g._agent_rpc_spec("get", "c_x")[3])
        self.assertTrue(g._agent_rpc_spec("search", "System")[3])

    def test_items_real_remy_row_shape(self):
        # Synthetic row modelled on live shape; invented values.
        row = ["c_0123456789abcdef", "Invented Task", 3, None, "gemini_app",
               None, "Did an invented thing.", None, None,
               "2026-12-16T10:57:50.702082547Z", None, None, None,
               "c_0123456789abcdef", "", "Did an invented thing.", None,
               [1, 2], None, False, [3, 4]]
        items = g._agent_items([[[row], ""]])
        self.assertEqual(items, [{
            "id": "c_0123456789abcdef", "title": "Invented Task", "state": 3,
            "channel": "gemini_app", "summary": "Did an invented thing.",
            "updated": "2026-12-16T10:57:50.702082547Z"}])

    def test_media_poll_deadline_terminates(self):
        import asyncio
        class _Turn:
            role = "model"; text = "_923"
            class model_output: videos = []; media = []
        class _Hist: turns = [_Turn()]
        class _Chat:
            cid = "c_fake"
            async def send_message(self, *a, **k): return None
        class _Client:
            def start_chat(self): return _Chat()
            async def read_chat(self, cid, limit=2): return _Hist()
        with self.assertRaises(g.MediaStopped) as cm:
            asyncio.run(g._generate_media(_Client(), "ball", "video",
                                          timeout=5.5))
        self.assertEqual(cm.exception.kind, "timeout")
        self.assertEqual(cm.exception.cid, "c_fake")
        self.assertIn("MEDIA_TIMEOUT", str(cm.exception))

    def test_pointer_carries_cid(self):
        import io, tempfile
        from contextlib import redirect_stdout
        cli = g.GeminiCLI()
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write("x"); path = f.name
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.pointer(g.Path(path), deep_research=True, cid="c_abc123")
        p = json.loads(buf.getvalue())
        self.assertEqual(p["cid"], "c_abc123")
        self.assertTrue(p["dr"])


class TestAgentTaskFiles(unittest.TestCase):
    """Long Agent tasks + [file-tag:] retrieval (2026-12-22): a 7m17s
    sandbox-VM coding task ended with `[file-tag: NAME.patch]` and no
    downloadable attachment; retrieval is the in-conversation
    sha256/size + base64-parts protocol. Fakes only, no network."""

    def _fake_client(self, replies):
        """Client whose chat answers scripted replies in order and
        records prompts + start_chat metadata."""
        state = {"prompts": [], "metadata": [], "replies": list(replies)}

        class _Resp:
            def __init__(self, text): self.text = text

        class _Chat:
            cid = "c_fake_task"

            async def send_message(self, prompt):
                state["prompts"].append(prompt)
                return _Resp(state["replies"].pop(0))

        class _Client:
            def start_chat(self, metadata=None):
                state["metadata"].append(metadata)
                return _Chat()

        return _Client(), state

    def _fetch_replies(self, data, corrupt_part=None, bad_sha=False):
        import base64 as _b64
        import gzip as _gz
        import hashlib as _hl
        sha = "0" * 64 if bad_sha else _hl.sha256(data).hexdigest()
        enc = _b64.b64encode(_gz.compress(data, 9, mtime=0)).decode()
        replies = [f"SHA256 {sha}\nSIZE {len(data)}\nGZB64 {len(enc)}"]
        n = g._fetch_part_count(len(enc))
        chunk = g._fetch_chunk_len(len(enc), n)
        replies.append("\n".join(
            f"PART{i}_SHA256 "
            + _hl.sha256(enc[(i - 1) * chunk:i * chunk].encode()).hexdigest()
            for i in range(1, n + 1)))
        for i in range(1, n + 1):
            part = enc[(i - 1) * chunk:i * chunk]
            if corrupt_part == i:
                replies.append("no markers here")
            replies.append(f"PART{i}_START\n{part}\nPART{i}_END")
        return replies

    def test_parse_file_tags_dedup_order(self):
        text = ("done [file-tag: a.patch] and [file-tag: b.txt]\n"
                "again [file-tag: a.patch] [file-tag:  c.log ]")
        self.assertEqual(g._parse_file_tags(text),
                         ["a.patch", "b.txt", "c.log"])
        self.assertEqual(g._parse_file_tags("no files"), [])
        self.assertEqual(g._parse_file_tags(""), [])

    def test_parse_fetch_metadata_good_and_bad(self):
        sha = "ab" * 32
        self.assertEqual(
            g._parse_fetch_metadata(
                f"SHA256 {sha}\nSIZE 12345\nGZB64 4000"),
            (sha, 12345, 4000))
        self.assertEqual(   # surrounding prose tolerated, case folded
            g._parse_fetch_metadata(
                f"ok\nSHA256 {sha.upper()}\nSIZE 7\nGZB64 24\n"),
            (sha, 7, 24))
        self.assertIsNone(g._parse_fetch_metadata("NOT_FOUND"))
        self.assertIsNone(g._parse_fetch_metadata(f"SHA256 {sha}"))
        self.assertIsNone(g._parse_fetch_metadata("SIZE 10"))
        self.assertIsNone(g._parse_fetch_metadata(
            f"SHA256 {sha}\nSIZE 10"))          # GZB64 missing
        self.assertIsNone(g._parse_fetch_metadata(
            "SHA256 xyz\nSIZE 10\nGZB64 24"))

    def test_extract_part_fences_whitespace(self):
        self.assertEqual(
            g._extract_part("PART1_START\n```\nQUJD\nREVG\n```\nPART1_END", 1),
            "QUJDREVG")
        self.assertEqual(
            g._extract_part("pre PART2_START QUJD REVG PART2_END post", 2),
            "QUJDREVG")
        self.assertIsNone(g._extract_part("PART1_START QUJD", 1))
        self.assertIsNone(g._extract_part("PART1_START !!! PART1_END", 1))
        self.assertIsNone(g._extract_part("PART2_START QUJD PART2_END", 1))

    def test_fetch_part_count_math(self):
        self.assertEqual(g._fetch_part_count(0), 1)
        self.assertEqual(g._fetch_part_count(100), 1)
        # 12000 gzip-b64 chars per part
        self.assertEqual(g._fetch_part_count(12000), 1)
        self.assertEqual(g._fetch_part_count(12001), 2)
        self.assertEqual(g._fetch_part_count(12000 * 64), 64)
        self.assertEqual(g._fetch_part_count(12000 * 64 + 1), 65)

    def test_agent_web_send_resumes_cid(self):
        import asyncio
        client, state = self._fake_client(["follow-up reply"])
        text, cid = asyncio.run(g._agent_web_send(
            client, "next", timeout=5, cid="c_existing"))
        self.assertEqual((text, cid), ("follow-up reply", "c_fake_task"))
        self.assertEqual(state["metadata"], [["c_existing", ""]])
        client, state = self._fake_client(["fresh reply"])
        asyncio.run(g._agent_web_send(client, "hi", timeout=5))
        self.assertEqual(state["metadata"], [None])

    def test_agent_model_resolution(self):
        # Regression 2026-12-23: agent sends ignored -m entirely.
        class _M:
            def __init__(self, name):
                self.model_name = name
                self.model_id = "id-" + name
            def __str__(self): return self.model_name
        class _Client:
            def list_models(self):
                return [_M("gemini-auto"), _M("gemini-helium"),
                        _M("gemini-neon")]
        c = _Client()
        self.assertEqual(g._agent_model(c), (None, False))
        self.assertEqual(g._agent_model(c, "auto"), (None, False))
        self.assertEqual(g._agent_model(c, "helium"),
                         ("gemini-helium", False))
        self.assertEqual(g._agent_model(c, "neon"),
                         ("gemini-neon", False))
        self.assertEqual(g.friendly_model_label("gemini-helium"),
                         "gemini-helium")
        self.assertEqual(g.friendly_model_label(None), "default")

    def test_agent_web_send_passes_model_and_thinking(self):
        import asyncio
        state = {}
        class _Resp:
            text = "ok"
        class _Chat:
            cid = "c_fake_task"
            async def send_message(self, prompt, **kwargs):
                state["send_kwargs"] = kwargs
                return _Resp()
        class _Client:
            def start_chat(self, **kwargs):
                state["chat_kwargs"] = kwargs
                return _Chat()
        text, cid = asyncio.run(g._agent_web_send(
            _Client(), "hi", timeout=5, model="gemini-helium",
            extended_thinking=True))
        self.assertEqual((text, cid), ("ok", "c_fake_task"))
        self.assertEqual(state["chat_kwargs"],
                         {"model": "gemini-helium"})
        self.assertEqual(state["send_kwargs"],
                         {"extended_thinking": True})
        # No model requested: start_chat gets no model kwarg at all
        # (account default, and old fake clients keep working).
        asyncio.run(g._agent_web_send(_Client(), "hi", timeout=5))
        self.assertEqual(state["chat_kwargs"], {})
        self.assertEqual(state["send_kwargs"], {})

    def test_agent_web_send_captures_progress_labels(self):
        # Task turns stream progress labels in `thoughts`; only the
        # final label survives post-hoc, so capture live, deduped.
        import asyncio
        class _Chunk:
            def __init__(self, text, thoughts=""):
                self.text = text
                self.thoughts = thoughts
        class _Chat:
            cid = "c_fake_task"
            async def send_message_stream(self, prompt, **kwargs):
                yield _Chunk("", "Preparing your command execution")
                yield _Chunk("partial", "Preparing your command execution")
                yield _Chunk("done", "Running exact bash commands")
        class _Client:
            def start_chat(self, **kwargs):
                return _Chat()
        progress = []
        text, cid = asyncio.run(g._agent_web_send(
            _Client(), "hi", timeout=5, progress=progress))
        self.assertEqual((text, cid), ("done", "c_fake_task"))
        self.assertEqual([p["label"] for p in progress],
                         ["Preparing your command execution",
                          "Running exact bash commands"])
        self.assertTrue(all(isinstance(p["t"], float) for p in progress))

    def test_parse_upload_reply_unwraps_search_redirect(self):
        sha = "a" * 64
        text = (f"SHA256 {sha}\nSIZE 133613\n"
                "tmpfiles.org [https://www.google.com/search?q="
                "https://tmpfiles.org/wWAs4gGlWP6k/x.patch]"
                "(https://www.google.com/search?q="
                "https://tmpfiles.org/wWAs4gGlWP6k/x.patch)")
        self.assertEqual(
            g._parse_upload_reply(text),
            ("https://tmpfiles.org/wWAs4gGlWP6k/x.patch", sha, 133613))
        self.assertIsNone(g._parse_upload_reply("NOT_FOUND"))

    def test_fetch_via_upload_with_confirm_turn(self):
        import asyncio, hashlib, tempfile
        data = b"patch-bytes" * 100
        sha = hashlib.sha256(data).hexdigest()
        reply = (f"SHA256 {sha}\nSIZE {len(data)}\n"
                 "https://tmpfiles.org/AbCd1234/x.patch")
        client, state = self._fake_client(
            ["Are you sure you want to proceed with this action?",
             reply])
        with tempfile.TemporaryDirectory() as td:
            ptr = asyncio.run(g._agent_fetch_file_upload(
                client, "c_fake_task", "x.patch", td, timeout=5,
                downloader=lambda url: data))
            self.assertEqual(ptr["via"], "upload")
            self.assertEqual(ptr["sha256"], sha)
            with open(ptr["f"], "rb") as fh:
                self.assertEqual(fh.read(), data)

    def test_fetch_reassembly_multipart(self):
        import asyncio, hashlib, tempfile
        import os as _os
        data = _os.urandom(51200)               # incompressible -> >3 parts
        client, state = self._fake_client(self._fetch_replies(data))
        with tempfile.TemporaryDirectory() as td:
            ptr = asyncio.run(g._agent_fetch_file(
                client, "c_fake_task", "out.patch", td, timeout=5, via="parts"))
            self.assertEqual(ptr["s"], len(data))
            self.assertGreaterEqual(ptr["parts"], 3)
            self.assertEqual(ptr["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(Path(ptr["f"]).read_bytes(), data)
        # every turn resumed the same conversation
        self.assertTrue(all(m == ["c_fake_task", ""]
                            for m in state["metadata"]))

    def test_fetch_one_retry_success(self):
        import asyncio, tempfile
        import os as _os
        data = _os.urandom(40000)               # multi-part, part 2 flaky
        client, _ = self._fake_client(
            self._fetch_replies(data, corrupt_part=2))
        with tempfile.TemporaryDirectory() as td:
            ptr = asyncio.run(g._agent_fetch_file(
                client, "c_fake_task", "out.bin", td, timeout=5, via="parts"))
            self.assertEqual(Path(ptr["f"]).read_bytes(), data)

    def test_fetch_sha_mismatch_writes_nothing(self):
        import asyncio, tempfile
        data = b"hello agent vm"
        client, _ = self._fake_client(
            self._fetch_replies(data, bad_sha=True))
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(g.AgentFetchError):
                asyncio.run(g._agent_fetch_file(
                    client, "c_fake_task", "out.bin", td, timeout=5, via="parts"))
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_fetch_missing_file_and_oversize(self):
        import asyncio, tempfile
        client, _ = self._fake_client(["NOT_FOUND"])
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(g.AgentFetchError):
                asyncio.run(g._agent_fetch_file(
                    client, "c_fake_task", "nope.patch", td, timeout=5, via="parts"))
        big = 12000 * 65
        client, _ = self._fake_client(
            [f"SHA256 {'ab' * 32}\nSIZE {big}\nGZB64 {big}"])
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(g.AgentFetchError) as cm:
                asyncio.run(g._agent_fetch_file(
                    client, "c_fake_task", "big.bin", td, timeout=5, via="parts"))
            self.assertIn(str(big), str(cm.exception))

    def test_agent_task_pointer_files_field(self):
        ptr = g._agent_task_pointer(
            "/tmp/reply.md", 5213, "c_b8fake", 436.8,
            "done\n[file-tag: x.patch]\n[file-tag: y.log]")
        self.assertEqual(ptr, {"ok": True, "f": "/tmp/reply.md",
                               "s": 5213, "agent_web": True,
                               "c": "c_b8fake", "t": 436.8,
                               "files": ["x.patch", "y.log"]})
