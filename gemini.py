#!/usr/bin/env python3
"""
gemini — AI-agent-native, token-efficient CLI for Gemini Web + Gems.
Combines gem-cli (shared Gems, token-efficient output) + gemini.py (Gem CRUD, chat history).

Always writes response to file; stdout gets a compact pointer JSON.
5-tier auth: env vars → cached file → browser cookie scan → retry → login.

Output: {"ok":true,"f":"./out.md","s":1234,"b":2,"imgs":3,
         "model":"gemini-3-flash","gem":"GemName","c":"c_xxx","t":5}

Repo: lesterppo/hermes-gem-cli (primary), lesterppo/gemini-web-cli (historical)
"""
import asyncio, argparse, base64, contextvars, gzip, hashlib, json, math, os, re, shutil, shlex, subprocess, sys, time, webbrowser, xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

# ── WSL2 fix: curl_cffi hangs on WSL2 → urllib-based session ──
# On WSL2, curl_cffi's async requests hang indefinitely. Native Linux
# and GitHub Actions work fine with curl_cffi. Detect at import time.
def _is_wsl2() -> bool:
    """Return True if running on WSL2 (where curl_cffi hangs)."""
    try:
        with open("/proc/version") as f:
            return "microsoft" in f.read().lower()
    except Exception:
        return False

# SNlM0e is dead (Jul 2026); tokens fetched from gemini.google.com/app.
def _wsl2_init_fix():
    try:
        import json, os, re, urllib.request, urllib.parse, random as _random
        from pathlib import Path

        # Import urllib session wrapper
        _here = Path(__file__).resolve().parent
        if str(_here) not in __import__("sys").path:
            __import__("sys").path.insert(0, str(_here))
        from urllib_session import UrllibSession

        import gemini_webapi.utils.get_access_token as _gat

        async def _patched_get_access_token(base_cookies, proxy=None, verbose=False, verify=True):
            s = UrllibSession(impersonate="chrome", timeout=30)
            if isinstance(base_cookies, dict):
                for k, v in base_cookies.items():
                    if v: s.cookies.set(k, v, domain=".google.com")
            else:
                try:
                    for c in base_cookies.jar:
                        s.cookies.set(c.name, c.value, domain=c.domain, path=c.path)
                except Exception:
                    for k, v in dict(base_cookies).items():
                        if v: s.cookies.set(k, v, domain=".google.com")
            try:
                r = await s.get("https://gemini.google.com/app")
                html = r.text
                bl = (re.search(r'"cfb2h":\s*"(.*?)"', html) or [None,None])[1]
                sid = (re.search(r'"FdrFJe":\s*"(.*?)"', html) or [None,None])[1]
                lang = (re.search(r'"TuX5cc":\s*"(.*?)"', html) or [None,None])[1]
                pid = (re.search(r'"qKIAYe":\s*"(.*?)"', html) or [None,None])[1]
                return (None, bl, sid, lang, pid or "feeds/mcudyrk2a4khkz", s)
            except Exception:
                return (None, None, None, None, None, s)

        _gat.get_access_token = _patched_get_access_token
        # Also patch the client module's reference (the one init() actually calls)
        try:
            import gemini_webapi.client as _client_mod
            _client_mod.get_access_token = _patched_get_access_token
        except Exception:
            pass
    except Exception:
        pass

if _is_wsl2():
    _wsl2_init_fix()

# ── Dependencies ─────────────────────────────────────────────

try:
    from gemini_webapi import GeminiClient
    from gemini_webapi.client import Model as GeminiModel
except ImportError:
    # Exiting here is right for the CLI, but it also kills anything that merely
    # IMPORTS this module (tests, tooling) — so only the entry point exits.
    # --agent drives the Android app over adb and needs none of the web deps.
    if __name__ == "__main__" and not any(a == "--agent" for a in sys.argv[1:]):
        print(json.dumps({"ok": False, "err": "DEP_MISSING",
                          "msg": "gemini-webapi not installed. Run: pip install gemini-webapi"}))
        sys.exit(1)
    GeminiClient = None
    GeminiModel = None

try:
    import loguru as _loguru
    _loguru.logger.remove()
    _loguru.logger.add(sys.stderr, level="ERROR", format="<red>[gemini]</red> {message}")
except ImportError:                                   # optional at import time
    _loguru = None

# ── Paths ────────────────────────────────────────────────────

AUTH_CACHE = Path.home() / ".gemini-cli" / "auth.json"
GEM_HOME = Path.home() / ".gemini-cli"
SEARCH_GEM_PROMPT = Path(__file__).resolve().parent / "search-gem-prompt.txt"
SEARCH_GEM_NAME = "Gemini search"
SEARCH_GEM_DESC = "Headless Search Grounding Proxy — ultra-dense positional-array JSON for AI agents"

# ── Auth ─────────────────────────────────────────────────────

_GEM_URL_RE = re.compile(r'gemini\.google\.com/gem/([a-zA-Z0-9_-]+)')

_AUTH_ERROR_PATTERNS = [
    "UNAUTHENTICATED", "cookies have expired", "session is not authenticated",
    "error code: 1100", "User is not authenticated",
]
_RATE_LIMIT_PATTERNS = [
    "error code: 1097", "rate limit", "too many requests",
    "quota exceeded", "resource has been exhausted",
]

def extract_gem_id(url: str) -> str:
    m = _GEM_URL_RE.search(url)
    if m: return m.group(1)
    if '/' not in url and ' ' not in url and len(url) >= 5: return url
    raise ValueError(f"Cannot extract Gem ID from: {url}")

def is_auth_error(msg: str) -> bool:
    u = msg.upper()
    return any(p.upper() in u for p in _AUTH_ERROR_PATTERNS)

def is_rate_limit(msg: str) -> bool:
    u = msg.upper()
    return any(p.upper() in u for p in _RATE_LIMIT_PATTERNS)

def error_kind(msg: str) -> str:
    if is_auth_error(msg): return "AUTH_EXPIRED"
    if is_rate_limit(msg): return "RATE_LIMIT"
    return "GEN_FAILED"

# ── Model labels ─────────────────────────────────────────────

_MODEL_LABEL_MAP = {
    "BASIC_FLASH": "flash+standard",  "PLUS_FLASH": "flash+plus",
    "ADVANCED_FLASH": "flash+extended", "BASIC_PRO": "pro+standard",
    "PLUS_PRO": "pro+plus", "ADVANCED_PRO": "pro+extended",
    "BASIC_LITE": "lite+standard", "PLUS_LITE": "lite+plus",
    "ADVANCED_LITE": "lite+extended",
    "BASIC_THINKING": "thinking+standard", "PLUS_THINKING": "thinking+plus",
    "ADVANCED_THINKING": "thinking+extended",
    "gemini-3-flash": "flash", "gemini-3-pro": "pro",
    "gemini-3-flash-lite": "lite", "gemini-3.5-flash-lite": "lite",
    "Flash-Lite": "lite", "gemini-flash-lite": "lite",
    "gemini-flash": "flash", "gemini-pro": "pro",
    "gemini-3-flash-thinking": "thinking", "3.5 Flash-Lite": "lite",
    # Live web names (2026-11-14 picker): the WebAPI registry lists only
    # the account default, labelled "auto" in pointers.
    "gemini-自動": "auto", "4 Hydrogen": "hydrogen",
}

_LITE_MODEL_DICT = {
    "model_name": "Flash-Lite",
    "model_header": {
        "x-goog-ext-525001261-jspb": '[1,null,null,null,"8c46e95b1a07cecc",null,null,0,[4],null,null,1]',
        "x-goog-ext-73010989-jspb": "[0]",
        "x-goog-ext-73010990-jspb": "[0]",
    },
}

_MODEL_ALIASES = {"pro": "PRO", "flash": "FLASH", "fast": "FLASH",
                   "thinking": "THINKING", "think": "THINKING", "lite": "LITE",
                   # Web picker names (2026-11-14): "Quick answers" is 3.5 Flash-Lite.
                   "flash-lite": "LITE", "3.5 flash-lite": "LITE", "3.5-flash-lite": "LITE"}
# Web picker names for "Everyday help" (4 Hydrogen). Hydrogen is NOT a
# registered WebAPI model name — the registry lists only the account
# default (auto) — so these resolve to that registered default instead
# of failing. See resolve_model_string.
_HYDROGEN_NAMES = {"hydrogen", "4 hydrogen", "hydrogen medium"}
_THINKING_ALIASES = {"standard": "BASIC", "basic": "BASIC",
                      "plus": "PLUS", "extended": "ADVANCED", "advanced": "ADVANCED",
                      # Web picker "Thinking level" names (2026-11-14).
                      "low": "BASIC", "medium": "PLUS", "high": "ADVANCED"}

def friendly_model_label(model) -> str:
    # No -m: the account default is used, and "None" in the pointer read like a bug
    # (it was one). Say what actually happened instead.
    if model is None:
        return "default"
    if isinstance(model, dict):
        return _MODEL_LABEL_MAP.get(model.get("model_name", ""), model.get("model_name", "lite"))
    if hasattr(model, 'name'):
        return _MODEL_LABEL_MAP.get(model.name, model.name.lower())
    if getattr(model, 'model_name', None):
        return _MODEL_LABEL_MAP.get(model.model_name,
                                    model.model_name.lower())
    if isinstance(model, str):
        return _MODEL_LABEL_MAP.get(model, model.lower())
    return str(model)


def _read_stdin_if_piped(timeout: float = 2.0) -> str:
    """Read piped stdin without hanging forever on an open pipe.

    The CLI appends piped stdin to -p (and accepts a bare piped prompt),
    but a plain sys.stdin.read() blocks until EOF. An agent harness that
    spawns the CLI with an open stdin pipe hangs forever with no output
    and no timeout (live-verified 2026-11-14: direct chat with -p hung
    with zero output; stdin=/dev/null answered in seconds). Wait briefly
    for the first byte; if nothing arrives, treat stdin as empty. A real
    pipe (cat/echo) has its data buffered immediately, so it is still
    consumed; a tty is never read here.
    """
    if sys.stdin.isatty():
        return ""
    try:
        import select
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        if not ready:
            return ""
    except Exception:
        return ""
    try:
        return sys.stdin.read().strip()
    except Exception:
        return ""


def _dr_is_stub(text) -> bool:
    """True when a deep-research result is a stub, not a report.

    Live-verified 2026-11-14: with plan creation failing, the fallback
    generate returns a plan-acknowledgement sentence (~80 chars) instead
    of a report. Reporting ok:true for that misleads agents into thinking
    the research ran. Deep-research reports are long; anything under 200
    chars is a stub.
    """
    if not text:
        return True
    return len(str(text).strip()) < 200


def _dr_report_text(obj) -> str | None:
    """Best report text for a deep-research result.

    Live 2026-11-16 (chat c_5e9dd188fd4c5e5b): Gemini delivers the finished
    report as an immersive document attached to the turn; the reply text is
    only a short notice ("I've completed your research", 91 chars). The run
    path used to report that notice as ok:true with s=91 — a CLI extraction
    miss, not a server failure. Prefer the document: gemini-webapi 2.1.1's
    DeepResearchResult carries it as .document (and its .text already prefers
    it); a ModelOutput carries it as .deep_research_document. Reply text is
    only the fallback for a run that produced no document.
    """
    try:
        doc = getattr(obj, "document", None)  # DeepResearchResult
        if doc is not None and getattr(doc, "content", ""):
            return doc.content
    except Exception:
        pass
    try:
        doc = getattr(obj, "deep_research_document", None)  # ModelOutput
        if doc is not None and getattr(doc, "content", ""):
            return doc.content
    except Exception:
        pass
    try:
        t = getattr(obj, "text", None)
        if isinstance(t, str) and t.strip():
            return t
    except Exception:
        pass
    return None


def _supports(fn, param: str) -> bool:
    """True when a library callable accepts `param` (lib versions drift)."""
    try:
        import inspect
        return param in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def resolve_model_enum(model_str: str | None, thinking: str | None = None):
    if not model_str: return None
    tier = _THINKING_ALIASES.get(thinking.lower().strip(), thinking.upper()) if thinking else None
    mtype = _MODEL_ALIASES.get(model_str.lower().strip())
    if mtype is None: return model_str
    if mtype == "LITE": return dict(_LITE_MODEL_DICT)
    if tier:
        try: return GeminiModel[f"{tier}_{mtype}"]
        except (KeyError, TypeError): return model_str
    return model_str

def resolve_model_string(client, model_str: str) -> str:
    q = model_str.lower().strip()
    if q == "auto":
        # Account default (the Task tab composer's Auto): no model
        # header, Google picks. Returning the literal "auto" would
        # fail on accounts whose registered name is localised
        # (e.g. gemini-自動).
        return None
    if q in ("thinking", "think"):
        try: return GeminiModel.BASIC_THINKING
        except AttributeError: pass
    try:
        available = client.list_models()
        known = {"8c46e95b1a07cecc": "Flash-Lite",
                 "56fdd199312815e2": "gemini-3-flash",
                 "e6fa609c3fa255c0": "gemini-3-pro"}
        name_map = {known.get(m.model_id, str(m).lower()):
                     known.get(m.model_id, str(m)) for m in available}
    except Exception:
        return model_str
    if q in name_map: return name_map[q]
    matches = [v for k, v in name_map.items() if q in k]
    if len(matches) == 1: return matches[0]
    if q in ("flash", "fast"):
        hit = next((v for k, v in name_map.items()
                    if "flash" in k and "lite" not in k and "thinking" not in k), None)
        if hit: return hit
    if q in ("pro",):
        hit = next((v for k, v in name_map.items()
                    if "pro" in k and "thinking" not in k), None)
        if hit: return hit
    if q in ("lite",):
        matches = [v for k, v in name_map.items() if "flash-lite" in k.lower() or "lite" in k.lower()]
        if matches: return matches[0]
        return dict(_LITE_MODEL_DICT)
    # Web picker name for "Everyday help" (4 Hydrogen): not a registered
    # WebAPI model name. Accept it and use the registry's default (the
    # account's auto model — the same default a bare run uses), instead of
    # passing an unknown name to generate_content.
    if q.replace("-", " ") in _HYDROGEN_NAMES and len(name_map) == 1:
        return next(iter(name_map.values()))
    # No live-registry match: the server no longer registers the old
    # gemini-3-* names (live-verified 2026-11-14: the registry lists only
    # "gemini-自動"). Fall back to the Model enum — the library maps it
    # onto the account's equivalent registered model. Returning the raw
    # string fails in generate_content with "Unknown model name".
    mtype = _MODEL_ALIASES.get(q)
    if mtype is not None:
        try:
            return GeminiModel[f"BASIC_{mtype}"]
        except (AttributeError, KeyError, TypeError):
            pass
    return model_str


def resolve_model(client, model_str: str | None, thinking: str | None = None):
    """Resolve -m/--thinking to (model, extended_thinking) for generate_content.

    `model` is whatever generate_content accepts (a Model enum, a registered
    name string, or None). `extended_thinking` is True only when the caller
    asked for the high/extended tier on a model that has no Model-enum
    thinking variant.

    Why this exists (2026-11-16): `-m hydrogen --thinking high` failed with
    GEN_FAILED "Unknown model name: 'hydrogen'". The thinking path went
    through resolve_model_enum, which returns the raw string for any name
    outside _MODEL_ALIASES — and Hydrogen is a web-picker name, not a
    registered WebAPI model, so it has no enum variant (there is no
    ADVANCED_HYDROGEN in gemini-webapi's Model). Fix: Hydrogen resolves to
    the registry default (the auto model) via resolve_model_string, and the
    high tier is carried as the library's extended_thinking flag on
    generate_content instead of as an enum. Non-Hydrogen models keep the
    exact enum path they had before (flash+high -> ADVANCED_FLASH, etc.).
    """
    if not model_str and not thinking:
        return None, False
    q = (model_str or "").lower().strip()
    if q.replace("-", " ") in _HYDROGEN_NAMES and thinking:
        tier = _THINKING_ALIASES.get(thinking.lower().strip(), thinking.upper())
        return resolve_model_string(client, model_str), tier == "ADVANCED"
    if thinking:
        return resolve_model_enum(model_str, thinking), False
    return resolve_model_string(client, model_str), False


# ── 5-tier auth chain ────────────────────────────────────────

def _load_auth_cache() -> tuple:
    try:
        if AUTH_CACHE.exists():
            d = json.loads(AUTH_CACHE.read_text())
            sid = d.get("__Secure-1PSID") or d.get("sid")
            ts = d.get("__Secure-1PSIDTS") or d.get("ts")
            if sid: return sid, ts
    except Exception: pass
    return None, None

def _save_auth_cache(sid: str, ts: str | None):
    AUTH_CACHE.parent.mkdir(parents=True, exist_ok=True)
    AUTH_CACHE.write_text(json.dumps({
        "__Secure-1PSID": sid, "__Secure-1PSIDTS": ts or "",
        "updated": datetime.now(timezone.utc).isoformat(),
    }))

def _cdp_cookies(cdp_url: str | None = None) -> tuple:
    """Live cookies from an already-running CDP browser.

    This is the preferred source: no browser launch (the daemon is already up),
    no user action, no decryption of the browser's on-disk cookie DB. Run in a
    subprocess because the sync Playwright API cannot start inside a running
    asyncio loop, and gemini.py drives its client from one.
    """
    url = (cdp_url or os.getenv("GEMINI_CDP_URL") or os.getenv("GEM_PW_CDP")
           or "http://127.0.0.1:9223")
    if os.getenv("GEMINI_NO_CDP"):
        return None, None
    snippet = (
        "import json,sys\n"
        "try:\n"
        "    from playwright.sync_api import sync_playwright\n"
        "except ImportError:\n"
        "    print('{}'); raise SystemExit\n"
        "out={'sid':None,'ts':None}\n"
        "try:\n"
        "    with sync_playwright() as p:\n"
        "        b=p.chromium.connect_over_cdp(sys.argv[1], timeout=8000)\n"
        "        for ctx in b.contexts:\n"
        "            try: cks=ctx.cookies('https://gemini.google.com')\n"
        "            except Exception: continue\n"
        "            for c in cks:\n"
        "                if c['name']=='__Secure-1PSID': out['sid']=c['value']\n"
        "                elif c['name']=='__Secure-1PSIDTS': out['ts']=c['value']\n"
        "            if out['sid']: break\n"
        "except Exception:\n"
        "    pass\n"
        "print(json.dumps(out))\n"
    )
    try:
        r = subprocess.run([sys.executable, "-c", snippet, url],
                           capture_output=True, text=True, timeout=30)
        d = json.loads((r.stdout or "").strip().splitlines()[-1])
        if d.get("sid"):
            return d["sid"], d.get("ts")
    except Exception:
        pass
    return None, None


# Which source produced the currently-resolved credential pair. Surfaced so a
# failure is diagnosable instead of "it just stopped working".
_LAST_AUTH_SRC = None


def _local_browser_candidates(preferred: str | None = None) -> list:
    """EVERY local browser profile that holds a 1PSID, not just the first hit.

    Returning only the first is why a dead Chrome profile could shadow a live
    Firefox one: nothing else was ever enumerated, so recovery had nothing to
    fall back to.
    """
    out = []
    try: import browser_cookie3
    except ImportError: return out
    order = [('chrome', browser_cookie3.chrome), ('firefox', browser_cookie3.firefox),
             ('edge', browser_cookie3.edge), ('safari', browser_cookie3.safari)]
    if preferred:
        for i, (n, _) in enumerate(order):
            if n == preferred.lower():
                order.insert(0, order.pop(i)); break
    for name, fn in order:
        try:
            cj = fn(domain_name='.google.com')
            sid = ts = None
            for c in cj:
                if c.name == '__Secure-1PSID': sid = c.value
                elif c.name == '__Secure-1PSIDTS': ts = c.value
            if sid:
                out.append((f"browser:{name}", sid, ts))
        except Exception:
            continue
    return out


def _scan_local_browsers(preferred: str | None = None) -> tuple:
    global _LAST_AUTH_SRC
    for src, sid, ts in _local_browser_candidates(preferred):
        _LAST_AUTH_SRC = src
        return sid, ts
    return None, None


def _scan_browser_cookies(preferred: str | None = None) -> tuple:
    """Local browser cookie DBs first, CDP browser as the fallback source.

    Ordering matters: a browser holding cookies is NOT proof the session is still
    valid server-side. The CDP profile in particular can sit on a dead session
    (Google invalidates it long before the cookie's nominal expiry), so it must
    never outrank a local profile that is actually working.
    """
    sid, ts = _scan_local_browsers(preferred)
    if sid:
        return sid, ts
    sid, ts = _cdp_cookies()
    if sid:
        globals()["_LAST_AUTH_SRC"] = "cdp"
    return sid, ts


# ── Cookies-file import (full jar exported by another agent/machine) ──
# A lone 1PSID/1PSIDTS pair is chat-valid but read-invalid: SNlM0e-gated
# calls need the full .google.com jar. --cookies-file / GEMINI_COOKIES_FILE
# imports that jar. It is a credential: keep the file mode 600, export only
# .google.com cookies, expect 1PSIDTS to rotate. Values are never logged.
_COOKIES_FILE = [None]          # set from --cookies-file; flag wins over env
_COOKIES_JAR_CACHE: dict = {}   # path -> jar (per process)


def _cookies_file_path() -> str | None:
    return _COOKIES_FILE[0] or os.getenv("GEMINI_COOKIES_FILE") or None


def _normalize_jar(jar: dict) -> dict:
    """Repair export-mangled names: some exporters drop one leading
    underscore (__Secure-1PSID -> _Secure-1PSID). Canonical name wins."""
    out = dict(jar)
    for name, value in list(jar.items()):
        if name.startswith(("_Secure-", "_Host-")):
            canon = "_" + name
            out.setdefault(canon, value)
            del out[name]
    return out

def _parse_cookies_text(text: str) -> dict:
    """Parse a cookie jar in any of: JSON dict, JSON list of {name,value},
    Netscape cookies.txt, or a Cookie header line. Returns {name: value}.
    Defensive: malformed entries are skipped, never echoed."""
    text = (text or "").strip()
    if not text:
        return {}
    # JSON forms
    if text[0] in "[{":
        try:
            data = json.loads(text)
        except Exception:
            data = None
        if isinstance(data, dict):
            out = {}
            for k, v in data.items():
                if isinstance(v, str) and v:
                    out[str(k)] = v
                elif isinstance(v, dict) and isinstance(v.get("value"), str):
                    out[str(k)] = v["value"]
            if out:
                return _normalize_jar(out)
        elif isinstance(data, list):
            out = {}
            for item in data:
                if not isinstance(item, dict):
                    continue
                name, value = item.get("name"), item.get("value")
                domain = str(item.get("domain") or "")
                if domain and "google.com" not in domain:
                    continue
                if isinstance(name, str) and isinstance(value, str) and value:
                    out[name] = value
            if out:
                return _normalize_jar(out)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    # Netscape cookies.txt: domain flag path secure expiry name value (tabs)
    netscape = {}
    for ln in lines:
        if ln.startswith("#") and not ln.startswith("#HttpOnly_"):
            continue
        parts = ln.replace("#HttpOnly_", "", 1).split("\t")
        if len(parts) >= 7 and "google.com" in parts[0]:
            name, value = parts[5].strip(), parts[6].strip()
            if name and value:
                netscape[name] = value
    if netscape:
        return _normalize_jar(netscape)
    # Cookie header line(s): name=value; name=value
    out = {}
    for ln in lines:
        if ln.lower().startswith("cookie:"):
            ln = ln[7:].strip()
        for chunk in ln.split(";"):
            if "=" not in chunk:
                continue
            name, value = chunk.split("=", 1)
            name, value = name.strip(), value.strip().strip('"')
            if name and value and " " not in name:
                out[name] = value
    return _normalize_jar(out)


def _load_cookies_file(path: str | None = None) -> dict:
    """Full jar from the cookies file, or {} when none is configured.
    Raises ValueError (no values in message) when a configured file is
    unreadable or lacks __Secure-1PSID."""
    path = path or _cookies_file_path()
    if not path:
        return {}
    if path in _COOKIES_JAR_CACHE:
        return _COOKIES_JAR_CACHE[path]
    try:
        text = Path(path).expanduser().read_text(errors="replace")
    except Exception as e:
        raise ValueError(f"cookies file unreadable: {path} ({type(e).__name__})")
    jar = _parse_cookies_text(text)
    if not jar.get("__Secure-1PSID"):
        raise ValueError(f"cookies file has no __Secure-1PSID: {path}")
    _COOKIES_JAR_CACHE[path] = jar
    return jar


def _auth_candidates(preferred: str | None = None) -> list:
    """Every DISTINCT credential pair available, with its source label.

    Distinctness is by 1PSID: the same session reached through two sources is one
    candidate, so the retry path never burns an attempt on a duplicate.
    """
    out = []

    def add(src, sid, ts):
        if sid and all(c[1] != sid for c in out):
            out.append((src, sid, ts))

    add("env", os.getenv("GEMINI_SID"), os.getenv("GEMINI_TS"))
    try:
        jar = _load_cookies_file()
    except ValueError:
        jar = {}
    if jar:
        add("cookies-file", jar.get("__Secure-1PSID"), jar.get("__Secure-1PSIDTS"))
    c_sid, c_ts = _load_auth_cache()
    add("cache", c_sid, c_ts)
    for src, sid, ts in _local_browser_candidates(preferred):
        add(src, sid, ts)
    d_sid, d_ts = _cdp_cookies()
    add("cdp", d_sid, d_ts)
    return out


# Credentials already proven dead this process. Tracking the whole set (not just
# the most recent failure) stops recovery from oscillating between two stale
# sources until the attempt budget runs out.
_FAILED_SIDS = set()


def _next_auth(failed_sid: str | None, preferred: str | None = None) -> tuple:
    """Next credential that has not already failed in this process.

    Retrying a known-dead pair is a guaranteed failure dressed up as recovery.
    """
    if failed_sid:
        _FAILED_SIDS.add(failed_sid)
    for src, sid, ts in _auth_candidates(preferred):
        if sid in _FAILED_SIDS:
            continue
        globals()["_LAST_AUTH_SRC"] = src
        return sid, ts
    return None, None

def _validate_auth(sid: str, ts: str | None = None, timeout: int = 20) -> bool:
    """Cheap real check: does gemini.google.com/app hand back a session token?

    Holding a cookie is not evidence the session is alive server-side, and the
    only reliable way to tell the difference is to ask the server.
    """
    if not sid:
        return False
    # Full jar when the cookies file belongs to this sid: the pair alone
    # can be read-invalid even when the session is live.
    try:
        jar = _load_cookies_file()
    except ValueError:
        jar = {}
    use_jar = jar if jar and jar.get("__Secure-1PSID") == sid else {}
    # curl_cffi first: urllib gets a signed-out page for a live jar
    # (live 2026-12-22 false negative in --doctor).
    try:
        from curl_cffi.requests import Session as _CurlSession
        s = _CurlSession(impersonate="chrome145")
        if use_jar:
            for k, v in use_jar.items():
                s.cookies.set(k, v, domain=".google.com", secure=True)
        else:
            s.cookies.set("__Secure-1PSID", sid, domain=".google.com", secure=True)
            if ts:
                s.cookies.set("__Secure-1PSIDTS", ts, domain=".google.com", secure=True)
        r = s.get("https://gemini.google.com/app",
                  headers={"User-Agent": _BROWSER_UA}, timeout=timeout)
        return "SNlM0e" in r.text
    except Exception:
        pass
    try:
        import urllib.request
        cookie_hdr = f"__Secure-1PSID={sid}" + (f"; __Secure-1PSIDTS={ts}" if ts else "")
        if use_jar:
            cookie_hdr = "; ".join(f"{k}={v}" for k, v in use_jar.items())
        req = urllib.request.Request("https://gemini.google.com/app", headers={
            "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"),
            "Cookie": cookie_hdr,
            "Accept-Language": "en",
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return "SNlM0e" in r.read(400000).decode("utf-8", "replace")
    except Exception:
        return False


def _init_validated(preferred: str | None = None) -> tuple:
    """Save the first candidate that actually authenticates. Returns (src, sid, ts)."""
    cands = _auth_candidates(preferred)
    for src, sid, ts in cands:
        if _validate_auth(sid, ts):
            _save_auth_cache(sid, ts)
            globals()["_LAST_AUTH_SRC"] = src
            return src, sid, ts
    return None, None, None


def _browser_login(preferred: str | None = None) -> tuple:
    if not sys.stdout.isatty(): return None, None
    print("[gemini] Opening gemini.google.com for login...", file=sys.stderr)
    webbrowser.open("https://gemini.google.com")
    for i in range(40):
        time.sleep(3)
        sid, ts = _scan_browser_cookies(preferred=preferred)
        if sid:
            _save_auth_cache(sid, ts); return sid, ts
    return None, None

# ── Session liveness ─────────────────────────────────────────
# A cookie PAIR can be chat-valid while being read-invalid: StreamGenerate accepts
# it (chat works, which is why this went unnoticed) but every SNlM0e-gated call —
# Gem CRUD, --list-gems, --list-chats, /app reads, account status — is rejected.
# Keep a per-process probe verdict so preferring a live credential costs one
# request per session at most.
_PROBE_CACHE: dict = {}
_WARNED_NO_LIVE = [False]
# --raw/--quiet: module-level stderr suppression for helpers that run
# before any CLI object exists (resolve_auth, BrowserBatchRPC). Set from
# args in run(); log() checks self.raw_mode separately.
_RAW_STDERR = [False]


def _probe_live(sid: str, ts: str | None) -> bool:
    if not sid:
        return False
    if sid not in _PROBE_CACHE:
        _PROBE_CACHE[sid] = _validate_auth(sid, ts)
    return _PROBE_CACHE[sid]


def _browser_cookie_jars(preferred: str | None = None) -> list:
    """Every browser's FULL .google.com jar, labelled (preferred browser first).

    Full jars matter: the /app page hands back SNlM0e only when the rotating
    suite of cookies (SID/SAPISID/__Secure-1PAPISID/...) accompanies the pair.
    """
    try:
        import browser_cookie3
    except ImportError:
        return []
    order = [("chrome", browser_cookie3.chrome), ("firefox", browser_cookie3.firefox),
             ("edge", browser_cookie3.edge), ("safari", browser_cookie3.safari)]
    if preferred:
        for i, (n, _) in enumerate(order):
            if n == preferred.lower():
                order.insert(0, order.pop(i)); break
    out = []
    for name, fn in order:
        try:
            jar = {c.name: c.value for c in fn(domain_name=".google.com")}
        except Exception:
            continue
        if jar.get("__Secure-1PSID"):
            out.append((f"browser:{name}", jar))
    return out


def _cookie_jar_for(sid: str | None, preferred: str | None = None) -> tuple:
    """The full cookie jar that BELONGS to `sid` — never a mix of two sessions.

    Mixing a 1PSID from one source with a 1PSIDTS from another yields a jar the
    server treats as signed out; that single mistake is what broke --list-chats
    and --read-chat while chat kept working.
    """
    # Imported jar first — but ONLY when it belongs to this sid. A mismatch
    # means the caller resolved a different session; never mix the two.
    try:
        file_jar = _load_cookies_file()
    except ValueError:
        file_jar = {}
    if file_jar and (not sid or file_jar.get("__Secure-1PSID") == sid):
        return "cookies-file", file_jar
    jars = _browser_cookie_jars(preferred)
    for src, jar in jars:
        if sid and jar.get("__Secure-1PSID") == sid:
            return src, jar
    if jars:
        return jars[0][0], jars[0][1]
    return "credential", {}


def resolve_auth(preferred_browser: str | None = None, allow_login: bool = False) -> tuple:
    """Pick a credential pair, preferring one whose session is actually live.

    Order is unchanged (env → cache → browsers → CDP) but a candidate has to pass
    the cheap /app probe before it wins; if none does, the first available pair is
    returned anyway so chat still has a chance. Without this, a stale cache entry
    silently shadowed the live browser session and every read/Gem-CRUD call failed.
    """
    global _LAST_AUTH_SRC
    sid = os.getenv("GEMINI_SID"); ts = os.getenv("GEMINI_TS")
    if sid:
        _LAST_AUTH_SRC = "env"
        return sid, ts

    # Explicit cookies file is authoritative (ahead of cache/browser): the
    # user named this session. No pair-only probe — the full jar is the
    # point, and probing could demote it behind a different account.
    if _cookies_file_path():
        try:
            jar = _load_cookies_file()
        except ValueError as e:
            print(json.dumps({"ok": False, "err": "COOKIES_FILE_INVALID",
                              "msg": str(e), "retry": False}))
            sys.exit(1)
        _LAST_AUTH_SRC = "cookies-file"
        return jar["__Secure-1PSID"], jar.get("__Secure-1PSIDTS")

    cands = _auth_candidates(preferred_browser)
    if not cands and allow_login:
        sid, ts = _browser_login(preferred=preferred_browser)
        if sid:
            _LAST_AUTH_SRC = "login"
            return sid, ts
    if not cands:
        print(json.dumps({"ok": False, "err": "AUTH_EXPIRED",
                          "msg": "No Gemini cookies. Set GEMINI_SID/TS, run --init, or --login."}))
        sys.exit(1)

    for src, c_sid, c_ts in cands:
        if _probe_live(c_sid, c_ts):
            if src != "cache":
                # Promote the live credential so the next run skips the probe tail.
                _save_auth_cache(c_sid, c_ts)
            _LAST_AUTH_SRC = src
            return c_sid, c_ts

    if not _WARNED_NO_LIVE[0]:
        _WARNED_NO_LIVE[0] = True
        if not _RAW_STDERR[0]:
            print("[gemini] warning: no live-session credential found — using the first "
                  "available pair (chat may work; Gem/read APIs will fail)", file=sys.stderr)
    src, c_sid, c_ts = cands[0]
    _LAST_AUTH_SRC = src
    return c_sid, c_ts

def refresh_auth(preferred: str | None = None) -> tuple:
    sid, ts = _scan_browser_cookies(preferred=preferred)
    if sid: _save_auth_cache(sid, ts)
    return sid, ts

# ── Browser-shaped batchexecute (works around gemini_webapi 2.x header/payload gaps) ──
# Root cause found 2026-09-01: lib's _batch_execute omits Origin/Referer/X-Same-Domain
# headers and sends f.req single-wrapped; server then rejects read-RPCs (MaZiqc, hNvQHb,
# CNgdBe, oMH3Zd...) with [\"e\",4,null,null,NNN]. Browser-shaped POST returns 200.
_BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36")

def _make_client(sid, ts):
    """GeminiClient seeded with the FULL cookies-file jar when it belongs
    to sid. Pair-only lib init hangs in _init_rpc on a read-invalid
    session (live 2026-12-22: >100s vs 4.3s seeded); the jar is the fix."""
    client = GeminiClient(secure_1psid=sid, secure_1psidts=ts)
    try:
        jar = _load_cookies_file()
    except Exception:
        jar = {}
    if jar and jar.get("__Secure-1PSID") == sid:
        for k, v in jar.items():
            try:
                client._cookies.set(k, v, domain=".google.com", secure=True)
            except Exception:
                pass
    return client


class BrowserBatchRPC:
    """Direct batchexecute client with full browser cookie set + browser-shaped payload."""

    def __init__(self, sid: str, ts: str | None = None, source_path: str = "/app"):
        self.sid = sid
        self.ts = ts
        self.session = None
        self.at = None
        self.bl = ""
        # Web Agent RPCs are issued from /agent in the browser; mirror that
        # in source-path + Referer. Default /app keeps existing callers exact.
        self.source_path = source_path if source_path.startswith("/") else "/" + source_path

    async def init(self):
        from curl_cffi.requests import AsyncSession
        self.session = AsyncSession(impersonate="chrome145")
        # Consistency beats coverage: take ONE source's full jar. A jar assembled
        # from two sessions (1PSID from the browser, 1PSIDTS from the cache) is
        # rejected as signed-out even though both halves are valid on their own.
        src, jar = _cookie_jar_for(self.sid, os.getenv("GEMINI_BROWSER"))
        if jar and (not self.sid or jar.get("__Secure-1PSID") == self.sid):
            use = jar
        elif jar:
            use = jar                      # browser session outranks a lone pair
            if not _RAW_STDERR[0]:
                print(f"[gemini] browser-shaped RPC: using {src} session "
                      f"(requested credential had no full jar)", file=sys.stderr)
        else:
            use = {}
        for k, v in use.items():
            self.session.cookies.set(k, v, domain=".google.com", secure=True)
        if not use:
            if self.sid:
                self.session.cookies.set("__Secure-1PSID", self.sid, domain=".google.com", secure=True)
            if self.ts:
                self.session.cookies.set("__Secure-1PSIDTS", self.ts, domain=".google.com", secure=True)
        r = await self.session.get("https://gemini.google.com/app", headers={"User-Agent": _BROWSER_UA})
        m = re.search(r'"SNlM0e":"(.*?)"', r.text)
        self.at = m.group(1) if m else None
        mb = re.search(r'"cfb2h":"(.*?)"', r.text)
        self.bl = mb.group(1) if mb else ""
        if not self.at:
            raise RuntimeError("AUTH_EXPIRED: no SNlM0e in /app HTML (not signed in?)")
        return self

    async def rpc(self, rpcid: str, payload, retries: int = 2):
        from urllib.parse import urlencode
        freq = json.dumps([[["%s" % rpcid, payload if isinstance(payload, str) else json.dumps(payload), None, "generic"]]])
        body = urlencode({
            "rpcids": rpcid, "source-path": self.source_path, "bl": self.bl, "hl": "en",
            "f.req": freq, "at": self.at,
        })
        headers = {
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Origin": "https://gemini.google.com",
            "Referer": "https://gemini.google.com" + self.source_path,
            "X-Same-Domain": "1",
            "User-Agent": _BROWSER_UA,
        }
        last = None
        for attempt in range(retries + 1):
            r = await self.session.post(
                "https://gemini.google.com/_/BardChatUi/data/batchexecute",
                data=body, headers=headers)
            if r.status_code == 200 and '["e",4' not in r.text[:2000]:
                return r.text
            last = r
            if attempt < retries:
                await asyncio.sleep(2 * (attempt + 1))
        raise RuntimeError(f"RPC {rpcid} failed: HTTP {last.status_code} {last.text[:120]}")

    async def close(self):
        try: await self.session.close()
        except Exception: pass

def _extract_rpc_payloads(rpc_text: str, rpcid: str) -> list:
    """Pull inner JSON payloads for target rpcid from batchexecute response."""
    try:
        from gemini_webapi.utils.parsing import extract_json_from_response, get_nested_value
    except ImportError:
        return []   # no parser without the dep; caller fails the read cleanly
    out = []
    try:
        for part in extract_json_from_response(rpc_text):
            if get_nested_value(part, [1]) != rpcid:
                continue
            body = get_nested_value(part, [2])
            if not body: continue
            try: out.append(json.loads(body))
            except (json.JSONDecodeError, TypeError): continue
    except Exception: pass
    return out


def _rpc_error_message(rpc_text: str) -> str | None:
    """Pull the server's error message out of a batchexecute error envelope.

    A read-RPC that the server refuses (e.g. MaZiqc with Gemini Activity
    off) answers with a BardErrorInfo envelope instead of payloads:
    [...,["type.googleapis.com/...BardErrorInfo",[1041,null,
    "Turn on Gemini Activity to use this feature. (1041)"]],...].
    An empty payload list is a failed read, not "no data" — surface it.
    """
    m = re.search(r'BardErrorInfo.*?\[(\d+),null,"([^"]+)"', rpc_text)
    if m:
        return f"{m.group(2)} ({m.group(1)})"
    return None


# ── Gemini Agent on the web (/agent, live 2026-12-22) ─────────
# The web Agent tab (sidebar "Agent" NEW, gemini.google.com/agent) is a
# conversation thread over the same Remy/Vega backend as the Android Agent
# and web Task mode (docs/agent-backend.md). Read RPCs below go through
# BrowserBatchRPC with source-path /agent. ONLY ListRemyGoals' payload ("[]")
# is proven from live traffic; the other read payloads are the minimal
# evidenced shapes ([id] / [query] / []) and are UNVERIFIED — they are
# read-only, so a wrong shape surfaces as a clean AGENT_RPC_FAILED naming
# the rpcid + server message, never a silent guess.
# Bundle discovery 2026-12-22 (BardChatUi JS, 249 BardFrontendService
# methods): schedules/tasks/skills requests are empty messages ([]),
# connectors is [100, pageToken, true, false]; pause/resume/confirm
# requests are [taskId]. Agent SEND is StreamGenerate (RxAFq) with
# userSelectedFeatureMode=40 at inner[49] (field 50) — live-proven on
# cyc236ha: exact reply + new Remy goal (n 21->22, channel gemini_app).
# featureMode 26 is NOT agent (plain chat, no goal). CreateTask Jba3ib
# is scheduled-task creation, not the Agent send path.
AGENT_WEB_RPCS = {
    # action: (rpcid, method, payload-builder, payload-proven?)
    "list":       ("GS7W1", "ListRemyGoals",       lambda a: [], True),
    "get":        ("mXV10b", "GetRemyGoal",        lambda a: [a], True),
    "search":     ("cf1Ioc", "SearchRemyGoals",    lambda a: [a], True),
    "schedules":  ("Ey90Ac", "ListRemySchedules",  lambda a: [], True),
    "tasks":      ("XPSWpd", "GetAllTasks",        lambda a: [], True),
    "vega-tasks": ("kSgaZb", "ListVegaTasks",      lambda a: [], False),
    "skills":     ("cCSu7", "ListManagedSkills",   lambda a: [], True),
    "connectors": ("SFvMZb", "ListCustomMcpServers", lambda a: [100, None, True, False], True),
}
AGENT_WEB_MUTATIONS = {
    "pause":   ("DH63Df", "PauseTask"),
    "resume":  ("uFEB7", "ResumeTask"),
    "confirm": ("ttdQDb", "ConfirmTask"),
}

def _agent_rpc_spec(action: str, arg: str | None = None) -> tuple:
    """(rpcid, method, payload, proven) for a web-Agent read action."""
    rpcid, method, build, proven = AGENT_WEB_RPCS[action]
    return rpcid, method, build(arg), proven

def _agent_items(payloads: list) -> list:
    """Tolerant item extraction from Remy/Vega read payloads.

    The exact goal-object shape is not pinned (only that ListRemyGoals
    returns titles/ids/state/timestamps), so collect both dict-shaped
    items ({id|goal_id|task_id, title|name, state|status}) and positional
    rows ([id, title, state, ...]) wherever they nest. The raw payload is
    always written to the output file, so nothing is lost if this misses.
    """
    items, seen = [], set()
    def add(id_, title, state, extra=None):
        key = (str(id_), str(title))
        if id_ and key not in seen:
            seen.add(key)
            item = {"id": id_, "title": title or "", "state": state}
            if extra: item.update(extra)
            items.append(item)
    def walk(node, depth=0):
        if depth > 8:
            return
        if isinstance(node, dict):
            id_ = node.get("id") or node.get("goal_id") or node.get("task_id")
            title = node.get("title") or node.get("name")
            if id_ and (title or "state" in node or "status" in node):
                add(id_, title, node.get("state", node.get("status")))
            for v in node.values():
                walk(v, depth + 1)
        elif isinstance(node, list):
            if (len(node) >= 2 and isinstance(node[0], str) and node[0]
                    and isinstance(node[1], str) and node[1]
                    and not node[0].startswith(("http://", "https://"))):
                extra = None
                # Real Remy goal row (live cyc236ha 2026-12-22, 21 goals):
                # [cid, title, state, None, channel, None, summary, None,
                #  None, updated_iso, ...] — surface the useful fields.
                if len(node) >= 10 and isinstance(node[0], str) and node[0].startswith("c_"):
                    extra = {}
                    if isinstance(node[4], str) and node[4]: extra["channel"] = node[4]
                    if isinstance(node[6], str) and node[6]: extra["summary"] = node[6]
                    if isinstance(node[9], str) and node[9]: extra["updated"] = node[9]
                add(node[0], node[1],
                    node[2] if len(node) > 2 and isinstance(node[2], (str, int)) else None,
                    extra)
            for v in node:
                walk(v, depth + 1)
    for pb in payloads:
        walk(pb)
    return items

def _agent_error_kind(msg: str) -> str:
    m = (msg or "").lower()
    if "snlm0e" in m or "unauthenticated" in m or "auth_expired" in m or "http 401" in m:
        return "AUTH_EXPIRED"
    if "timed out" in m or "timeout" in m:
        return "TIMEOUT"
    return "AGENT_RPC_FAILED"

async def _agent_web_read(sid, ts, action: str, arg: str | None, timeout: int) -> dict:
    """One web-Agent read RPC. Raises RuntimeError with a classified message;
    empty payloads are a failed read, not an empty result (cf. --list-chats)."""
    rpcid, method, payload, proven = _agent_rpc_spec(action, arg)
    rpc = BrowserBatchRPC(sid, ts, source_path="/agent")
    try:
        await asyncio.wait_for(rpc.init(), timeout=timeout)
        text = await asyncio.wait_for(rpc.rpc(rpcid, payload, retries=0), timeout=timeout)
    except asyncio.TimeoutError:
        raise RuntimeError(f"TIMEOUT: {method} ({rpcid}) exceeded {timeout}s")
    finally:
        await rpc.close()
    payloads = _extract_rpc_payloads(text, rpcid)
    if not payloads:
        msg = _rpc_error_message(text)
        raise RuntimeError(msg or f"{method} ({rpcid}) returned no data "
                                  f"(payload shape {'proven' if proven else 'UNVERIFIED'})")
    return {"action": action, "rpc": rpcid, "method": method,
            "payload_proven": proven, "items": _agent_items(payloads),
            "payloads": payloads}

# ── Skills (Gems migrated to Skills, Dec 2026) ───────────────────
# Bundle-evidenced rpcids, live-verified create->get->delete cycle on
# cyc236ha 2026-12-22: CreateManagedSkill JnAqpb [name, description]
# (name: lowercase/non-Latin letters, numbers, hyphens, <=64 chars —
# server error 1134 otherwise) returns [[skill]]; skill row is
# [uuid, name, description, "", enabled, version_path, [[[SKILL.md,
# content, mime]]], content, download_url, [ts], ...].
# GetManagedSkill pvBRnd [uuid], DeleteManagedSkill SL49ud [uuid],
# ListManagedSkills cCSu7 [] (empty request; note propagation lag —
# a just-created skill may take seconds to appear, and a just-deleted
# one may briefly still list), ListRecommendedSkills z11P6b [].
SKILL_RPCS = {
    "create": ("JnAqpb", "CreateManagedSkill"),
    "list": ("cCSu7", "ListManagedSkills"),
    "get": ("pvBRnd", "GetManagedSkill"),
    "delete": ("SL49ud", "DeleteManagedSkill"),
    "recommended": ("z11P6b", "ListRecommendedSkills"),
}

def _skill_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9\u0080-\uffff]+", "-", (name or "").lower()).strip("-")
    return slug[:64].strip("-")

def _skill_items(payloads: list) -> list:
    items = []
    def walk(node):
        if isinstance(node, list):
            if (len(node) >= 5 and isinstance(node[0], str) and node[0]
                    and isinstance(node[1], str) and node[1]
                    and isinstance(node[4], bool)):
                items.append({"id": node[0], "name": node[1],
                              "description": node[2] if isinstance(node[2], str) else "",
                              "enabled": node[4]})
                return
            for x in node: walk(x)
    for pb in payloads: walk(pb)
    # de-dupe by id, keep first
    seen, out = set(), []
    for i in items:
        if i["id"] not in seen:
            seen.add(i["id"]); out.append(i)
    return out

async def _skill_rpc(sid, ts, action: str, payload, timeout: int) -> dict:
    rpcid, method = SKILL_RPCS[action]
    rpc = BrowserBatchRPC(sid, ts, source_path="/app")
    try:
        await asyncio.wait_for(rpc.init(), timeout=timeout)
        text = await asyncio.wait_for(rpc.rpc(rpcid, payload, retries=0), timeout=timeout)
    except asyncio.TimeoutError:
        raise RuntimeError(f"TIMEOUT: {method} ({rpcid}) exceeded {timeout}s")
    finally:
        await rpc.close()
    payloads = _extract_rpc_payloads(text, rpcid)
    if not payloads:
        msg = _rpc_error_message(text)
        raise RuntimeError(msg or f"{method} ({rpcid}) returned no data")
    return {"action": action, "rpc": rpcid, "method": method,
            "items": _skill_items(payloads), "payloads": payloads}

def _download_headers(sid, ts) -> dict:
    """Full-jar cookie header + browser UA for media downloads.
    Pair-only urllib got HTTP 403 on generated-image URLs (live
    2026-12-22 leg C); the full jar + UA is the browser shape."""
    try:
        jar = _load_cookies_file()
    except Exception:
        jar = {}
    if jar and jar.get("__Secure-1PSID") == sid:
        cookie = "; ".join(f"{k}={v}" for k, v in jar.items())
    else:
        cookie = f"__Secure-1PSID={sid}; __Secure-1PSIDTS={ts}"
    return {"Cookie": cookie, "User-Agent": _BROWSER_UA,
            "Referer": "https://gemini.google.com/app"}

async def _agent_mutation(sid, ts, name: str, task_id: str, timeout: int) -> dict:
    rpcid, method = AGENT_WEB_MUTATIONS[name]
    rpc = BrowserBatchRPC(sid, ts, source_path="/agent")
    try:
        await asyncio.wait_for(rpc.init(), timeout=timeout)
        text = await asyncio.wait_for(rpc.rpc(rpcid, [task_id], retries=0), timeout=timeout)
    except asyncio.TimeoutError:
        raise RuntimeError(f"TIMEOUT: {method} ({rpcid}) exceeded {timeout}s")
    finally:
        await rpc.close()
    payloads = _extract_rpc_payloads(text, rpcid)
    if not payloads:
        msg = _rpc_error_message(text)
        # Live 2026-12-22: goal cid (c_...) as id -> error [13]; the id
        # must be a task id (from GetAllTasks / task card), not a goal cid.
        raise RuntimeError(msg or f"{method} ({rpcid}) returned no data "
                           f"(server error 13 if id is a goal cid — "
                           f"pass a task id, not c_... goal id)")
    return {"action": name, "rpc": rpcid, "method": method,
            "items": _agent_items(payloads), "payloads": payloads}


# ── Cookie helpers ───────────────────────────────────────────────


async def _fetch_gems_rpc(sid: str, ts: str | None, language: str = "en") -> list:
    """Gem list via browser-shaped LIST_BOTS (CNgdBe).

    gemini_webapi's fetch_gems() also calls _check_account_status() first, so a
    stale credential turns a perfectly answerable list request into
    "Permission denied" — this path skips that gate and needs only a live jar.
    Two calls, because the endpoint separates predefined (3) from custom (2).
    """
    rpc = await BrowserBatchRPC(sid, ts).init()
    out = []
    try:
        for kind, payload in (("system", f"[3,['{language}'],0]"),
                              ("custom", f"[2,['{language}'],0]")):
            text = await rpc.rpc("CNgdBe", payload)
            for pb in _extract_rpc_payloads(text, "CNgdBe"):
                gems = pb[2] if isinstance(pb, list) and len(pb) > 2 else None
                if not isinstance(gems, list):
                    continue
                for gem in gems:
                    if not (isinstance(gem, list) and gem and isinstance(gem[0], str)):
                        continue
                    meta = gem[1] if len(gem) > 1 and isinstance(gem[1], list) else []
                    out.append({
                        "id": gem[0],
                        "name": (meta[0] if len(meta) > 0 else "") or "",
                        "description": (meta[1] if len(meta) > 1 else "") or "",
                        "type": "system" if kind == "system" else "user",
                    })
    finally:
        await rpc.close()
    return out

# ── Image detection ──────────────────────────────────────────

_IMG_GEN_STARTS = ["generate an image", "create an image", "make an image",
                    "draw a", "generate a photo", "create a picture"]
_IMG_GEN_KW = _IMG_GEN_STARTS + ["show me a picture", "show me an image",
                                  "generate", "create", "draw", "illustrate", "paint"]

def looks_like_image_gen(prompt: str) -> bool:
    p = prompt.lower().strip()
    for kw in _IMG_GEN_STARTS:
        if p.startswith(kw): return True
    return sum(1 for kw in _IMG_GEN_KW if kw in p) >= 2

# ── Video / music generation ─────────────────────────────────────
# The web app's Create video / Create music tools are not exposed by
# gemini-webapi 2.1.1, but the underlying StreamGenerate request is the
# same one the library sends — with a "generate media" tool flag in
# message_content[9] and media selectors in the inner payload.
# Reverse-engineered from live gemini.google.com traffic; see
# FarisHijazi/gemini-web-api docs/devlog/claude_2026-07-08-0045-veo-video-cracked.md
# (Veo video verified end-to-end there on gemini-webapi 2.1.x).
#
# Mechanism, in brief:
#   * A media request as the FIRST turn of a fresh conversation is
#     rejected by the server (error 1053), so the pipeline primes the
#     conversation with a cheap text turn first, then sends the media
#     prompt on the second turn.
#   * message_content[9] = the media tool flag: trailing 1 = video,
#     trailing 2 = portrait video. inner[17] = [[1]] selects video
#     (the library hardcodes [[0]], i.e. image). For video,
#     inner[54] = [] and inner[55] = [[aspect]] (16 landscape,
#     17 portrait). Never set inner[49] — it is a per-conversation
#     turn counter; setting it also yields error 1053.
#   * The video turn uses the gemini-3-video model header. Music uses
#     the default model — Google's docs say a full track wants Pro,
#     but the server routes by prompt + tool flag, and the plain-prompt
#     probe reached the music tool on the default model.
#   * The send returns fast with a pending chip; the finished media
#     appears on the turn afterwards, so we poll read_chat until
#     turn.model_output.videos / .media is populated.
#   * Injection: gemini_webapi.client does `import orjson as json` and
#     serialises the generate payload with json.dumps. We wrap that
#     module reference in a transparent proxy, gated by a contextvar
#     that is set only for the media turn — every other serialisation
#     passes straight through, and the proxy is installed lazily so a
#     plain chat never touches it.

_MEDIA_TOOL = [None, None, None, None, None, None, [[None, None, None, 1]]]
_MEDIA_TOOL_PORTRAIT = [None, None, None, None, None, None, [[None, None, None, 2]]]
_VIDEO_MODEL = {
    "model_name": "gemini-3-video",
    "model_header": {"x-goog-ext-525001261-jspb":
        '[1,null,null,null,"e6fa609c3fa255c0",null,null,0,[4,5,6,8],null,null,2,null,null,3,null,"00000000-0000-0000-0000-000000000000"]'},
}
_ASPECT_LANDSCAPE = 16
_ASPECT_PORTRAIT = 17

_media_ctx = contextvars.ContextVar("gemini_media_mode", default=None)   # "video" | "music" | None
_feature_ctx = contextvars.ContextVar("gemini_feature_mode", default=None)  # 40 = Agent/Task
AGENT_FEATURE_MODE = 40
_media_aspect = contextvars.ContextVar("gemini_media_aspect", default=_ASPECT_LANDSCAPE)

def _is_generate_payload(obj) -> bool:
    """True for the library's StreamGenerate inner payload: a list at
    least 69 wide whose first element is itself a list (message_content)."""
    return isinstance(obj, list) and len(obj) >= 69 and isinstance(obj[0], list)

class _MediaJsonProxy:
    """Transparent proxy over the `json` (orjson) reference inside
    gemini_webapi.client. Only rewrites the generate payload shape,
    only while the media contextvar is set."""
    def __init__(self, real): self._real = real
    def __getattr__(self, name): return getattr(self._real, name)
    def dumps(self, obj, *args, **kwargs):
        mode = _media_ctx.get()
        fmode = _feature_ctx.get()
        if fmode is not None and _is_generate_payload(obj):
            while len(obj) < 50: obj.append(None)
            obj[49] = fmode
        if mode and _is_generate_payload(obj):
            mc = obj[0]
            while len(mc) < 10: mc.append(None)
            mc[9] = _MEDIA_TOOL_PORTRAIT if _media_aspect.get() == _ASPECT_PORTRAIT else _MEDIA_TOOL
            obj[17] = [[1]]
            if mode == "video":
                obj[54] = []
                obj[55] = [[_media_aspect.get()]]
        return self._real.dumps(obj, *args, **kwargs)

def _install_media_proxy():
    # No-op when the library is absent (CI installs pytest only): the
    # media proxy only matters for a real library call, and
    # _generate_media's unit tests run with a fake client.
    try:
        import gemini_webapi.client as _gclient
    except ImportError:
        return
    if not isinstance(_gclient.json, _MediaJsonProxy):
        _gclient.json = _MediaJsonProxy(_gclient.json)

def _looks_like_quota(text: str) -> bool:
    t = (text or "").lower()
    return any(k in t for k in ("limit", "quota", "upgrade", "subscription",
                                "usage", "reset", "plan"))

class MediaStopped(RuntimeError):
    """Gemini ended the media turn with a verdict (quota / subscription /
    filter) instead of media. The message is the server's own text.
    Carries the conversation id so a stalled turn can be inspected
    afterwards with --read-chat (live 2026-11-14: a video turn stalled
    with only a "_923" fragment and no cid was printed, so the turn
    could not be re-read)."""
    def __init__(self, msg, cid=None, kind=None):
        super().__init__(msg)
        self.cid = cid
        self.kind = kind  # "timeout" when the poll deadline expires

async def _poll_media(client, cid, kind, timeout, interval=8.0):
    """Poll read_chat until the finished media appears on a model turn.
    Returns (media_obj, text). media_obj is a GeneratedVideo /
    GeneratedMedia or None; text is the latest model text — the server's
    verdict when the turn ends without media. Stops early when the same
    quota/subscription verdict repeats twice in a row (the turn is final)."""
    deadline = time.monotonic() + timeout
    last_text = ""
    stop_repeats = 0
    while time.monotonic() < deadline:
        try:
            hist = await client.read_chat(cid, limit=2)
        except Exception:
            hist = None
        if hist:
            turns = [t for t in (hist.turns or [])
                     if t.role == "model" and t.model_output]
            for turn in turns:
                items = (turn.model_output.videos if kind == "video"
                         else turn.model_output.media)
                if items:
                    return items[0], turn.text or ""
            # Verdict text comes only from the NEWEST model turn (turns
            # are newest-first); an older turn's text — e.g. the prime
            # turn's "READY" — is not the media turn's verdict.
            newest_text = turns[0].text if turns else ""
            if newest_text:
                if newest_text == last_text and _looks_like_quota(newest_text):
                    stop_repeats += 1
                    if stop_repeats >= 2:
                        return None, newest_text
                else:
                    stop_repeats = 0
                last_text = newest_text
            else:
                stop_repeats = 0
        await asyncio.sleep(min(interval, max(0.0, deadline - time.monotonic())))
    return None, last_text

def _agent_model(client, requested: str | None = None,
                 thinking: str | None = None):
    """Resolve -m/--thinking for an Agent/Task send.

    Before 2026-12-23 the agent path ignored -m entirely: every
    --agent-web/--agent-task turn went out as a plain-chat payload
    with only inner[49]=40 injected and no model header, whatever
    the caller asked for. Now an explicit -m (incl. the Task-tab
    registered names helium/neon, and auto = account default) and
    --thinking are resolved exactly like direct chat. No -m keeps
    the account default — that matches the web Task tab composer,
    which also sits on Auto (docs/agent-backend.md); we do not
    invent Task-specific payload fields beyond featureMode 40,
    which the 2026-12-23 ppoppo205 UI-vs-CLI comparison proved
    sufficient (identical goal shape and sandbox either way).
    Returns (model, extended_thinking) for _agent_web_send."""
    if not requested and not thinking:
        return None, False
    return resolve_model(client, requested, thinking)


async def _agent_web_send(client, prompt: str, timeout: float = 300.0,
                          cid: str | None = None, model=None,
                          extended_thinking: bool = False,
                          progress: list | None = None):
    """Send one prompt to web Agent: StreamGenerate with
    userSelectedFeatureMode=40 (inner[49]). Live-proven cyc236ha
    2026-12-22 (exact reply, Remy goal created; a 7m17s coding task
    on Google's sandbox VM the same day). With cid, resume that
    conversation (follow-up turn, same VM working dir — proven
    manually 2026-12-22 via start_chat(metadata=[cid, ""])).
    `model` (from _agent_model) rides start_chat(model=...), which
    is where the library builds the model header; None = account
    default. Returns (text, cid).

    Progress / chain-of-thought: Task turns stream short progress
    labels in candidate[37] (`thoughts`, e.g. "Preparing your
    command execution on the system", "Running exact bash commands
    to check output verification" — live 2026-12-23). They are NOT
    a full CoT and only the final label survives post-hoc
    (--fetch-latest thoughts; --read-chat serves only the latest
    turn for Agent conversations), so capture them live: when
    `progress` is a list, stream the turn and append
    {"t": elapsed_s, "label": ...} per new label. Falls back to
    plain send_message when the chat object has no stream method
    (fake clients in tests)."""
    _install_media_proxy()
    chat_kwargs = {}
    if cid:
        chat_kwargs["metadata"] = [cid, ""]
    if model is not None:
        chat_kwargs["model"] = model
    chat = client.start_chat(**chat_kwargs)
    token = _feature_ctx.set(AGENT_FEATURE_MODE)
    try:
        send_kwargs = ({"extended_thinking": True}
                       if extended_thinking else {})
        stream = getattr(chat, "send_message_stream", None)
        if progress is not None and stream is not None:
            resp = None
            seen = set()
            t0 = time.monotonic()

            async def _drain():
                nonlocal resp
                async for chunk in stream(prompt, **send_kwargs):
                    resp = chunk
                    label = (getattr(chunk, "thoughts", "") or "").strip()
                    if label and label not in seen:
                        seen.add(label)
                        progress.append({
                            "t": round(time.monotonic() - t0, 1),
                            "label": label})
            await asyncio.wait_for(_drain(), timeout=timeout)
        else:
            resp = await asyncio.wait_for(
                chat.send_message(prompt, **send_kwargs), timeout=timeout)
            if progress is not None:
                label = (getattr(resp, "thoughts", "") or "").strip()
                if label:
                    progress.append({"t": None, "label": label})
    finally:
        _feature_ctx.reset(token)
    return ((resp.text or "") if resp else ""), (chat.cid or cid)


# ── Agent task files: [file-tag:] markers + base64 retrieval ──────
# A long Agent task that produces a file on its VM ends its reply with
# `[file-tag: NAME]`; the server API exposes no attachment download
# (--read-chat shows only the marker, no URL — live 2026-12-22).
# Retrieval therefore runs in-conversation: ask the Agent for
# sha256+size, then for the file's gzip+base64 in marked parts,
# reassemble, gunzip and verify locally. Live 2026-12-22/23: raw
# base64 at 24k chars/part failed per-part sha256 after 3 attempts
# (LLM transcription truncates/corrupts long base64); gzip shrinks
# text payloads ~3x and 12k-char parts transcribe far more reliably.

_AGENT_FETCH_PART_CHARS = 12000   # gzip-base64 chars per part turn
_AGENT_FETCH_MAX_PARTS = 64       # ~576 KB compressed ceiling
_AGENT_FETCH_ATTEMPTS = 5         # re-asks per part


class AgentFetchError(RuntimeError):
    """--agent-fetch-file failure; code is the pointer-JSON err."""
    code = "AGENT_FETCH_FAILED"


def _parse_file_tags(text: str) -> list:
    """Attachment names from `[file-tag: NAME]` markers, deduped,
    order preserved."""
    seen, out = set(), []
    for name in re.findall(r"\[file-tag:\s*([^\]\s]+)\s*\]", text or ""):
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


def _parse_fetch_metadata(text: str):
    """Parse the metadata turn: `SHA256 <64 hex>`, `SIZE <bytes>` and
    `GZB64 <chars>` lines. Returns (sha256, size, gzb64_len) or None
    if any is missing/bad."""
    sha = re.search(r"(?m)^\s*SHA256\s+([0-9a-fA-F]{64})\s*$", text or "")
    size = re.search(r"(?m)^\s*SIZE\s+(\d+)\s*$", text or "")
    gzb64 = re.search(r"(?m)^\s*GZB64\s+(\d+)\s*$", text or "")
    if not sha or not size or not gzb64:
        return None
    return sha.group(1).lower(), int(size.group(1)), int(gzb64.group(1))


def _extract_part(text: str, i: int):
    """Base64 slice between PART{i}_START / PART{i}_END markers,
    whitespace and code fences stripped. None if absent or the
    content is not base64-shaped."""
    m = re.search(rf"PART{i}_START(.*?)PART{i}_END", text or "", re.S)
    if not m:
        return None
    body = re.sub(r"```[A-Za-z0-9_-]*", "", m.group(1))
    body = re.sub(r"\s+", "", body)
    if not body or not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", body):
        return None
    return body


def _fetch_part_count(b64_len: int) -> int:
    """Parts needed for `b64_len` gzip-base64 chars at
    _AGENT_FETCH_PART_CHARS chars per turn (at least 1)."""
    return max(1, math.ceil(b64_len / _AGENT_FETCH_PART_CHARS))


def _agent_task_pointer(out_path, size: int, cid, elapsed: float,
                        text: str) -> dict:
    """Pointer JSON for --agent-task/-file (files = [file-tag:] names
    the Agent produced, retrievable via --agent-fetch-file)."""
    return {"ok": True, "f": str(out_path), "s": size,
            "agent_web": True, "c": cid, "t": round(elapsed, 1),
            "files": _parse_file_tags(text)}


def _fetch_chunk_len(b64_len: int, parts: int) -> int:
    """Base64 chars per part: ceil to a multiple of 4 so parts never
    split a base64 quantum (live 2026-12-22: unaligned split + LLM
    transcription gave a +3-byte size mismatch)."""
    return max(4, 4 * math.ceil(math.ceil(b64_len / parts) / 4))


def _parse_part_hashes(text: str, parts: int):
    """Parse `PART{i}_SHA256 <hex>` lines for i in 1..parts.
    Returns list of hex digests or None if any is missing/bad."""
    out = []
    for i in range(1, parts + 1):
        m = re.search(rf"(?m)^\s*PART{i}_SHA256\s+([0-9a-fA-F]{{64}})\s*$",
                      text or "")
        if not m:
            return None
        out.append(m.group(1).lower())
    return out


def _parse_upload_reply(text: str):
    """(url, sha256, size) from an upload-fetch reply, or None.
    The Agent may wrap the URL in a google.com/search?q= redirect
    link (live 2026-12-23) — unwrap that first."""
    t = text or ""
    m = re.search(r"google\.com/search\?q=(https?://[^\s\)\]]+)", t)
    if m:
        t = m.group(1) + "\n" + t
    url = re.search(r"https://tmpfiles\.org/[A-Za-z0-9]+/[^\s\)\]]+", t)
    sha = re.search(r"(?m)^\s*SHA256\s+([0-9a-fA-F]{64})\s*$", t)
    size = re.search(r"(?m)^\s*SIZE\s+(\d+)\s*$", t)
    if not (url and sha and size):
        return None
    return url.group(0), sha.group(1).lower(), int(size.group(1))


def _download_tmpfiles(url: str) -> bytes:
    """Download a tmpfiles.org upload: the landing page carries a
    tokenised /dl/<ts>.<hash>/<id>/<name> href; fetch that."""
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        page = r.read().decode("utf-8", "replace")
    m = re.search(r'href="(https://tmpfiles\.org/dl/[^"]+)"', page)
    if not m:
        raise AgentFetchError(f"no /dl/ link on tmpfiles page {url}")
    req = urllib.request.Request(m.group(1),
                                 headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


async def _agent_fetch_file_upload(client, cid: str, name: str, out_dir,
                                   timeout: float = 600.0, model=None,
                                   extended_thinking: bool = False,
                                   downloader=None) -> dict:
    """Retrieve `name` by having the Agent VM upload it to
    tmpfiles.org (anonymous, auto-deletes ~60 min) and downloading
    it driver-side, sha256+size verified before writing. One Agent
    turn (+ one confirmation turn: external upload triggers an
    action card, live 2026-12-23) vs N base64 part turns — 133,613 B
    patch fetched hash-exact in ~40s vs 261s/4 parts. 0x0.st is
    reset by the VM egress; tmpfiles works. Only for files safe to
    expose on a public host briefly (e.g. public-repo patches);
    --agent-fetch-via parts keeps the in-conversation route.
    Raises AgentFetchError (nothing written) on failure."""
    cmd = (
        f"sha256sum {name}; stat -c 'SIZE %s' {name}; "
        f"curl -s -F file=@{name} https://tmpfiles.org/api/v1/upload")
    prompt = (
        f"Retrieve a file you produced earlier in this conversation: {name}\n"
        "Yes, I confirm the external upload. Run exactly this command:\n"
        f"{cmd}\n"
        "Reply with ONLY: the SHA256 line (relabelled 'SHA256 <hex>'), "
        "the SIZE line, and the upload URL from the JSON response. "
        "Nothing else.\n"
        "If the file does not exist, reply with ONLY: NOT_FOUND")
    text, _ = await _agent_web_send(client, prompt, timeout=timeout,
                                    cid=cid, model=model,
                                    extended_thinking=extended_thinking)
    parsed = _parse_upload_reply(text)
    if parsed is None and "sure you want to proceed" in (text or ""):
        text, _ = await _agent_web_send(
            client,
            "Yes, I confirm. Run the command from my previous message "
            "and reply with ONLY the SHA256 line, SIZE line and upload URL.",
            timeout=timeout, cid=cid, model=model,
            extended_thinking=extended_thinking)
        parsed = _parse_upload_reply(text)
    if parsed is None:
        raise AgentFetchError(
            f"upload reply unparseable for {name!r}: {text[:200]!r}")
    url, sha256, size = parsed
    data = await asyncio.to_thread(downloader or _download_tmpfiles, url)
    if len(data) != size:
        raise AgentFetchError(
            f"size mismatch for {name!r}: got {len(data)} bytes, "
            f"expected {size}; nothing written")
    digest = hashlib.sha256(data).hexdigest()
    if digest != sha256:
        raise AgentFetchError(
            f"sha256 mismatch for {name!r}: got {digest}, "
            f"expected {sha256}; nothing written")
    out_path = Path(out_dir) / Path(name).name
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    return {"ok": True, "f": str(out_path), "s": len(data),
            "sha256": digest, "via": "upload", "url": url, "c": cid}


async def _agent_fetch_file(client, cid: str, name: str, out_dir,
                            timeout: float = 600.0, model=None,
                            extended_thinking: bool = False,
                            via: str = "auto") -> dict:
    """Retrieve `name` from the Agent VM in conversation `cid`.
    via="auto" (default): tmpfiles upload route first (one turn,
    hash-verified), gzip+base64 parts as fallback. via="upload" /
    "parts" force one route. Parts protocol: The Agent is given exact python3
    one-liners to run (no model arithmetic/slicing), each chunk is
    sha256-verified on arrival with up to _AGENT_FETCH_ATTEMPTS
    attempts per part (LLM transcription of long base64 is lossy —
    live 2026-12-22/23: truncated part, +3-byte mismatch, 24k-char
    part failing 3/3), and size+sha256 of the whole gunzipped file
    are verified before writing anything. Raises AgentFetchError
    (nothing written) on failure. Returns the pointer dict
    (ok/f/s/sha256/parts/c)."""
    if via in ("auto", "upload"):
        try:
            return await _agent_fetch_file_upload(
                client, cid, name, out_dir, timeout=timeout,
                model=model, extended_thinking=extended_thinking)
        except AgentFetchError:
            if via == "upload":
                raise
            # auto: fall through to the in-conversation parts route
    meta_cmd = (
        "python3 -c \"import base64,gzip,hashlib;"
        f"d=open('{name}','rb').read();"
        "print('SHA256',hashlib.sha256(d).hexdigest());"
        "print('SIZE',len(d));"
        "print('GZB64',len(base64.b64encode("
        "gzip.compress(d,9,mtime=0))))\"")
    meta_prompt = (
        f"Retrieve a file you produced earlier in this conversation: {name}\n"
        f"Run exactly this command:\n{meta_cmd}\n"
        "Reply with ONLY its output lines and nothing else.\n"
        "If the file does not exist, reply with ONLY: NOT_FOUND")
    text, _ = await _agent_web_send(client, meta_prompt,
                                    timeout=timeout, cid=cid, model=model,
                                    extended_thinking=extended_thinking)
    meta = _parse_fetch_metadata(text)
    if meta is None:
        raise AgentFetchError(
            f"metadata turn unparseable for {name!r} "
            f"(missing file?): {text[:200]!r}")
    sha256, size, gzb64_len = meta
    parts = _fetch_part_count(gzb64_len)
    if parts > _AGENT_FETCH_MAX_PARTS:
        raise AgentFetchError(
            f"{name!r} is {size} bytes ({gzb64_len} gzip-base64 "
            f"chars = {parts} parts), over the "
            f"{_AGENT_FETCH_MAX_PARTS}-part cap; split it in the "
            "Agent VM first")
    chunk = _fetch_chunk_len(gzb64_len, parts)
    # Per-part hashes first, so a corrupted transcription is caught
    # (and re-asked) per part instead of failing the whole file.
    hash_cmd = (
        "python3 -c \"import base64,gzip,hashlib;"
        f"s=base64.b64encode(gzip.compress(open('{name}','rb')"
        ".read(),9,mtime=0)).decode();"
        "[print(f'PART{i+1}_SHA256',hashlib.sha256("
        f"s[i*{chunk}:(i+1)*{chunk}].encode()).hexdigest()) "
        f"for i in range({parts})]\"")
    hash_prompt = (
        f"Continue retrieving {name}. Run exactly this command:\n"
        f"{hash_cmd}\n"
        "Reply with ONLY its output lines and nothing else.")
    text, _ = await _agent_web_send(client, hash_prompt,
                                    timeout=timeout, cid=cid, model=model,
                                    extended_thinking=extended_thinking)
    part_hashes = _parse_part_hashes(text, parts)
    if part_hashes is None:
        raise AgentFetchError(
            f"part-hash turn unparseable for {name!r}: {text[:200]!r}")
    slices = []
    for i in range(1, parts + 1):
        part_cmd = (
            "python3 -c \"import base64,gzip;"
            f"s=base64.b64encode(gzip.compress(open('{name}','rb')"
            ".read(),9,mtime=0)).decode();"
            f"print(s[{(i - 1) * chunk}:{i * chunk}])\"")
        prompt = (
            f"Continue retrieving {name}. Run exactly this command:\n"
            f"{part_cmd}\n"
            f"Reply with ONLY:\nPART{i}_START\n<the command output, "
            f"no line breaks>\nPART{i}_END\nNo other text.")
        part = None
        last_len = None
        for _attempt in range(_AGENT_FETCH_ATTEMPTS):
            try:
                text, _ = await _agent_web_send(client, prompt,
                                                timeout=timeout, cid=cid, model=model,
                                    extended_thinking=extended_thinking)
            except Exception:
                continue    # transient stream errors (e.g. 1173) retry
            cand = _extract_part(text, i)
            last_len = len(cand) if cand is not None else None
            if cand is not None and hashlib.sha256(
                    cand.encode()).hexdigest() == part_hashes[i - 1]:
                part = cand
                break
        if part is None:
            raise AgentFetchError(
                f"part {i}/{parts} of {name!r} failed sha256 "
                f"verification after {_AGENT_FETCH_ATTEMPTS} attempts "
                f"(last candidate {last_len} chars, expected "
                f"{min(chunk, gzb64_len - (i - 1) * chunk)}); "
                "nothing written")
        slices.append(part)
    try:
        data = gzip.decompress(
            base64.b64decode("".join(slices), validate=True))
    except Exception as e:
        raise AgentFetchError(
            f"gzip/base64 decode failed for {name!r}: {e}")
    if len(data) != size:
        raise AgentFetchError(
            f"size mismatch for {name!r}: got {len(data)} bytes, "
            f"expected {size}; nothing written")
    digest = hashlib.sha256(data).hexdigest()
    if digest != sha256:
        raise AgentFetchError(
            f"sha256 mismatch for {name!r}: got {digest}, "
            f"expected {sha256}; nothing written")
    out_path = Path(out_dir) / Path(name).name
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    return {"ok": True, "f": str(out_path), "s": len(data),
            "sha256": digest, "parts": parts, "c": cid}

async def _generate_media(client, prompt, kind, aspect=_ASPECT_LANDSCAPE, timeout=600.0):
    """Full media pipeline. Returns (media_obj, cid, text).
    1. Prime the conversation with a cheap text turn (a media request
       as the first turn is rejected, error 1053).
    2. Send the prompt with the media tool flag injected (contextvar).
    3. Poll read_chat until the finished media appears.
    Raises MediaStopped when the server ends the turn with a verdict
    instead of media; RuntimeError when no conversation could be opened.
    """
    _install_media_proxy()
    _t0 = time.monotonic()
    chat = client.start_chat()
    await asyncio.wait_for(
        chat.send_message("I want to create media. Reply with just: READY"),
        timeout=120)
    cid = chat.cid
    if not cid:
        raise RuntimeError("failed to open a conversation for media generation")
    # Video needs the video model header; music uses the default model.
    if kind == "video":
        chat.model = _VIDEO_MODEL
    tok = _media_ctx.set(kind)
    atok = _media_aspect.set(aspect)
    try:
        try:
            await asyncio.wait_for(chat.send_message(prompt), timeout=180)
        except asyncio.TimeoutError:
            # The send may still be running server-side; the media can
            # still land on the turn — poll the conversation either way.
            pass
    finally:
        _media_ctx.reset(tok)
        _media_aspect.reset(atok)
    # Overall deadline: prime+send already burned part of the budget, so
    # the poll gets only what is left — otherwise a stalled video turn
    # outlives the caller's timeout with no verdict (live 2026-12-22:
    # 700s harness cap killed it before the internal 600s poll ended).
    remaining = max(5.0, timeout - (time.monotonic() - _t0))
    media, text = await _poll_media(client, cid, kind, timeout=remaining)
    if media is None:
        if text and _looks_like_quota(text):
            raise MediaStopped(text, cid=cid)
        raise MediaStopped(
            f"MEDIA_TIMEOUT: no {kind} landed within {timeout:.0f}s "
            f"(last turn text: {text[:120]!r}); re-read with --read-chat {cid}",
            cid=cid, kind="timeout")
    return media, cid, text

# ── Conversation state ───────────────────────────────────────

class ChatRef:
    def __init__(self, metadata: list):
        self.metadata = metadata

def load_conv(path: str) -> dict | None:
    p = Path(path)
    if not p.exists(): return None
    try:
        s = json.loads(p.read_text(encoding="utf-8"))
        if s.get("metadata") and len(s["metadata"]) >= 1: return s
    except (json.JSONDecodeError, KeyError): pass
    return None

def save_conv(path: str, state: dict):
    state["updated"] = datetime.now(timezone.utc).isoformat()
    Path(path).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

# ── Helpers ──────────────────────────────────────────────────

def fail(code: str, msg: str, extra: dict | None = None):
    out = {"ok": False, "err": code, "msg": msg}
    if extra: out.update(extra)
    print(json.dumps(out)); sys.exit(1)

# ── Gemini Agent (Android app) headless via ADB ─────────────
# The Agent tab / Gemini Spark beta (AGSA "Robin"/"Remy", gRPC RobinService)
# also lives on the web since 2026-12-22 (/agent; read RPCs above, send path
# unverified). This driver
# runs it headlessly over adb: launch app, open sidebar entry (Agent / Spark),
# type prompt, send, then poll uiautomator dumps until the reply stabilises.
# No root, no MITM, no tokens.

def _agent_adb_bin() -> str:
    for c in (os.getenv("ADB_BIN"), shutil.which("adb"),
              str(Path.home() / "android-sdk/platform-tools/adb")):
        if c and Path(c).exists():
            return c
    raise RuntimeError("ADB_NOT_FOUND: adb binary not found (set ADB_BIN)")



class AgentAdb:
    GEMINI_PKG = "com.google.android.apps.bard"
    AGSA_PKG = "com.google.android.googlequicksearchbox"

    def __init__(self, serial: str | None = None):
        self.adb = _agent_adb_bin()
        self.serial = self._pick_serial(serial)

    # ── transport ────────────────────────────────────────────
    def shell(self, *args, timeout=40) -> str:
        r = subprocess.run([self.adb, "-s", self.serial, "shell",
                            " ".join(shlex.quote(str(a)) for a in args)],
                           capture_output=True, timeout=timeout)
        return r.stdout.decode("utf-8", "replace")

    def keyevent(self, code):
        self.shell("input", "keyevent", str(code))

    def tap(self, x, y):
        self.shell("input", "tap", str(x), str(y))

    def _pick_serial(self, explicit: str | None) -> str:
        out = subprocess.run([self.adb, "devices", "-l"], capture_output=True,
                             text=True, timeout=20).stdout
        serials = [ln.split()[0] for ln in out.splitlines()[1:]
                   if len(ln.split()) >= 2 and ln.split()[1] == "device"]
        if not serials:
            raise RuntimeError("NO_DEVICE: no adb device in 'device' state "
                               "(enable wireless debugging on the phone)")
        env = explicit or os.getenv("ANDROID_SERIAL") or os.getenv("GEMINI_AGENT_DEVICE")
        if env:
            if env in serials:
                return env
            raise RuntimeError("DEVICE_NOT_FOUND: " + env + " not in " + ",".join(serials))
        tcp = [s for s in serials if ":" in s]
        return (tcp or serials)[0]

    # ── screen state ─────────────────────────────────────────
    def focus(self) -> str:
        out = self.shell("dumpsys", "window", "displays")
        m = re.search(r"mCurrentFocus=Window\{[^}]*\}", out)
        return m.group(0) if m else out[:120]

    def wake(self):
        if "mWakefulness=Awake" not in self.shell("dumpsys", "power"):
            self.keyevent(224)  # WAKEUP
            time.sleep(1)
        self.shell("wm", "dismiss-keyguard")
        time.sleep(0.5)

    # ── uiautomator ──────────────────────────────────────────
    def dump_nodes(self, retries=4) -> list[dict]:
        xml = ""
        for _ in range(retries):
            if "dumped" in self.shell("uiautomator", "dump", "--compressed", "/sdcard/ui.xml"):
                xml = self.shell("cat", "/sdcard/ui.xml")
                break
            time.sleep(1)
        try:
            root = ET.fromstring(xml)
        except Exception:
            raise RuntimeError("UI_DUMP_FAILED: uiautomator dump did not succeed")
        out = []
        for el in root.iter("node"):
            a = el.attrib
            b = [int(v) for v in re.findall(r"-?\d+", a.get("bounds", "[0,0][0,0]"))]
            out.append({"t": a.get("text", ""), "d": a.get("content-desc", ""),
                        "id": a.get("resource-id", ""),
                        "cls": a.get("class", "").split(".")[-1], "b": b})
        return out

    @staticmethod
    def center(n):
        b = n["b"]
        return (b[0] + b[2]) // 2, (b[1] + b[3]) // 2

    def tap_node(self, n):
        x, y = self.center(n)
        self.tap(x, y)

    @staticmethod
    def _clean(s: str) -> str:
        return s.replace("\u2060", "").strip()

    # ── surface detection ────────────────────────────────────
    def _is_dashboard(self, nodes) -> bool:
        return any("agent_dashboard_compose_content" in n["id"] for n in nodes) or \
               any(n["t"] in ("描述任務", "Describe a task", "Describe task") for n in nodes)

    def _is_thread(self, nodes) -> bool:
        return any(n["d"] == "打開任務" for n in nodes)

    # ── navigation ───────────────────────────────────────────
    def open(self, fresh=False, timeout=40) -> tuple[list[dict], str]:
        """Ensure the app shows an Agent surface. Returns (nodes, 'dashboard'|'thread')."""
        self.wake()
        if fresh:
            self.shell("am", "force-stop", self.GEMINI_PKG)
            self.shell("am", "force-stop", self.AGSA_PKG)
            end = time.time() + 8
            while time.time() < end and self.AGSA_PKG in self.focus():
                time.sleep(0.5)
            time.sleep(1)
        if self.AGSA_PKG not in self.focus():
            self.shell("monkey", "-p", self.GEMINI_PKG, "-c",
                       "android.intent.category.LAUNCHER", "1")
            end, hits = time.time() + timeout, 0
            while time.time() < end:
                if self.AGSA_PKG in self.focus():
                    hits += 1
                    if hits >= 2:
                        break
                else:
                    hits = 0
                time.sleep(1)
            if hits < 2 and self.AGSA_PKG not in self.focus():
                raise RuntimeError("LAUNCH_FAILED: " + self.focus())
            time.sleep(3)
        nodes = self.dump_nodes()
        # task chat view (beta): back to dashboard for a fresh prompt
        back = next((n for n in nodes if n["d"] in ("返回", "Back")), None)
        if back is not None and not self._is_dashboard(nodes) and not self._is_thread(nodes):
            self.tap_node(back); time.sleep(2)
            nodes = self.dump_nodes()
        if self._is_dashboard(nodes):
            return nodes, "dashboard"
        if self._is_thread(nodes):
            return nodes, "thread"
        # legacy task sheet open? close it
        ct = next((n for n in nodes if n["d"] in ("閂埋任務", "Close tasks")), None)
        if ct is not None:
            self.tap_node(ct); time.sleep(2)
            nodes = self.dump_nodes()
            if self._is_dashboard(nodes): return nodes, "dashboard"
            if self._is_thread(nodes): return nodes, "thread"
        # open side drawer
        if not any(n["t"] in ("Agent", "Spark") for n in nodes):
            menu = next((n for n in nodes if n["d"] in (
                "開啟側欄", "開啟導覽選單", "導覽選單", "Open navigation",
                "Navigation menu", "Show navigation drawer")), None)
            if menu is None:
                raise RuntimeError("NO_MENU: cannot find navigation menu button | " +
                                   " ".join(n["t"] for n in nodes if n["t"])[:120])
            self.tap_node(menu); time.sleep(2)
            nodes = self.dump_nodes()
        entry = next((n for n in nodes if n["t"] in ("Agent", "Spark")), None)
        if entry is None:
            labels = [n["t"] for n in nodes if n["t"]][:25]
            raise RuntimeError("NO_AGENT_ENTRY: sidebar has no Agent/Spark item | " +
                               " ".join(labels)[:200])
        self.tap_node(entry)
        end = time.time() + 25
        while time.time() < end:
            time.sleep(1.5)
            nodes = self.dump_nodes()
            if self._is_dashboard(nodes):
                return nodes, "dashboard"
            if self._is_thread(nodes):
                return nodes, "thread"
        raise RuntimeError("AGENT_UI_NOT_REACHED: " +
                           " ".join(n["t"] for n in nodes if n["t"])[:120])

    # ── typing ───────────────────────────────────────────────
    def _type(self, text: str):
        if any(ord(ch) > 126 for ch in text):
            raise RuntimeError("NON_ASCII: adb `input text` cannot type non-ASCII — "
                               "use an ASCII prompt or the phone UI")
        safe = text.replace(" ", "%s")
        safe = re.sub(r"[\"'`$\\|&<>;()\[\]{}*?#~]", " ", safe)
        safe = re.sub(r"\s+", "%s", safe)
        self.shell("input", "text", safe)

    def _submit(self, prompt: str, nodes, verbose=False):
        ed = next((n for n in nodes if "chat_input" in n["id"] and n["cls"] == "EditText"), None) \
             or next((n for n in nodes if n["cls"] == "EditText"), None)
        if ed is None:
            raise RuntimeError("NO_INPUT: agent input field not found")
        self.tap_node(ed); time.sleep(1)
        self._type(prompt)
        time.sleep(1)
        nodes = self.dump_nodes()
        sb = next((n for n in nodes if n["d"] in ("發送", "Send")), None) \
             or next((n for n in nodes if "send_button" in n["id"]), None)
        if sb is None:
            raise RuntimeError("NO_SEND: send button not found")
        self.tap_node(sb)
        if verbose:
            print("[adb_agent] submitted", file=sys.stderr)

    # ── main: send + wait ────────────────────────────────────
    def send(self, prompt: str, timeout: int = 300, poll: float = 2.0,
             fresh: bool = False, verbose: bool = False) -> dict:
        t0 = time.time()
        nodes, mode = self.open(fresh=fresh)
        prompt_norm = self._clean(prompt)
        base = set(self._clean(n["t"]) for n in nodes if n["t"])
        self._submit(prompt, nodes, verbose=verbose)

        if mode == "dashboard":
            def _is_time(t):
                return bool(re.fullmatch(
                    r"(剛剛|Just now|今天|昨天|Yesterday|Today|\d+\s*(秒|分鐘|小時|天|週)前|"
                    r"\d+\s*(sec|min|hour|day|week)s?\s*ago|\d{1,2}:\d{2})", t))

            deadline = time.time() + timeout
            opened = False
            for attempt in range(3):
                row = None
                by_end = min(deadline, time.time() + 45)
                while time.time() < by_end and row is None:
                    time.sleep(poll)
                    nodes = self.dump_nodes()
                    if self._is_dashboard(nodes):
                        titles = [n for n in nodes if n["t"] and 470 < n["b"][1] < 900
                                  and not _is_time(self._clean(n["t"]))
                                  and self._clean(n["t"]) not in (
                                      "Initializing task", "全部", "已預定", "需要輸入資料",
                                      "進行中", "已完成")]
                        if titles:
                            fresh = any(re.search(r"(剛剛|Just now)", n["t"]) for n in nodes) \
                                or any(self._clean(n["t"]) not in base for n in titles)
                            if fresh:
                                row = min(titles, key=lambda n: n["b"][1])
                if row is None:
                    raise RuntimeError("TASK_ROW_NOT_FOUND: new task did not appear on dashboard")
                self.tap_node(row)
                time.sleep(2)
                nodes = self.dump_nodes()
                um = next((n for n in nodes if "user_message_text" in n["id"]), None)
                if um is not None and self._clean(um["t"]) == prompt_norm:
                    opened = True
                    if verbose:
                        print(f"[adb_agent] opened own task ({time.time()-t0:.0f}s)", file=sys.stderr)
                    break
                # opened a different task (title collision / list shifted): go back
                back = next((n for n in nodes if n["d"] in ("返回", "Back")), None)
                if back is not None:
                    self.tap_node(back); time.sleep(2)
            if not opened:
                raise RuntimeError("TASK_OPEN_FAILED: could not open the new task's chat view")
            last, stable = None, 0
            while time.time() < deadline:
                time.sleep(poll)
                nodes = self.dump_nodes()
                texts = [self._clean(n["t"]) for n in nodes
                         if "assistant_robin_text" in n["id"] and n["t"]]
                joined = "\n".join(texts).strip()
                generating = any("停止" in n["d"] or "Stop" in n["d"] for n in nodes) or \
                             any("cancel" in n["id"].lower() for n in nodes)
                if verbose:
                    print(f"[adb_agent] t={time.time()-t0:.0f}s len={len(joined)} gen={generating}",
                          file=sys.stderr)
                if joined:
                    if joined == last:
                        stable += 1
                    else:
                        stable, last = 0, joined
                    if stable >= 2 and not generating:
                        return {"text": joined, "elapsed": round(time.time() - t0, 1),
                                "surface": "dashboard"}
            raise RuntimeError(f"TIMEOUT: no stable agent reply after {timeout}s")

        # legacy thread surface: diff TextViews against pre-send baseline
        last, stable, new = None, 0, []
        end = time.time() + timeout
        while time.time() < end:
            time.sleep(poll)
            nodes = self.dump_nodes()
            cur = [self._clean(n["t"]) for n in nodes if n["t"]]
            seen = set()
            new = []
            for t in cur:
                if not t or t == prompt_norm or t in base or t in seen:
                    continue
                seen.add(t)
                if re.fullmatch(r"(今天|Yesterday|Today).{0,3}\d{1,2}:\d{2}|\d{1,2}:\d{2}|"
                                r"\d{1,2}月\d{1,2}日.*", t) or t in ("問 Gemini", "Ask Gemini"):
                    continue
                new.append(t)
            generating = any("停止" in n["d"] or "Stop" in n["d"] for n in nodes)
            joined = "\n".join(new)
            if verbose:
                print(f"[adb_agent] t={time.time()-t0:.0f}s len={len(joined)} gen={generating}",
                      file=sys.stderr)
            if joined:
                if joined == last:
                    stable += 1
                else:
                    stable, last = 0, joined
                if stable >= 2 and not generating:
                    return {"text": joined.strip(), "elapsed": round(time.time() - t0, 1),
                            "surface": "thread"}
        raise RuntimeError(f"TIMEOUT: no stable agent reply after {timeout}s")

# ── Main CLI class ───────────────────────────────────────────

class GeminiCLI:
    def __init__(self):
        self.client = None
        self.raw_mode = False

    def log(self, msg: str):
        if not self.raw_mode:
            print(f"[gemini] {msg}", file=sys.stderr)

    def pointer(self, out_path: Path, conv_state: dict | None = None,
                images: list | None = None, videos: list | None = None, media: list | None = None,
                code_blocks: int = 0, thoughts: bool = False,
                model_label: str = "", gem_name: str = "", deep_research: bool = False, temporary: bool = False, cid: str | None = None):
        p = {"ok": True, "f": self._short(out_path), "s": out_path.stat().st_size}
        if code_blocks: p["b"] = code_blocks
        if images: p["imgs"] = len(images)
        if videos: p["vids"] = len(videos)
        if media: p["media"] = len(media)
        if thoughts: p["thoughts"] = True
        if model_label: p["model"] = model_label
        if gem_name: p["gem"] = gem_name
        if deep_research: p["dr"] = True
        if temporary: p["tmp"] = True
        if conv_state:
            p["c"] = conv_state.get("cid")
            p["t"] = conv_state.get("turns")
        # Always surface the chat id when known: --deep-research-status and
        # --read-chat need it, and the DR pointer previously carried none
        # (live 2026-12-22, status leg BLOCKED for lack of an id to poll).
        if cid: p["cid"] = cid
        print(json.dumps(p))

    @staticmethod
    def _short(p: Path) -> str:
        try: return "./" + str(p.resolve().relative_to(Path.cwd())).replace("\\", "/")
        except ValueError: return str(p.resolve())

    def parse_code_blocks(self, text: str) -> list:
        return [{"lang": m[0], "code": m[1].strip()}
                for m in re.findall(r"```(\w*)\n(.*?)```", text, re.DOTALL)]

    def _pw_fallback(self, gem_id: str, prompt: str, output: str | None = None):
        """Playwright browser fallback for Gem operations."""
        try:
            import subprocess
            pw = str(Path(__file__).resolve().parent / "gem-pw")
            args = [sys.executable, pw, gem_id]
            if output: args.extend(["-o", output])
            args.append(prompt)
            r = subprocess.run(args, capture_output=True, text=True, timeout=180)
            if r.returncode == 0 and r.stdout.strip():
                pwj = json.loads(r.stdout.strip())
                if pwj.get("ok"): return pwj
        except Exception: pass
        return None

    async def run(self):
        if hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')

        p = argparse.ArgumentParser(
            description="gemini — AI-agent-native CLI for Gemini Web + Gems",
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog="""Examples:
  gemini AbCdEf1234 "Hello"                          # chat with a Gem
  gemini AbCdEf1234 -c sess.json --new "start"        # multi-turn
  gemini AbCdEf1234 -f report.pdf -m pro "analyze"    # file upload
  gemini AbCdEf1234 -i chart.png "explain trend"      # image upload
  gemini AbCdEf1234 --img "a cat flying"              # image generation
  gemini --video "a puppy in a sunny field"            # video generation (Veo)
  gemini --music "upbeat electronic track"             # music generation (Lyria)
  gemini --video "city at dusk" --aspect portrait      # portrait video
  gemini AbCdEf1234 --deep-research "topic"           # deep research
  gemini --init                                        # cache auth
  gemini --login                                       # browser login
  gemini --list-models                                 # available models
  gemini --list-gems                                   # your Gems
  gemini --create-gem MyGem -p "system prompt"        # create Gem
  gemini --edit-gem MyGem -n "NewName" -d "Desc"      # edit Gem
  gemini --delete-gem AbCdEf1234                       # delete Gem
  gemini --list-chats                                  # chat history
  gemini --read-chat c_xxx                             # read a chat
  gemini --fetch-latest c_xxx                          # fetch latest turn
  gemini --deep-research-status <research_id>          # research status
  gemini --account-status                              # check account
  gemini --setup-search-gem                            # create search Gem
  gemini -p "prompt" --temporary                       # temporary chat
  gemini -p "prompt" --show-thoughts -m thinking       # show thinking traces
  gemini -p "hi" --save-videos ./vids                  # save Veo videos
  gemini --agent "check my calendar tomorrow"         # Gemini Agent (Android app via adb)
  gemini --agent --agent-fresh -o out.md "run a task"  # relaunch app, save reply
  gemini --agent-list                                  # web Agent goals (ListRemyGoals)
  gemini --agent-get <goal-id>                         # one web Agent goal
  gemini --agent-search "calendar"                     # search web Agent goals
  gemini --agent-schedules                             # web Agent schedules
  gemini --agent-tasks                                 # web Agent tasks (GetAllTasks)
  gemini --agent-skills                                # Agent skills (Gems migrated)
  gemini --agent-connectors                            # custom MCP connectors
  gemini --agent-web "run a task"                      # send to web Agent (featureMode 40)

Output: compact JSON pointer on stdout, full response on disk.""")
        
        # Core
        p.add_argument("url", nargs="?", help="Shared Gem URL or Gem ID")
        p.add_argument("prompt", nargs="*", help="Prompt text (reads stdin if empty)")
        # Files
        p.add_argument("-i", "--image", action="append", dest="images", default=[], metavar="FILE")
        p.add_argument("-f", "--file", action="append", dest="files", default=[], metavar="FILE")
        # Conversation
        p.add_argument("-c", "--conversation", metavar="FILE", help="Conversation state file")
        p.add_argument("--new", action="store_true", dest="new_conv", help="Start fresh")
        # Model
        p.add_argument("-m", "--model", choices=["flash","pro","thinking","lite","hydrogen","flash-lite","auto","helium","neon"],
                       help="Model: flash, pro, thinking, lite, hydrogen (web default), "
                            "flash-lite, auto (account default), helium/neon "
                            "(Task-tab registered names, when the account offers them). "
                            "Honoured by --agent-web/--agent-task/-file/--agent-fetch-file too")
        p.add_argument("--thinking", choices=["standard","plus","extended","low","medium","high"],
                       help="Thinking tier: standard/low, plus/medium, extended/high")
        # Image gen
        p.add_argument("--img-gen", action="store_true", dest="image_gen", help="Force image gen")
        p.add_argument("--img", dest="image_prompt", metavar="PROMPT", help="Generate image")
        # Video / music gen (Veo / Lyria via the web media tool flag)
        p.add_argument("--video", dest="video_prompt", metavar="PROMPT", help="Generate video (Veo)")
        p.add_argument("--music", dest="music_prompt", metavar="PROMPT", help="Generate music (Lyria)")
        p.add_argument("--aspect", choices=["landscape", "portrait"], default="landscape",
                       help="Video aspect ratio (default landscape)")
        # Deep research
        p.add_argument("--deep-research", action="store_true", dest="deep_research",
                       help="Deep research mode (~1-10 min)")
        # Streaming
        p.add_argument("--stream", action="store_true", dest="stream",
                       help="Stream tokens in real-time")
        # Output
        p.add_argument("-o", "--output", metavar="FILE", help="Output file")
        p.add_argument("--json-out", action="store_true", help="Write .json not .md")
        p.add_argument("--brief", action="store_true", help="Prepend 'Be concise.'")
        p.add_argument("-q", "--quiet", action="store_true", help="Suppress stderr")
        p.add_argument("--raw", action="store_true", dest="raw_mode", help="Zero stderr")
        # Auth
        p.add_argument("--browser", choices=["chrome","firefox","edge","safari"], help="Browser for cookies")
        p.add_argument("--cookies-file", dest="cookies_file", metavar="FILE",
                       help="Import full .google.com cookie jar (header/Netscape/JSON); "
                            "or set GEMINI_COOKIES_FILE. Credential — keep mode 600")
        p.add_argument("--init", action="store_true", help="Cache auth tokens from browser")
        p.add_argument("--login", action="store_true", help="Open browser for login")
        p.add_argument("-p", "--prompt-flag", dest="prompt_flag", help="Prompt (alt to positional/stdin)")
        # Gem CRUD
        p.add_argument("--create-gem", dest="create_gem_name", metavar="NAME", help="Create a new Gem")
        p.add_argument("--edit-gem", dest="edit_gem_id", metavar="ID_OR_NAME",
                       help="Edit an existing Gem")
        p.add_argument("-n", "--new-name", dest="edit_new_name", help="New name for --edit-gem")
        p.add_argument("-d", "--desc", dest="edit_new_desc", help="New description for --edit-gem")
        p.add_argument("-S", "--system-instruction", dest="edit_sys_instr",
                       help="System instruction for --create-gem or --edit-gem")
        p.add_argument("--delete-gem", dest="delete_gem_id", metavar="ID", help="Delete a Gem")
        p.add_argument("--gem-info", action="store_true", help="Fetch Gem metadata")
        p.add_argument("--clear", action="store_true", dest="clear_conv", help="Delete conv file")
        # Discovery
        p.add_argument("--list-models", action="store_true", help="List models")
        p.add_argument("--list-gems", action="store_true", help="List Gems")
        p.add_argument("--list-chats", action="store_true", help="List chat history")
        p.add_argument("--read-chat", dest="read_chat_id", metavar="CID", help="Read a chat by ID")
        p.add_argument("--delete-chat", dest="delete_chat_id", metavar="CID", help="Delete a chat")
        p.add_argument("-l", "--limit", type=int, default=50, help="Limit for list commands")
        # Account
        p.add_argument("--account-status", action="store_true", help="Check account status")
        p.add_argument("--doctor", action="store_true",
                       help="Diagnose auth sources (which cookie jar is live) + capability probe")
        # Search Gem
        p.add_argument("--setup-search-gem", action="store_true", help="Create search grounding Gem")
        # Save images/videos/media
        p.add_argument("--save-images", metavar="DIR", help="Save generated images to DIR")
        p.add_argument("--save-videos", metavar="DIR", help="Save generated videos to DIR")
        p.add_argument("--save-media", metavar="DIR", help="Save generated media (audio/video) to DIR")
        # Chat modes
        p.add_argument("--temporary", action="store_true", help="Temporary chat (not saved to history)")
        p.add_argument("--agent", action="store_true", dest="agent_mode",
                       help="Run the prompt on Gemini Agent (Android app via adb, headless)")
        p.add_argument("--agent-device", metavar="SERIAL", dest="agent_device",
                       help="adb serial for --agent (default: ANDROID_SERIAL or first device)")
        p.add_argument("--agent-timeout", type=int, default=None, metavar="SEC",
                       dest="agent_timeout",
                       help="Agent reply timeout (default 300; 1800 for --agent-task/-file)")
        p.add_argument("--agent-fresh", action="store_true", dest="agent_fresh",
                       help="Force-stop Gemini/Google app before driving --agent")
        # Web Agent (/agent, live 2026-12-22): send = StreamGenerate
        # featureMode 40; reads/mutations via batchexecute (bundle-evidenced).
        p.add_argument("--agent-web", dest="agent_web_prompt", metavar="PROMPT",
                       help="Send a task to web Agent (featureMode 40; creates a Remy goal)")
        p.add_argument("--agent-cid", dest="agent_cid", metavar="CID",
                       help="Resume this Agent conversation for --agent-web/"
                            "--agent-task/-file (follow-up turn, same VM) "
                            "or name it for --agent-fetch-file")
        p.add_argument("--agent-task", dest="agent_task_prompt", metavar="PROMPT",
                       help="Long Agent task on Google's sandbox VM "
                            "(default timeout 1800; pointer lists [file-tag:] files)")
        p.add_argument("--agent-task-file", dest="agent_task_file", metavar="FILE",
                       help="Long Agent task, prompt read from FILE (no shell quoting)")
        p.add_argument("--agent-files", dest="agent_files_cid", metavar="CID",
                       help="List [file-tag:] attachment names in an Agent "
                            "conversation (retrieve with --agent-fetch-file)")
        p.add_argument("--agent-fetch-file", dest="agent_fetch_name", metavar="NAME",
                       help="Retrieve NAME from the Agent VM in --agent-cid "
                            "conversation, sha256-verified (see --agent-fetch-via)")
        p.add_argument("--agent-fetch-via", dest="agent_fetch_via",
                       choices=["auto", "upload", "parts"], default="auto",
                       help="Fetch route: auto = tmpfiles upload then base64 "
                            "parts fallback (default); upload = VM uploads to "
                            "tmpfiles.org (public host, ~60min); parts = "
                            "in-conversation gzip+base64 only")
        p.add_argument("--out-dir", dest="out_dir", metavar="DIR",
                       help="Directory for --agent-fetch-file output (default cwd)")
        p.add_argument("--agent-list", action="store_true", dest="agent_list",
                       help="List web Agent goals (ListRemyGoals GS7W1)")
        p.add_argument("--agent-get", dest="agent_get_id", metavar="ID",
                       help="Get one web Agent goal (GetRemyGoal mXV10b)")
        p.add_argument("--agent-search", dest="agent_search_query", metavar="QUERY",
                       help="Search web Agent goals (SearchRemyGoals cf1Ioc)")
        p.add_argument("--agent-schedules", action="store_true", dest="agent_schedules",
                       help="List web Agent schedules (ListRemySchedules Ey90Ac)")
        p.add_argument("--agent-tasks", action="store_true", dest="agent_tasks",
                       help="List web Agent tasks (GetAllTasks XPSWpd)")
        p.add_argument("--agent-vega-tasks", action="store_true", dest="agent_vega_tasks",
                       help="List Vega tasks (ListVegaTasks kSgaZb, payload unverified)")
        p.add_argument("--agent-skills", action="store_true", dest="agent_skills",
                       help="List Agent skills (ListManagedSkills cCSu7)")
        p.add_argument("--agent-connectors", action="store_true", dest="agent_connectors",
                       help="List custom MCP connectors (ListCustomMcpServers SFvMZb)")
        p.add_argument("--agent-pause", dest="agent_pause_id", metavar="ID",
                       help="Pause an Agent task by task id (PauseTask DH63Df [id])")
        p.add_argument("--agent-resume", dest="agent_resume_id", metavar="ID",
                       help="Resume an Agent task by task id (ResumeTask uFEB7 [id])")
        p.add_argument("--agent-confirm", dest="agent_confirm_id", metavar="ID",
                       help="Confirm an Agent task by task id (ConfirmTask ttdQDb [id])")
        # Skills (Gems migrated to Skills): CRUD via managed-skill RPCs.
        p.add_argument("--create-skill", dest="create_skill_name", metavar="NAME",
                       help="Create a Skill (name slugified; instructions via -p/-S/stdin)")
        p.add_argument("--list-skills", action="store_true", dest="list_skills",
                       help="List managed Skills (ListManagedSkills cCSu7)")
        p.add_argument("--get-skill", dest="get_skill_id", metavar="ID",
                       help="Get one Skill by id (GetManagedSkill pvBRnd)")
        p.add_argument("--delete-skill", dest="delete_skill_id", metavar="ID",
                       help="Delete a Skill by id (DeleteManagedSkill SL49ud)")
        p.add_argument("--recommended-skills", action="store_true", dest="recommended_skills",
                       help="List recommended Skills (ListRecommendedSkills z11P6b)")
        p.add_argument("--show-thoughts", action="store_true", help="Include thinking traces in output")
        # Additional fetchers
        p.add_argument("--fetch-latest", dest="fetch_latest_id", metavar="CID", help="Fetch latest turn for chat CID")
        p.add_argument("--deep-research-status", dest="deep_research_status_id", metavar="ID", help="Get deep research status by research ID")
        p.add_argument("--extract-canvas", metavar="FILE", help="Save Canvas/HTML artifact to FILE")
        # Timing
        p.add_argument("-t", "--timeout", type=int, default=None, help="Max seconds (default 120)")
        p.add_argument("--no-retry", action="store_true", help="Disable auto-retry")
        p.add_argument("--extract-code", type=int, dest="extract_code", metavar="N",
                       help="Save Nth code block to file")
        p.add_argument("--resume", dest="resume_session", metavar="ID",
                       help="Resume conversation by session ID")
        p.add_argument("--timeout-soft", type=int, dest="timeout_soft", metavar="SEC",
                       help="Warn at N seconds but keep waiting")
        # Gem target (without URL)
        p.add_argument("-g", "--gem", dest="gem_id", help="Gem ID for direct chat (no URL needed)")
        
        args = p.parse_intermixed_args()
        args.timeout_explicit = args.timeout is not None
        if args.timeout is None:
            args.timeout = 120
        args.agent_timeout_explicit = args.agent_timeout is not None
        if args.agent_timeout is None:
            args.agent_timeout = 300
        self.raw_mode = args.raw_mode or args.quiet
        _RAW_STDERR[0] = self.raw_mode
        if getattr(args, "cookies_file", None):
            _COOKIES_FILE[0] = args.cookies_file   # flag wins over env
        
        if self.raw_mode:
            _loguru.logger.remove()
            _loguru.logger.add(sys.stderr, level="CRITICAL")

        # ── Standalone: --agent (Gemini Agent on Android via adb, headless) ──
        if args.agent_mode:
            parts = ([args.url] if args.url else []) + list(args.prompt or [])
            prompt = (args.prompt_flag or " ".join(parts)).strip()
            if not prompt and not sys.stdin.isatty():
                prompt = _read_stdin_if_piped()
            if not prompt:
                fail("NO_PROMPT", "No prompt for --agent.")
            if any(ord(ch) > 126 for ch in prompt):
                fail("NON_ASCII", "adb `input text` cannot type non-ASCII — "
                     "use an ASCII prompt (the Agent UI on the phone accepts text normally).")
            if args.brief:
                prompt = "Be concise. " + prompt
            try:
                ag = AgentAdb(args.agent_device)
                self.log(f"agent via {ag.serial}")
                res = ag.send(prompt, timeout=args.agent_timeout, fresh=args.agent_fresh,
                              verbose=not self.raw_mode)
            except Exception as e:
                fail("AGENT_FAILED", str(e)[:300])
            ext = ".json" if args.json_out else ".md"
            out_path = Path(args.output) if args.output else Path(
                f"/tmp/gemini-agent-{datetime.now().strftime('%Y%m%d-%H%M%S')}{ext}")
            if args.json_out:
                out_path.write_text(json.dumps({"ok": True, "text": res["text"], "agent": True},
                                               ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                out_path.write_text(res["text"], encoding="utf-8")
            print(json.dumps({"ok": True, "f": self._short(out_path),
                              "s": out_path.stat().st_size, "agent": True,
                              "t": res["elapsed"], "dev": ag.serial}))
            return

        # ── Standalone: web Agent (/agent) ──
        _agent_read = None
        if args.agent_list: _agent_read = ("list", None)
        elif args.agent_get_id: _agent_read = ("get", args.agent_get_id)
        elif args.agent_search_query: _agent_read = ("search", args.agent_search_query)
        elif args.agent_schedules: _agent_read = ("schedules", None)
        elif args.agent_tasks: _agent_read = ("tasks", None)
        elif args.agent_vega_tasks: _agent_read = ("vega-tasks", None)
        elif args.agent_skills: _agent_read = ("skills", None)
        elif args.agent_connectors: _agent_read = ("connectors", None)
        if _agent_read or args.agent_web_prompt is not None or \
                args.agent_task_prompt is not None or args.agent_task_file or \
                args.agent_files_cid or args.agent_fetch_name or \
                args.agent_pause_id or args.agent_resume_id or args.agent_confirm_id:
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            _t0 = time.time()
            if args.agent_fetch_name:
                if not args.agent_cid:
                    fail("NO_CID", "--agent-fetch-file needs --agent-cid CID "
                         "(the Agent conversation that produced the file).")
                try:
                    client = _make_client(sid, ts)
                    await asyncio.wait_for(client.init(), timeout=90)
                    _amodel, _aext = _agent_model(
                        client, args.model, args.thinking)
                    ptr = await _agent_fetch_file(
                        client, args.agent_cid, args.agent_fetch_name,
                        args.out_dir or ".",
                        timeout=max(30, args.agent_timeout),
                        model=_amodel, extended_thinking=_aext,
                        via=args.agent_fetch_via)
                except AgentFetchError as e:
                    fail(e.code, str(e)[:500],
                         {"agent_web": True, "c": args.agent_cid,
                          "retry": False})
                except Exception as e:
                    fail(_agent_error_kind(str(e)), str(e)[:300],
                         {"agent_web": True, "retry": False})
                ptr["f"] = self._short(Path(ptr["f"]))
                ptr["agent_web"] = True
                ptr["model"] = friendly_model_label(_amodel)
                ptr["t"] = round(time.time() - _t0, 1)
                print(json.dumps(ptr))
                return
            if args.agent_files_cid:
                try:
                    client = _make_client(sid, ts)
                    await asyncio.wait_for(client.init(), timeout=90)
                    history = await client.read_chat(
                        args.agent_files_cid, limit=args.limit)
                    turns = list(reversed(history.turns)) if history \
                        and history.turns else []
                except Exception as e:
                    fail(_agent_error_kind(str(e)), str(e)[:300],
                         {"agent_web": True, "retry": False})
                if not turns:
                    fail("CHAT_NOT_FOUND",
                         f"Chat {args.agent_files_cid} not found or empty.")
                files = []
                for t in turns:
                    if t.role == "model":
                        for name in _parse_file_tags(t.text or ""):
                            if name not in files:
                                files.append(name)
                print(json.dumps({"ok": True, "agent_web": True,
                                  "c": args.agent_files_cid,
                                  "files": files, "n": len(files),
                                  "t": round(time.time() - _t0, 1)}))
                return
            if args.agent_task_prompt is not None or args.agent_task_file:
                if args.agent_task_file:
                    try:
                        prompt = Path(args.agent_task_file).read_text(
                            encoding="utf-8").strip()
                    except OSError as e:
                        fail("FILE_NOT_FOUND", str(e)[:300])
                else:
                    prompt = (args.agent_task_prompt
                              or " ".join(args.prompt or [])).strip()
                if not prompt:
                    fail("NO_PROMPT", "No prompt for --agent-task/-file.")
                if args.brief:
                    prompt = "Be concise. " + prompt
                _task_timeout = args.agent_timeout \
                    if args.agent_timeout_explicit else 1800
                try:
                    client = _make_client(sid, ts)
                    await asyncio.wait_for(client.init(), timeout=90)
                    _amodel, _aext = _agent_model(
                        client, args.model, args.thinking)
                    _progress: list = []
                    text, cid = await _agent_web_send(
                        client, prompt, timeout=max(30, _task_timeout),
                        cid=args.agent_cid, model=_amodel,
                        extended_thinking=_aext, progress=_progress)
                except Exception as e:
                    fail(_agent_error_kind(str(e)), str(e)[:300],
                         {"agent_web": True, "retry": False})
                out_path = Path(args.output) if args.output else Path(
                    f"/tmp/gemini-agent-task-"
                    f"{datetime.now().strftime('%Y%m%d-%H%M%S')}.md")
                out_path.write_text(text, encoding="utf-8")
                ptr = _agent_task_pointer(
                    self._short(out_path), out_path.stat().st_size, cid,
                    time.time() - _t0, text)
                ptr["model"] = friendly_model_label(_amodel)
                if _progress:
                    _trace = out_path.with_suffix(".progress.json")
                    _trace.write_text(json.dumps(
                        {"cid": cid, "progress": _progress},
                        ensure_ascii=False, indent=2), encoding="utf-8")
                    ptr["progress"] = self._short(_trace)
                    ptr["progress_steps"] = len(_progress)
                print(json.dumps(ptr))
                return
            if args.agent_web_prompt is not None:
                prompt = (args.agent_web_prompt or " ".join(args.prompt or [])).strip()
                if not prompt:
                    fail("NO_PROMPT", "No prompt for --agent-web.")
                if args.brief:
                    prompt = "Be concise. " + prompt
                try:
                    client = _make_client(sid, ts)
                    await asyncio.wait_for(client.init(), timeout=90)
                    _amodel, _aext = _agent_model(
                        client, args.model, args.thinking)
                    text, cid = await _agent_web_send(
                        client, prompt, timeout=max(30, args.agent_timeout),
                        cid=args.agent_cid, model=_amodel,
                        extended_thinking=_aext)
                except Exception as e:
                    fail(_agent_error_kind(str(e)), str(e)[:300],
                         {"agent_web": True, "retry": False})
                ext = ".json" if args.json_out else ".md"
                out_path = Path(args.output) if args.output else Path(
                    f"/tmp/gemini-agent-web-{datetime.now().strftime('%Y%m%d-%H%M%S')}{ext}")
                if args.json_out:
                    out_path.write_text(json.dumps(
                        {"ok": True, "text": text, "agent_web": True, "c": cid},
                        ensure_ascii=False, indent=2), encoding="utf-8")
                else:
                    out_path.write_text(text, encoding="utf-8")
                print(json.dumps({"ok": True, "f": self._short(out_path),
                                  "s": out_path.stat().st_size, "agent_web": True,
                                  "c": cid,
                                  "model": friendly_model_label(_amodel),
                                  "t": round(time.time() - _t0, 1)}))
                return
            for _name, _id in (("pause", args.agent_pause_id),
                               ("resume", args.agent_resume_id),
                               ("confirm", args.agent_confirm_id)):
                if _id:
                    try:
                        res = await _agent_mutation(sid, ts, _name, _id,
                                                    timeout=max(5, args.timeout))
                    except Exception as e:
                        _rpcid, _method = AGENT_WEB_MUTATIONS[_name]
                        fail(_agent_error_kind(str(e)), str(e)[:300],
                             {"rpc": _rpcid, "method": _method, "retry": False})
                    print(json.dumps({"ok": True, "agent_web": True,
                                      "action": _name, "rpc": res["rpc"],
                                      "id": _id, "n": len(res["items"]),
                                      "t": round(time.time() - _t0, 1)}))
                    return
            _action, _arg = _agent_read
            try:
                res = await _agent_web_read(sid, ts, _action, _arg,
                                            timeout=max(5, args.timeout))
            except Exception as e:
                _rpcid, _method, _, _proven = _agent_rpc_spec(_action, _arg)
                fail(_agent_error_kind(str(e)), str(e)[:300],
                     {"rpc": _rpcid, "method": _method,
                      "payload_proven": _proven, "retry": False})
            ext = ".json" if args.json_out else ".md"
            out_path = Path(args.output) if args.output else Path(
                f"/tmp/gemini-agent-web-{_action}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
            out_path.write_text(json.dumps(
                {"ok": True, "agent_web": True, "action": _action,
                 "rpc": res["rpc"], "method": res["method"],
                 "payload_proven": res["payload_proven"],
                 "items": res["items"], "payloads": res["payloads"]},
                ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps({"ok": True, "f": self._short(out_path),
                              "s": out_path.stat().st_size, "agent_web": True,
                              "action": _action, "rpc": res["rpc"],
                              "n": len(res["items"]),
                              "payload_proven": res["payload_proven"],
                              "t": round(time.time() - _t0, 1)}))
            return

        # ── Standalone: Skills CRUD ──
        _skill_action = None; _skill_payload = None
        if args.create_skill_name:
            _desc = (args.prompt_flag or args.edit_sys_instr
                     or " ".join(args.prompt or [])).strip()
            if not _desc and not sys.stdin.isatty():
                _desc = _read_stdin_if_piped().strip()
            if not _desc:
                fail("NO_PROMPT", "Provide skill description/instructions via -p, -S, stdin, or positional args.")
            _slug = _skill_slug(args.create_skill_name)
            if not _slug:
                fail("SKILL_NAME_INVALID", "Skill name must slugify to lowercase letters/numbers/hyphens.")
            _skill_action, _skill_payload = "create", [_slug, _desc]
        elif args.list_skills:
            _skill_action, _skill_payload = "list", []
        elif args.get_skill_id:
            _skill_action, _skill_payload = "get", [args.get_skill_id]
        elif args.delete_skill_id:
            _skill_action, _skill_payload = "delete", [args.delete_skill_id]
        elif args.recommended_skills:
            _skill_action, _skill_payload = "recommended", []
        if _skill_action:
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            _t0 = time.time()
            try:
                res = await _skill_rpc(sid, ts, _skill_action, _skill_payload,
                                       timeout=max(5, args.timeout))
            except Exception as e:
                _rpcid, _method = SKILL_RPCS[_skill_action]
                fail(_agent_error_kind(str(e)), str(e)[:300],
                     {"rpc": _rpcid, "method": _method, "retry": False})
            out_path = Path(args.output) if args.output else Path(
                f"/tmp/gemini-skill-{_skill_action}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
            out_path.write_text(json.dumps(
                {"ok": True, "skill": True, "action": _skill_action,
                 "rpc": res["rpc"], "method": res["method"],
                 "items": res["items"], "payloads": res["payloads"]},
                ensure_ascii=False, indent=2), encoding="utf-8")
            _ptr = {"ok": True, "f": self._short(out_path),
                    "s": out_path.stat().st_size, "skill": True,
                    "action": _skill_action, "rpc": res["rpc"],
                    "n": len(res["items"]), "t": round(time.time() - _t0, 1)}
            if res["items"]:
                _ptr["id"] = res["items"][0]["id"]
                _ptr["name"] = res["items"][0]["name"]
            print(json.dumps(_ptr))
            return

        # ── Standalone: --init ──
        if args.init:
            self.log("Extracting auth tokens from browser...")
            sid = os.getenv("GEMINI_SID")
            ts = os.getenv("GEMINI_TS")
            if sid:
                _save_auth_cache(sid, ts)
                print(json.dumps({"ok": True, "action": "init", "cached": str(AUTH_CACHE),
                                  "auth_src": "env", "sid_len": len(sid)}))
                return
            # Validate before saving: a profile that merely HOLDS cookies may be
            # sitting on a session Google already invalidated.
            src, sid, ts = _init_validated(args.browser or os.getenv("GEMINI_BROWSER"))
            if sid:
                print(json.dumps({"ok": True, "action": "init", "cached": str(AUTH_CACHE),
                                  "auth_src": src, "validated": True, "sid_len": len(sid)}))
            else:
                fail("AUTH_EXPIRED",
                     "No candidate authenticated. Sign in at gemini.google.com in a local "
                     "browser (or start the CDP browser signed in), then re-run --init.",
                     {"candidates_tried": [s for s, _, _ in _auth_candidates()],
                      "retry": False})
            return

        # ── Standalone: --login ──
        if args.login:
            sid, ts = _browser_login(preferred=args.browser or os.getenv("GEMINI_BROWSER"))
            if sid:
                print(json.dumps({"ok": True, "action": "login", "cached": str(AUTH_CACHE)}))
            else:
                fail("LOGIN_FAILED", "Login timed out.")
            return

        # ── Standalone: --account-status ──
        if args.account_status:
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            try:
                from gemini_webapi.constants import GRPC as _GRPC, AccountStatus as _AS
                from gemini_webapi.client import RPCData as _RPCData
                from gemini_webapi.utils.parsing import extract_json_from_response as _extract, get_nested_value as _gv
                client = _make_client(sid, ts)
                await client.init()
                
                result = {
                    "ok": True,
                    "status_code": int(client.account_status),
                    "status_name": client.account_status.name,
                    "status_desc": client.account_status.description,
                    "language": client.language,
                    "session_id": str(client.session_id),
                    "build": client.build_label,
                }
                
                # ── Email from HTML ──
                try:
                    r = await client.client.get("https://gemini.google.com/app")
                    emails = set(re.findall(r'[\w.+-]+@gmail\.com', r.text))
                    result["emails"] = sorted(emails)
                except Exception:
                    result["emails"] = []
                
                # ── Models ──
                try:
                    result["available_models"] = [str(m) for m in client.list_models()]
                except Exception:
                    result["available_models"] = []
                
                # ── Quota / usage limits ──
                try:
                    resp = await client._batch_execute([
                        _RPCData(rpcid=_GRPC.DEEP_RESEARCH_MODEL_STATE,
                                 payload="[[[1,11],[2,11],[6,11]]]"),
                        _RPCData(rpcid=_GRPC.DEEP_RESEARCH_MODEL_STATE,
                                 payload="[[[1,4],[2,4],[6,4]]]"),
                    ])
                    parts = _extract(resp.text)
                    quotas = []
                    for part in parts:
                        body_str = _gv(part, [2])
                        if not body_str: continue
                        body = json.loads(body_str)
                        # Format: [[[[None, model_id], ?, ?, [start_ts, end_ts], daily_limit, used], ...], '']
                        entries = body[0] if isinstance(body, list) and body else []
                        for entry in entries:
                            if not isinstance(entry, list) or len(entry) < 6: continue
                            quotas.append({
                                "model_type": entry[0][1] if entry[0] else None,
                                "model_hint": {4: "pro", 11: "flash"}.get(entry[0][1] if entry[0] else 0, "unknown"),
                                "daily_limit": entry[4],
                                "used": entry[5],
                                "remaining": entry[4] - entry[5] if entry[4] and entry[5] else None,
                            })
                    result["quota"] = quotas
                except Exception as e:
                    result["quota"] = []
                    result["quota_error"] = str(e)[:80]
                
                # ── Gems summary ──
                try:
                    await client.fetch_gems()
                    result["gem_count"] = len(client.gems)
                    if args.list_gems:
                        result["gems"] = [{"id": gid, "name": g.name}
                                          for gid, g in list(client.gems.items())[:args.limit]]
                except Exception:
                    # Stale-but-chat-valid credential: the lib path refuses, the
                    # browser-shaped LIST_BOTS still answers.
                    try:
                        _g = await _fetch_gems_rpc(sid, ts, language=result.get("language") or "en")
                        result["gem_count"] = len(_g)
                        if args.list_gems:
                            result["gems"] = _g[:args.limit]
                    except Exception:
                        result["gem_count"] = -1
                
                print(json.dumps(result, ensure_ascii=False))
            except Exception as e:
                fail("ACCOUNT_STATUS_FAILED", str(e))
            return

        # ── Standalone: --doctor ──
        # Answers "why did that call fail?" in one shot: which credential sources
        # exist, which of them actually opens /app (SNlM0e), which one would be
        # chosen, and whether the Gem/read paths work with it.
        if args.doctor:
            sources = []
            for src, c_sid, c_ts in _auth_candidates(args.browser or os.getenv("GEMINI_BROWSER")):
                entry = {"src": src, "sid": (c_sid or "")[:12], "has_ts": bool(c_ts),
                         "live": _probe_live(c_sid, c_ts)}
                if src.startswith("browser:"):
                    _, jar = _cookie_jar_for(c_sid)
                    entry["jar_cookies"] = len(jar)
                sources.append(entry)
            selected = next((s for s in sources if s["live"]), sources[0] if sources else None)
            out = {"ok": True, "auth_cache": str(AUTH_CACHE),
                   "auth_cache_exists": AUTH_CACHE.exists(),
                   "browser_flag": args.browser or os.getenv("GEMINI_BROWSER") or None,
                   "sources": sources,
                   "selected": selected["src"] if selected else None,
                   "live_available": bool(selected and selected["live"])}
            sid, ts = (resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
                       if sources else (None, None))
            if sid:
                try:
                    client = _make_client(sid, ts)
                    await client.init()
                    try:
                        out["models"] = [str(m) for m in client.list_models()]
                    except Exception:
                        out["models"] = []
                    try:
                        out["account_status"] = client.account_status.name
                    except Exception:
                        out["account_status"] = None
                except Exception as e:
                    out["init_error"] = str(e)[:200]
                try:
                    gems = await _fetch_gems_rpc(sid, ts)
                    out["gems_via_rpc"] = len(gems)
                except Exception as e:
                    out["gems_via_rpc"] = -1
                    out["gems_rpc_error"] = str(e)[:160]
            if not out.get("live_available"):
                out["hint"] = ("No live session found. Sign in at gemini.google.com in a local "
                               "browser (then rerun with --init), or set GEMINI_SID/GEMINI_TS.")
            print(json.dumps(out, ensure_ascii=False))
            return


        # ── Standalone: --setup-search-gem ──
        if args.setup_search_gem:
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            try:
                client = _make_client(sid, ts)
                await client.init()
                if SEARCH_GEM_PROMPT.exists():
                    sys_prompt = SEARCH_GEM_PROMPT.read_text().strip()
                else:
                    sys_prompt = "You are a search grounding assistant. Return results as compact JSON."
                gem = await client.create_gem(name=SEARCH_GEM_NAME, prompt=sys_prompt,
                                               description=SEARCH_GEM_DESC)
                print(json.dumps({"ok": True, "action": "setup-search-gem",
                                  "id": gem.id, "name": gem.name}))
            except Exception as e:
                fail("SETUP_FAILED", str(e))
            return

        # ── Standalone: --create-gem ──
        if args.create_gem_name:
            if args.prompt_flag:
                sys_prompt = args.prompt_flag
                stdin_content = _read_stdin_if_piped()
                if stdin_content:
                    sys_prompt = f"{sys_prompt}\n\n{stdin_content}"
            elif args.edit_sys_instr:
                sys_prompt = args.edit_sys_instr
            elif args.prompt:
                sys_prompt = " ".join(args.prompt)
            elif not sys.stdin.isatty():
                sys_prompt = _read_stdin_if_piped()
                if not sys_prompt:
                    fail("NO_PROMPT", "Provide system prompt via -p, -S, stdin, or positional args.")
            else:
                fail("NO_PROMPT", "Provide system prompt via -p, -S, stdin, or positional args.")
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            gem_id_out = None
            try:
                # Gems migrated to Skills: create a Skill (live-proven path).
                _slug = _skill_slug(args.create_gem_name)
                if _slug:
                    try:
                        _res = await _skill_rpc(sid, ts, "create",
                                                [_slug, sys_prompt],
                                                timeout=max(5, args.timeout))
                        if _res["items"]:
                            print(json.dumps({"ok": True, "action": "create-gem",
                                              "via": "create-skill",
                                              "id": _res["items"][0]["id"],
                                              "name": _res["items"][0]["name"]}))
                            return
                    except Exception as _skill_err:
                        self.log(f"create-skill route failed ({_skill_err}); "
                                 "falling through to legacy gem paths")
                try:
                    client = _make_client(sid, ts)
                    await client.init()
                    gem = await client.create_gem(
                        name=args.create_gem_name, prompt=sys_prompt,
                        description=f"Hermes task-specific Gem: {args.create_gem_name}")
                    gem_id_out = gem.id
                except Exception as lib_err:
                    # Fallback: browser-shaped RPC (lib headers get e,4 rejections)
                    rpc = await BrowserBatchRPC(sid, ts).init()
                    try:
                        payload = json.dumps([[args.create_gem_name,
                            f"Hermes task-specific Gem: {args.create_gem_name}",
                            sys_prompt, None, None, None, None, None, 0, None, 1,
                            None, None, None, []]])
                        text = await rpc.rpc("oMH3Zd", payload)
                        pl = _extract_rpc_payloads(text, "oMH3Zd")
                        gem_id_out = pl[0][0] if pl and pl[0] else None
                        if not gem_id_out:
                            raise RuntimeError(f"no gem id in response ({lib_err})")
                    finally:
                        await rpc.close()
                print(json.dumps({"ok": True, "action": "create-gem",
                                  "id": gem_id_out, "name": args.create_gem_name}))
            except Exception as e:
                fail("GEM_CREATE_FAILED",
                     f"{e} | Gems migrated to Skills (2026-12): the library "
                     f"create path and oMH3Zd no longer return a gem id on "
                     f"migrated accounts (live cyc236es+cyc236ha 2026-12-22, "
                     f"verified not created). Create in web Customize > "
                     f"Skills; list existing via --list-gems / --agent-skills.",
                     {"retry": False})
            return

        # ── Standalone: --edit-gem ──
        if args.edit_gem_id:
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            try:
                client = _make_client(sid, ts)
                await client.init()
                await client.fetch_gems()
                g = client.gems.get(args.edit_gem_id)
                if not g:
                    for gid, gg in client.gems.items():
                        if gg.name.lower() == args.edit_gem_id.lower():
                            g = gg; break
                if not g:
                    fail("GEM_NOT_FOUND", f"Gem '{args.edit_gem_id}' not found. Use --list-gems.")
                new_name = args.edit_new_name or g.name
                new_desc = args.edit_new_desc if args.edit_new_desc is not None else (g.description or "")
                new_instr = args.edit_sys_instr if args.edit_sys_instr else None
                await client.update_gem(gem=g, name=new_name, description=new_desc,
                                      prompt=new_instr)
                print(json.dumps({"ok": True, "action": "edit-gem",
                                  "id": g.id, "name": new_name}))
            except Exception as e:
                fail("GEM_EDIT_FAILED", str(e))
            return

        # ── Standalone: --delete-gem ──
        if args.delete_gem_id:
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            try:
                try:
                    client = _make_client(sid, ts)
                    await client.init()
                    await client.delete_gem(args.delete_gem_id)
                except Exception:
                    # Fallback: browser-shaped RPC DELETE_BOT UXcSJb
                    rpc = await BrowserBatchRPC(sid, ts).init()
                    try:
                        await rpc.rpc("UXcSJb", json.dumps([args.delete_gem_id, [0, None, 0]]))
                    finally:
                        await rpc.close()
                print(json.dumps({"ok": True, "action": "delete-gem", "id": args.delete_gem_id}))
            except Exception as e:
                fail("GEM_DELETE_FAILED", str(e))
            return

        # ── Standalone: --clear ──
        if args.clear_conv:
            if not args.conversation:
                fail("NO_CONV", "Use --clear with -c <file>.")
            fp = Path(args.conversation)
            existed = fp.exists()
            if existed: fp.unlink()
            print(json.dumps({"ok": True, "action": "clear", "file": str(fp),
                              "was_present": existed}))
            return

        # ── Standalone: --list-chats ──
        if args.list_chats:
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            try:
                # gemini_webapi list_chats returns empty (missing headers); use browser-shaped RPC
                rpc = await BrowserBatchRPC(sid, ts).init()
                try:
                    text = await rpc.rpc("MaZiqc", [args.limit, None, [0, None, 1]])
                    payloads = _extract_rpc_payloads(text, "MaZiqc")
                    if not payloads:
                        # Empty payloads = failed read, not "no chats": the
                        # server answers with a BardErrorInfo envelope
                        # (live-verified 2026-11-14: 1041, Gemini Activity
                        # off on this account). Report it, don't print ok.
                        msg = _rpc_error_message(text)
                        fail("LIST_CHATS_FAILED",
                             msg or "List-chats RPC returned no data.",
                             {"retry": False})
                    chats = []
                    for pb in payloads:
                        # shape: [null, "<pageToken>", [[cid, title, ...], ...]] — chats at pb[2]
                        if not (isinstance(pb, list) and len(pb) > 2 and isinstance(pb[2], list)):
                            continue
                        for cd in pb[2]:
                            if isinstance(cd, list) and cd and isinstance(cd[0], str) and cd[0].startswith("c_"):
                                cid, title = cd[0], (cd[1] if isinstance(cd[1], str) else "") or ""
                                if not any(x["cid"] == cid for x in chats):
                                    chats.append({"cid": cid, "title": title})
                    print(json.dumps({"ok": True, "chats": chats[:args.limit], "total": len(chats)}))
                finally:
                    await rpc.close()
            except Exception as e:
                fail("LIST_CHATS_FAILED", str(e))
            return

        # ── Standalone: --read-chat ──
        if args.read_chat_id:
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            try:
                # lib read_chat first; on failure fall back to browser-shaped hNvQHb RPC
                try:
                    client = _make_client(sid, ts)
                    await client.init()
                    history = await client.read_chat(args.read_chat_id, limit=args.limit)
                    if history and history.turns:
                        # The library returns turns NEWEST-FIRST; emit conversation
                        # order (oldest-first) so a reader can follow it, and say so.
                        turns = [{"role": t.role, "text": t.text} for t in reversed(history.turns)]
                        print(json.dumps({"ok": True, "chat": {
                            "cid": history.cid, "turns": turns, "total": len(turns),
                            "order": "oldest-first"}}, ensure_ascii=False))
                        return
                    raise RuntimeError("lib read_chat empty — falling back")
                except (SystemExit,):
                    raise
                except Exception:
                    pass
                rpc = await BrowserBatchRPC(sid, ts).init()
                try:
                    text = await rpc.rpc("hNvQHb", [args.read_chat_id, args.limit, None, 1, [1], [4], None, 1])
                    payloads = _extract_rpc_payloads(text, "hNvQHb")
                    pairs = []          # one (user, model) pair per conv turn
                    for pb in payloads:
                        for conv_turn in (pb[0] if pb and isinstance(pb[0], list) else []):
                            if not isinstance(conv_turn, list): continue
                            user_text = ""
                            try: user_text = conv_turn[2][0][0] or ""
                            except Exception: pass
                            model_text = ""
                            try: model_text = conv_turn[3][0][0][1][0] or ""
                            except Exception: pass
                            pair = []
                            if user_text: pair.append({"role": "user", "text": user_text})
                            if model_text: pair.append({"role": "model", "text": model_text[:4000]})
                            if pair: pairs.append(pair)
                    # hNvQHb serves newest-first (same as the library's parser), so
                    # reverse whole TURN pairs — reversing the flattened list would
                    # swap the user/model order inside every turn.
                    turns = [t for pair in reversed(pairs) for t in pair]
                    if turns:
                        print(json.dumps({"ok": True, "chat": {
                            "cid": args.read_chat_id, "turns": turns,
                            "total": len(turns),
                            "order": "oldest-first"}}, ensure_ascii=False))
                    else:
                        fail("CHAT_NOT_FOUND", f"Chat {args.read_chat_id} not found or empty.")
                finally:
                    await rpc.close()
            except Exception as e:
                fail("READ_CHAT_FAILED", str(e))
            return

        # ── Standalone: --delete-chat ──
        if args.delete_chat_id:
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            try:
                client = _make_client(sid, ts)
                await client.init()
                await client.delete_chat(args.delete_chat_id)
                print(json.dumps({"ok": True, "action": "delete-chat", "cid": args.delete_chat_id}))
            except Exception as e:
                fail("DELETE_CHAT_FAILED", str(e))
            return

        # ── Standalone: --fetch-latest ──
        if args.fetch_latest_id:
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            try:
                client = _make_client(sid, ts)
                await client.init()
                out = await client.fetch_latest_chat_response(args.fetch_latest_id)
                if out:
                    data = {"ok": True, "cid": args.fetch_latest_id, "text": out.text}
                    if out.thoughts: data["thoughts"] = out.thoughts
                    imgs = [{"url": i.url, "alt": i.alt or ""} for i in (out.images or [])]
                    if imgs: data["images"] = imgs
                    vids = [{"url": v.url, "title": v.title or ""} for v in (out.videos or [])]
                    if vids: data["videos"] = vids
                    print(json.dumps(data, ensure_ascii=False))
                else:
                    fail("FETCH_LATEST_FAILED", f"No response for {args.fetch_latest_id}")
            except Exception as e:
                fail("FETCH_LATEST_FAILED", str(e))
            return

        # ── Standalone: --deep-research-status <CID> ──
        # There is NO research-task entity to look up: Gemini keeps the task id at
        # the literal "agency-placeholder-task-id" from start to finish and both
        # task-listing RPCs stay empty (documented in gemini_webapi's
        # wait_for_deep_research). The only real signal is whether the report has
        # landed in the conversation, so this takes the CHAT id (the "c" field
        # printed by --deep-research) and reports that.
        if args.deep_research_status_id:
            cid = args.deep_research_status_id
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            try:
                client = _make_client(sid, ts)
                await client.init()
                out = await client.fetch_latest_chat_response(cid)
                if out is None:
                    fail("RESEARCH_STATUS_FAILED", f"No turn found for chat {cid}")
                doc = getattr(out, "deep_research_document", None)
                text = out.text or ""
                # The finished report is the attached document, not the reply
                # text (a short notice, ~91 chars). Write the document when
                # present; a document container with empty content means the
                # research is still running, not done.
                body = (doc.content if doc and getattr(doc, "content", "") else text)
                done = bool(doc and getattr(doc, "content", "")) or len(text) > 400
                res = {"ok": True, "cid": cid,
                       "status": "completed" if done else "pending",
                       "chars": len(body), "has_document": bool(doc)}
                if doc:
                    res["doc_title"] = doc.title
                    res["doc_id"] = doc.id
                    res["sources"] = len(doc.sources or [])
                if done and body:
                    op = Path(args.output) if args.output else Path(
                        f"/tmp/gemini-dr-{datetime.now().strftime('%Y%m%d-%H%M%S')}.md")
                    op.write_text(body, encoding="utf-8")
                    res["f"] = str(op)
                print(json.dumps(res, ensure_ascii=False))
            except (SystemExit,):
                raise
            except Exception as e:
                fail("RESEARCH_STATUS_FAILED", str(e))
            return

        # ── Resolve URL / Gem ID ──
        standalone = args.list_models or args.list_gems
        if standalone and not args.url:
            args.url = "setup"

        # If no Gem URL given but positional words exist, they are the prompt, not a URL.
        # (parse_intermixed_args dumps all positionals into args.url first.)
        if not args.gem_id and args.url and args.prompt:
            pass  # url + separate prompt words — keep as-is
        elif args.gem_id and args.url and not args.prompt_flag:
            # -g given: the Gem is already chosen, so positionals dumped
            # into args.url are prompt text — always merge them. The old
            # "lone id-like token is a stray Gem arg" exception silently
            # dropped single-word prompts (`-g <id> hello` -> NO_PROMPT,
            # deep test 2026-12-22).
            args.prompt = args.url.split() + list(args.prompt)
            args.url = None
        elif (args.deep_research or args.resume_session or args.image_gen) \
                and args.url and not args.prompt_flag \
                and not args.url.startswith(("http://", "https://")) \
                and (args.resume_session or not args.prompt):
            # Standalone modes need no Gem: a lone positional is the topic /
            # follow-up, not a Gem id (`--deep-research topic` -> NO_PROMPT
            # before, deep test 2026-12-22). --resume never takes a Gem, so
            # merge all positional words there.
            args.prompt = args.url.split() + list(args.prompt)
            args.url = None
        elif not args.gem_id and args.url and not args.prompt_flag \
                and not (args.url.startswith(("http://", "https://"))
                         or re.fullmatch(r"[A-Za-z0-9_-]{5,20}", args.url or "")):
            # multi-word or sentence-like positional = prompt text
            args.prompt = args.url.split() + list(args.prompt)
            args.url = None

        if args.gem_id:
            gem_id = args.gem_id
        elif args.list_models or args.list_gems or args.list_chats:
            gem_id = "dummy"
        elif args.url:
            try: gem_id = extract_gem_id(args.url)
            except ValueError as e: fail("BAD_URL", str(e))
        else:
            gem_id = None  # direct chat, no Gem required

        # ── Build prompt ──
        media_kind = None
        if args.video_prompt:
            prompt = args.video_prompt; media_kind = "video"
        elif args.music_prompt:
            prompt = args.music_prompt; media_kind = "music"
        elif args.image_prompt:
            prompt = f"Generate an image: {args.image_prompt}"
            args.image_gen = True
        elif args.prompt_flag:
            prompt = args.prompt_flag
            stdin_content = _read_stdin_if_piped()
            if stdin_content:
                prompt = f"{prompt}\n\n{stdin_content}"
        elif args.prompt:
            prompt = " ".join(args.prompt)
        elif args.list_models or args.list_gems or args.gem_info:
            prompt = ""
        elif not sys.stdin.isatty():
            prompt = _read_stdin_if_piped()
            if not prompt: fail("NO_PROMPT", "No prompt provided.")
        elif args.image_gen:
            prompt = "Generate an image."
        else:
            fail("NO_PROMPT", "No prompt. Use positional, -p, or stdin.")

        if args.brief and prompt and not prompt.lower().startswith("be concise"):
            prompt = "Be concise. " + prompt

        # Missing upload files fail before auth/network (deep test 2026-12-22:
        # a typo'd -f path used to surface as AUTH_EXPIRED).
        for _img in args.images:
            if not Path(_img).exists(): fail("FILE_NOT_FOUND", f"Image not found: {_img}")
        for _f in args.files:
            if not Path(_f).exists(): fail("FILE_NOT_FOUND", f"File not found: {_f}")

        # ── Handle --gem-info ──
        if args.gem_info:
            if not gem_id:
                fail("GEM_REQUIRED", "A Gem URL, ID, or -g <id> is required for --gem-info.")
            sid, ts = resolve_auth(preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"))
            found = None
            try:
                client = _make_client(sid, ts)
                await client.init()
                await client.fetch_gems()
                g = client.gems.get(gem_id)
                if g:
                    found = {"id": gem_id, "name": g.name, "description": g.description or "",
                             "type": "system" if g.predefined else "user"}
            except Exception:
                found = None
            if found is None:
                try:
                    for g in await _fetch_gems_rpc(sid, ts):
                        if g["id"] == gem_id:
                            found = g
                            break
                except Exception:
                    found = None
            if found:
                print(json.dumps({"ok": True, "gem": found}, ensure_ascii=False))
            else:
                print(json.dumps({"ok": True, "gem": {"id": gem_id, "name": "",
                    "description": "", "type": "external",
                    "note": "Shared Gem — not in library"}}))
            return

        # ── Auth ──
        sid, ts = resolve_auth(
            preferred_browser=args.browser or os.getenv("GEMINI_BROWSER"),
            allow_login=args.login)

        # ── Init client ──
        try:
            self.client = _make_client(sid, ts)
            await self.client.init()
        except Exception as e:
            fail("INIT_FAILED", str(e))

        # ── Discovery ──
        if args.list_models:
            try:
                models = self.client.list_models()
                print(json.dumps({"ok": True, "models": [str(m) for m in models]}))
            except Exception as e: fail("LIST_FAILED", str(e))
            return

        if args.list_gems:
            gems = []
            try:
                await self.client.fetch_gems()
                gems = [{"id": gid, "name": g.name, "description": g.description or "",
                         "type": "system" if g.predefined else "user"}
                        for gid, g in self.client.gems.items()]
            except Exception as lib_err:
                # The lib path gates on _check_account_status(), which a stale-but-
                # chat-valid credential fails; LIST_BOTS needs a live jar only.
                try:
                    gems = await _fetch_gems_rpc(sid, ts)
                except Exception as rpc_err:
                    fail("LIST_FAILED", "{} | browser RPC: {}".format(lib_err, rpc_err))
            if args.limit:
                gems = gems[:args.limit]
            print(json.dumps({"ok": True, "gems": gems, "n": len(gems)}, ensure_ascii=False))
            return

        # ── Model ──
        model = None
        extended_thinking = False
        if args.model or args.thinking:
            model, extended_thinking = resolve_model(self.client, args.model, args.thinking)

        # ── Gem name ──
        # Also decides fail-fast behaviour: an id that is neither in the library nor
        # a recognisable Gem id makes the server accept the request and then never
        # answer, which used to burn the whole timeout with no explanation.
        gem_name = ""
        gem_unresolved = False
        if gem_id and gem_id != "dummy":
            try:
                await self.client.fetch_gems()
                g = self.client.gems.get(gem_id)
                if g: gem_name = g.name
            except Exception:
                if not gem_name:
                    try:
                        for _g in await _fetch_gems_rpc(sid, ts):
                            if _g["id"] == gem_id:
                                gem_name = _g["name"] or ""
                                break
                    except Exception:
                        pass
            if not gem_name and not re.fullmatch(r"[A-Za-z0-9_-]{5,40}", gem_id or ""):
                fail("GEM_NOT_FOUND", f"'{gem_id}' is not a valid Gem id or URL.")
            gem_unresolved = not gem_name

        if not self.raw_mode:
            model_label = friendly_model_label(model)
            parts = []
            if gem_name:
                parts.append(f"gem={gem_name}")
            elif gem_id and gem_id != "dummy":
                parts.append(f"gem={gem_id}")
            parts.append(f"model={model_label}")
            if args.deep_research: parts.append("deep-research")
            if args.image_gen: parts.append("img-gen")
            if media_kind: parts.append(media_kind)
            if args.conversation: parts.append("multi-turn")
            self.log(", ".join(parts))

        # ── Conversation ──
        conv_state = None; chat_metadata = None
        if args.resume_session:
            conv_state = {"cid": args.resume_session, "metadata": [args.resume_session, ""],
                          "turns": 0, "created": datetime.now(timezone.utc).isoformat()}
            chat_metadata = conv_state["metadata"]
            self.log(f"Resuming session {args.resume_session}")
        elif args.conversation:
            if not args.new_conv:
                conv_state = load_conv(args.conversation)
                if conv_state: chat_metadata = conv_state.get("metadata")
            if conv_state is None:
                conv_state = {"cid": None, "metadata": None, "turns": 0,
                              "created": datetime.now(timezone.utc).isoformat()}

        # ── Image gen force flash ──
        # (enum, not the old "gemini-3-flash" string: that name is no
        # longer registered — the library maps the enum onto the account's
        # equivalent model. If the enum is unavailable, leave the model
        # unset and let the server use its default.)
        if args.image_gen and not model:
            try:
                model = GeminiModel.BASIC_FLASH
            except AttributeError:
                pass

        # ── Files ──
        all_files = []
        for img in args.images:
            if not Path(img).exists(): fail("FILE_NOT_FOUND", f"Image not found: {img}")
            all_files.append(str(Path(img)))
        for f in args.files:
            if not Path(f).exists(): fail("FILE_NOT_FOUND", f"File not found: {f}")
            all_files.append(str(Path(f)))

        model_label = friendly_model_label(model)

        # ── Deep research timeout ──
        actual_timeout = args.timeout
        if args.deep_research and not args.timeout_explicit:
            actual_timeout = 600
            self.log(f"Deep research: timeout auto-extended to {actual_timeout}s")
        # Video renders take minutes; music a couple of minutes.
        if media_kind == "video" and not args.timeout_explicit:
            actual_timeout = 600
            self.log(f"Video generation: timeout auto-extended to {actual_timeout}s")
        elif media_kind == "music" and not args.timeout_explicit:
            actual_timeout = 300
            self.log(f"Music generation: timeout auto-extended to {actual_timeout}s")

        # An id that resolves to no library Gem is either a shared Gem or a typo —
        # for a typo the server accepts the request and simply never answers, so cap
        # the wait instead of burning the full timeout with no explanation.
        # Direct (gem-less) chat gets the same bound: a request the server
        # never answers should fail fast with a clear message, not burn the
        # full timeout across retries.
        direct_chat = not gem_id
        # Cap only the DEFAULT timeout: an explicit -t is the user saying
        # "wait longer" (live 2026-12-22: -t 180 was silently capped to 60,
        # so --resume/-m pro/--brief timed out on slow-but-answering server).
        if (gem_unresolved or direct_chat) and not args.deep_research and not media_kind and not getattr(args, "timeout_explicit", False):
            actual_timeout = 60
            if gem_unresolved:
                self.log("Gem id not found in your library (shared Gem?): probing with a 60s cap — raise with -t")
            else:
                self.log("Direct chat (no Gem): probing with a 60s cap — raise with -t")

        # ── Video / music generation ──
        # Own pipeline (prime → media turn → poll), not the generic
        # generate loop: the media turn returns fast with a pending chip
        # and the finished file only lands on the conversation afterwards.
        if media_kind:
            self.log(f"Generating {media_kind}...")
            try:
                media_obj, media_cid, media_text = await _generate_media(
                    self.client, prompt, media_kind,
                    aspect=_ASPECT_PORTRAIT if args.aspect == "portrait" else _ASPECT_LANDSCAPE,
                    timeout=actual_timeout)
            except MediaStopped as ms:
                _extra = {"retry": False}
                if getattr(ms, "cid", None): _extra["cid"] = ms.cid
                fail("MEDIA_TIMEOUT" if getattr(ms, "kind", None) == "timeout"
                     else "MEDIA_QUOTA" if _looks_like_quota(str(ms)) else "MEDIA_FAILED",
                     str(ms), _extra)
            except asyncio.TimeoutError:
                fail("TIMEOUT", f"Media generation timed out after {actual_timeout}s.",
                     {"timeout_s": actual_timeout, "retry": False})
            except Exception as e:
                fail("MEDIA_FAILED", f"{type(e).__name__}: {e}", {"retry": False})
            url = getattr(media_obj, "url", None)
            # Save: library first (handles 206 polling), urllib + SID/TS
            # cookies as fallback, else report the download URL.
            save_dir = Path(args.save_videos if media_kind == "video" and args.save_videos else
                            args.save_media if media_kind == "music" and args.save_media else
                            ("./videos" if media_kind == "video" else "./music"))
            save_dir.mkdir(parents=True, exist_ok=True)
            saved = []
            try:
                res = await media_obj.save(path=str(save_dir))
                if isinstance(res, dict):
                    saved = [v for v in res.values() if v and Path(v).exists()]
                elif isinstance(res, str) and Path(res).exists():
                    saved = [res]
            except Exception as save_err:
                self.log(f"Library save failed ({save_err}); trying direct download")
            if not saved and url:
                import urllib.request as _ur
                dl_headers = _download_headers(sid, ts)
                try:
                    fp = save_dir / f"gemini_{media_kind}_{datetime.now().strftime('%Y%m%d-%H%M%S')}.mp4"
                    req = _ur.Request(url, headers=dl_headers)
                    with _ur.urlopen(req, timeout=120) as resp:
                        fp.write_bytes(resp.read())
                    saved = [str(fp)]
                except Exception as dl_err:
                    self.log(f"Direct download failed: {dl_err}")
            # Summary file + pointer (same contract as the text path).
            ext = ".json" if args.json_out else ".md"
            out_path = Path(args.output) if args.output else \
                       Path(f"/tmp/gemini-{datetime.now().strftime('%Y%m%d-%H%M%S')}{ext}")
            if args.json_out:
                payload = {"ok": True, "kind": media_kind, "cid": media_cid,
                           "prompt": prompt, "download_url": url, "files": saved,
                           "model_text": media_text or ""}
                out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                lines = [f"# {media_kind.title()} generation", "", f"Prompt: {prompt}", "",
                         f"Conversation: {media_cid}", f"Download URL: {url or '(none)'}", ""]
                if saved:
                    lines.append("Saved files:")
                    lines += [f"- {f}" for f in saved]
                if media_text:
                    lines += ["", "Model text:", "", media_text]
                out_path.write_text("\n".join(lines), encoding="utf-8")
            ptr = {"ok": True, "kind": media_kind, "f": self._short(out_path),
                   "s": out_path.stat().st_size, "cid": media_cid,
                   "download_url": url, "files": saved}
            print(json.dumps(ptr))
            return

        # ── Generate with retry ──
        # An unresolvable Gem id never becomes resolvable on retry, so retrying it
        # just multiplies the wait; one capped attempt gives a fast, clear failure.
        # Same for direct chat: a never-answering request does not improve on retry.
        max_attempts = 1 if (args.no_retry or gem_unresolved or direct_chat) else 3
        for attempt in range(max_attempts):
            if attempt > 0: self.log(f"Retry {attempt+1}/{max_attempts}...")
            dr_report = None  # deep-research report text (document, not reply notice)
            try:
                if args.deep_research:
                    self.log("Creating research plan...")
                    # gemini_webapi's DR entry points have no on_status hook (progress
                    # is not reported at all while a task runs); passing it blindly
                    # raised TypeError and silently demoted every DR run to a plain
                    # generate_content call. Probe the signature instead.
                    _dr_status = (lambda s: (self.log(f"  [{getattr(s, 'state', '') or '...'}]")
                                             if not self.raw_mode and s else None))
                    try:
                        # Try high-level deep_research first (handles plan+start+wait internally)
                        self.log("Starting deep research...")
                        _dr_kwargs = {"poll_interval": 15.0, "timeout": actual_timeout}
                        if _supports(self.client.deep_research, "on_status"):
                            _dr_kwargs["on_status"] = _dr_status
                        result = await asyncio.wait_for(
                            self.client.deep_research(prompt, **_dr_kwargs),
                            timeout=actual_timeout)
                        response = result.final_output
                        dr_report = _dr_report_text(result)
                    except Exception as plan_err:
                        plan_msg = str(plan_err)
                        if "not eligible" in plan_msg.lower() or "rejected" in plan_msg.lower():
                            fail("DEEP_RESEARCH_REJECTED",
                                 f"Account not eligible for deep research. {plan_msg}",
                                 {"retry": False})
                        # Fallback: manual plan-based flow
                        self.log(f"High-level DR failed, trying manual plan: {plan_msg}")
                        try:
                            # Plan creation is flaky on a degraded session
                            # (live 2026-11-14: empty/refusal ~3/5 attempts,
                            # success the other times) — retry it, not the
                            # whole ladder.
                            plan = None
                            last_plan_err = None
                            for pi in range(3):
                                try:
                                    plan = await asyncio.wait_for(
                                        self.client.create_deep_research_plan(prompt, model=model), timeout=120)
                                    break
                                except Exception as pe:
                                    last_plan_err = pe
                                    self.log(f"Plan attempt {pi + 1}/3 failed: {pe}")
                                    if pi < 2:
                                        await asyncio.sleep(15)
                            if plan is None:
                                raise last_plan_err
                            self.log(f"Plan: {plan.title or 'Research'} — starting...")
                            await asyncio.wait_for(
                                self.client.start_deep_research(
                                    plan, confirm_prompt="Proceed with this plan without modifications."),
                                timeout=120)
                            self.log("Research in progress...")
                            _wfw_kwargs = {"poll_interval": 15.0, "timeout": actual_timeout}
                            if _supports(self.client.wait_for_deep_research, "on_status"):
                                _wfw_kwargs["on_status"] = _dr_status
                            result = await asyncio.wait_for(
                                self.client.wait_for_deep_research(plan, **_wfw_kwargs),
                                timeout=actual_timeout)
                            response = result.final_output
                            dr_report = _dr_report_text(result)
                        except Exception as manual_err:
                            # Last resort: generate_content with deep_research=True
                            self.log(f"Manual plan failed, trying direct mode: {manual_err}")
                            kwargs = {"prompt": prompt, "deep_research": True}
                            if model: kwargs["model"] = model
                            if extended_thinking and _supports(self.client.generate_content, "extended_thinking"):
                                kwargs["extended_thinking"] = True
                            response = await asyncio.wait_for(
                                self.client.generate_content(**kwargs), timeout=actual_timeout)
                            dr_report = _dr_report_text(response)
                            if _dr_is_stub(dr_report):
                                fail("DR_FAILED",
                                     "Deep research plan creation failed and the fallback "
                                     "returned no report. The account/session may not "
                                     "support deep research on this build.",
                                     {"retry": False})
                else:
                    kwargs = {"prompt": prompt}
                    if all_files: kwargs["files"] = all_files
                    if chat_metadata: kwargs["chat"] = ChatRef(chat_metadata)
                    if model: kwargs["model"] = model
                    if extended_thinking and _supports(self.client.generate_content, "extended_thinking"):
                        kwargs["extended_thinking"] = True
                    if gem_id and gem_id != "dummy":
                        kwargs["gem"] = gem_id
                    if args.temporary:
                        kwargs["temporary"] = True
                    if args.stream:
                        # Streaming mode — print only new tokens as they arrive
                        full_text = []
                        if not self.raw_mode:
                            sys.stderr.write("[streaming] ")
                            sys.stderr.flush()
                        async for chunk in self.client.generate_content_stream(**kwargs):
                            if hasattr(chunk, 'text') and chunk.text:
                                text = chunk.text
                                # Chunks are cumulative — only print new portion
                                if full_text:
                                    prev = full_text[-1]
                                    if text.startswith(prev) and len(text) > len(prev):
                                        new = text[len(prev):]
                                        full_text.append(text)
                                        if not self.raw_mode:
                                            sys.stderr.write(new)
                                            sys.stderr.flush()
                                else:
                                    full_text.append(text)
                                    if not self.raw_mode:
                                        sys.stderr.write(text)
                                        sys.stderr.flush()
                        if not self.raw_mode:
                            sys.stderr.write("\n")
                        # Use the last (most complete) chunk as response text
                        final_text = full_text[-1] if full_text else ""
                        class StreamResponse:
                            def __init__(self, text):
                                self.text = text
                                self.images = []
                                self.videos = []
                                self.media = []
                                self.thoughts = None
                                self.metadata = None
                        response = StreamResponse(final_text)
                    else:
                        response = await asyncio.wait_for(
                            self.client.generate_content(**kwargs), timeout=actual_timeout)
            except asyncio.TimeoutError:
                if attempt == max_attempts - 1:
                    # Playwright fallback
                    if gem_id and gem_id != "dummy" and not os.environ.get("GEMCLI_NO_PW"):
                        self.log("API timed out, trying browser fallback (gem-pw)...")
                        pwj = self._pw_fallback(gem_id, prompt, args.output)
                        if pwj:
                            self.log(f"Browser fallback OK: {pwj.get('s',0)} chars")
                            print(json.dumps(pwj)); return
                    if gem_unresolved:
                        _hint = (" Gem id was not found in your library — the id may be wrong, or "
                                 "it is a shared Gem you cannot access.")
                    elif not gem_id:
                        _hint = (" Direct chat got no answer — retry, raise the timeout "
                                 "with -t, or try the same prompt through a Gem.")
                    else:
                        _hint = ""
                    fail("TIMEOUT", f"Timed out after {actual_timeout}s.{_hint}",
                         {"timeout_s": actual_timeout, "retry": False})
                continue
            except Exception as e:
                err_msg = str(e); kind = error_kind(err_msg)
                if kind == "AUTH_EXPIRED":
                    if attempt == max_attempts - 1:
                        fail("AUTH_EXPIRED", err_msg,
                             {"auth_src": _LAST_AUTH_SRC, "retry": False})
                    self.log(f"Auth expired (src={_LAST_AUTH_SRC}), trying next distinct source...")
                    new_sid, new_ts = _next_auth(sid, args.browser or os.getenv("GEMINI_BROWSER"))
                    # Never retry with the identical pair that just failed: that is a
                    # guaranteed second failure dressed up as recovery. Take the next
                    # DISTINCT credential, or stop with an actionable message.
                    if new_sid:
                        sid, ts = new_sid, new_ts
                        self.client = _make_client(sid, ts)
                        await self.client.init()
                        # Converge the cache onto the credential that actually works, so
                        # later runs skip the walk instead of starting from a dead source.
                        try: _save_auth_cache(sid, ts)
                        except Exception: pass
                        continue
                    fail("AUTH_EXPIRED",
                         "session is dead and no other source holds a distinct credential. "
                         "Sign in at gemini.google.com in a local browser, then retry. "
                         f"(last source used: {_LAST_AUTH_SRC})",
                         {"auth_src": _LAST_AUTH_SRC, "recovered": False, "retry": False})
                if kind == "RATE_LIMIT":
                    wait = 30 if attempt == 0 else 60
                    if attempt == max_attempts - 1:
                        fail("RATE_LIMIT", err_msg, {"retry_after_s": wait, "retry": True})
                    self.log(f"Rate limited, waiting {wait}s...")
                    await asyncio.sleep(wait); continue
                if attempt == max_attempts - 1:
                    if gem_id and gem_id != "dummy" and not os.environ.get("GEMCLI_NO_PW"):
                        self.log("API failed, trying browser fallback (gem-pw)...")
                        pwj = self._pw_fallback(gem_id, prompt, args.output)
                        if pwj:
                            self.log(f"Browser fallback OK: {pwj.get('s',0)} chars")
                            print(json.dumps(pwj)); return
                    fail(kind, err_msg)
                continue

            # Success
            text = response.text
            if args.deep_research:
                # The report is the attached document, not the reply notice.
                if dr_report:
                    text = dr_report
                # The high-level/manual paths had no stub guard: a run that
                # finishes with only the notice and no document must fail
                # DR_FAILED, not report ok:true with a ~91-byte stub.
                if _dr_is_stub(text):
                    fail("DR_FAILED",
                         "Deep research finished but produced no report (the reply "
                         "was only a short notice and no document was attached). "
                         "The account/session may not support deep research on "
                         "this build.",
                         {"retry": False})
            new_meta = list(response.metadata) if response.metadata else None

            # Images / Videos / Media / Thoughts
            images_out, videos_out, media_out = [], [], []
            _img_objs = []
            thoughts_text = None
            try:
                for img in response.images:
                    images_out.append({"url": img.url, "alt": img.alt or ""})
                    _img_objs.append(img)
            except Exception: pass
            try:
                for v in response.videos:
                    videos_out.append({"url": v.url, "title": getattr(v, 'title', '') or ""})
            except Exception: pass
            try:
                for m in response.media:
                    media_out.append({"url": m.url, "title": getattr(m, 'title', '') or ""})
            except Exception: pass
            try:
                thoughts_text = response.thoughts
            except Exception: pass
            # include thoughts for thinking models even if --show-thoughts not set (stored in json)
            has_thoughts = bool(thoughts_text)

            # Save generated images to disk. Use the library's save():
            # lh3 preview URLs 403 on plain download (live 2026-12-22);
            # GeneratedImage.save resolves the full-size URL via RPC
            # through the authenticated client session.
            if args.save_images and _img_objs:
                sd = Path(args.save_images)
                sd.mkdir(parents=True, exist_ok=True)
                saved = []
                for i, img in enumerate(_img_objs):
                    try:
                        fp = await img.save(path=str(sd),
                                            filename=f"gemini_img_{i}.png",
                                            verbose=False)
                        saved.append(str(fp))
                    except Exception as dl_err:
                        self.log(f"Image {i} download failed: {dl_err}")
                if saved:
                    self.log(f"Saved {len(saved)} image(s) to {sd}")
                else:
                    self.log("Image save failed for all images (URL in output file)")

            # Save generated videos to disk
            if args.save_videos:
                if videos_out:
                    import urllib.request as _ur
                    sd = Path(args.save_videos)
                    sd.mkdir(parents=True, exist_ok=True)
                    saved = []
                    dl_headers = _download_headers(sid, ts)
                    for i, v in enumerate(videos_out):
                        try:
                            fp = sd / f"gemini_video_{i}.mp4"
                            req = _ur.Request(v["url"], headers=dl_headers)
                            with _ur.urlopen(req, timeout=60) as resp:
                                data = resp.read()
                                # handle 206 polling placeholder (webapi GeneratedVideo retries)
                                if len(data) < 100 and b"206" in data[:10]:
                                    self.log(f"Video {i} still generating (206), skipping")
                                    continue
                                fp.write_bytes(data)
                            saved.append(str(fp))
                        except Exception as dl_err:
                            self.log(f"Video {i} download failed: {dl_err}")
                    if saved:
                        self.log(f"Saved {len(saved)} video(s) to {sd}")
                else:
                    self.log("No videos in response — Veo quota may be limited (3/day Pro, 5/day Ultra) or prompt didn't trigger video. Try --img for images.")

            # Save generated media (audio/video) to disk
            if args.save_media:
                if media_out:
                    import urllib.request as _ur
                    sd = Path(args.save_media)
                    sd.mkdir(parents=True, exist_ok=True)
                    saved = []
                    dl_headers = _download_headers(sid, ts)
                    for i, m in enumerate(media_out):
                        try:
                            fp = sd / f"gemini_media_{i}.mp4"
                            req = _ur.Request(m["url"], headers=dl_headers)
                            with _ur.urlopen(req, timeout=60) as resp:
                                fp.write_bytes(resp.read())
                            saved.append(str(fp))
                        except Exception as dl_err:
                            self.log(f"Media {i} download failed: {dl_err}")
                    if saved:
                        self.log(f"Saved {len(saved)} media file(s) to {sd}")
                else:
                    self.log("No media in response — try --save-videos for Veo or --save-images for Imagen.")

            # Update conversation (skip if temporary)
            if args.temporary:
                self.log("Temporary chat — not saving to history")
            elif args.conversation and new_meta:
                conv_state["cid"] = new_meta[0]
                conv_state["metadata"] = new_meta
                conv_state["turns"] += 1
                save_conv(args.conversation, conv_state)

            # Output file
            ext = ".json" if args.json_out else ".md"
            out_path = Path(args.output) if args.output else \
                       Path(f"/tmp/gemini-{datetime.now().strftime('%Y%m%d-%H%M%S')}{ext}")

            if args.json_out:
                payload = {"ok": True, "text": text, "model": model_label}
                if images_out: payload["images"] = images_out
                if videos_out: payload["videos"] = videos_out
                if media_out: payload["media"] = media_out
                if has_thoughts: payload["thoughts"] = thoughts_text
                else:
                    if args.show_thoughts:
                        self.log("No thoughts returned — model may not provide thinking traces for this prompt/tier (deep research often does).")
                if args.temporary: payload["temporary"] = True
                if conv_state: payload["conversation"] = conv_state
                out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                out_text = text
                if has_thoughts and args.show_thoughts:
                    out_text += "\n\n## Thoughts\n\n" + thoughts_text
                elif args.show_thoughts and not has_thoughts:
                    self.log("No thoughts returned — model may not provide thinking traces for this prompt/tier (deep research often does).")
                if images_out:
                    out_text += "\n\n## Images\n\n"
                    for i, img in enumerate(images_out):
                        out_text += f"{i+1}. ![{img['alt']}]({img['url']})\n"
                if videos_out:
                    out_text += "\n\n## Videos\n\n"
                    for i, v in enumerate(videos_out):
                        out_text += f"{i+1}. [Video {v['title']}]({v['url']})\n"
                if media_out:
                    out_text += "\n\n## Media\n\n"
                    for i, m in enumerate(media_out):
                        out_text += f"{i+1}. [Media]({m['url']})\n"
                out_path.write_text(out_text, encoding="utf-8")

            # Extract Canvas artifact if requested
            if args.extract_canvas:
                try:
                    canvas_blocks = [cb for cb in self.parse_code_blocks(text) if cb["lang"] in ("html","xml","svg","canvas")]
                    # fallback: if text contains <!DOCTYPE or <html, dump whole text
                    canvas_content = None
                    if canvas_blocks:
                        canvas_content = canvas_blocks[0]["code"]
                    elif "<html" in text.lower() or "<!doctype" in text.lower():
                        canvas_content = text
                    if canvas_content:
                        Path(args.extract_canvas).write_text(canvas_content, encoding="utf-8")
                        self.log(f"Canvas artifact saved to {args.extract_canvas}")
                    else:
                        self.log("No Canvas/HTML block found for --extract-canvas")
                except Exception as ce:
                    self.log(f"Canvas extract failed: {ce}")

            code_blocks = self.parse_code_blocks(text)

            if args.extract_code:
                n = args.extract_code
                if n < 1 or n > len(code_blocks):
                    fail("BAD_CODE_INDEX", f"Block {n} not found ({len(code_blocks)} blocks).")
                cb = code_blocks[n - 1]
                if args.output:
                    Path(args.output).write_text(cb["code"], encoding="utf-8")
                    print(json.dumps({"ok": True, "action": "extract-code", "n": n,
                                      "lang": cb["lang"], "f": args.output}))
                else:
                    print(cb["code"])
                return

            self.pointer(out_path, conv_state if args.conversation and not args.temporary else None,
                         images_out, videos_out, media_out, len(code_blocks), has_thoughts,
                         model_label, gem_name, args.deep_research, args.temporary,
                         cid=new_meta[0] if new_meta else None)
            return

# ── Entry point ──────────────────────────────────────────────

def main():
    asyncio.run(GeminiCLI().run())

if __name__ == "__main__":
    main()
