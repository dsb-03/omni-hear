"""Generic addon hook (omnihear >= 1.14.0).

An addon is a top-level package named ``omnihear_addon_<name>`` importable
from sys.path (the .deb wrapper puts /opt/omnihear on PYTHONPATH). Its module
must define:

    API_VERSION: int            # must equal ADDON_API_VERSION
    NAME: str
    ROUTE_PREFIX: str           # e.g. "/api/meetings"
    handle(handler, method, url) -> None
    page_parts() -> dict        # {"nav": str, "screens": str, "script": str}
    on_startup(ctx: Context) -> None

A broken, incomplete or mismatched addon is skipped with a log line; omnihear
keeps running. Stdlib only. Self-check: python3 -m omnihear.addons
"""
import importlib
import pkgutil
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

ADDON_API_VERSION = 1
PREFIX = "omnihear_addon_"
REQUIRED = ("API_VERSION", "NAME", "ROUTE_PREFIX", "handle", "page_parts",
            "on_startup")

_loaded: list = []


def log(msg: str) -> None:
    print(f"omnihear: {msg}", file=sys.stderr, flush=True)


@dataclass(frozen=True)
class Context:
    """What an addon gets at startup."""
    db_path: Path
    data_dir: Path
    config_dir: Path
    venv_python: str
    port: int
    cfg: dict
    language_names: dict

    def log(self, msg: str) -> None:
        log(msg)


def load(paths=None) -> list:
    """Import every compatible addon on sys.path (or `paths`); remember them."""
    found, seen = [], set()
    for info in pkgutil.iter_modules(paths):
        name = info.name
        if not info.ispkg or not name.startswith(PREFIX) or name in seen:
            continue
        seen.add(name)
        try:
            mod = importlib.import_module(name)
        except Exception as e:
            log(f"addon {name} skipped: import failed ({e})")
            continue
        missing = [a for a in REQUIRED if not hasattr(mod, a)]
        if missing:
            log(f"addon {name} skipped: missing {', '.join(missing)}")
            continue
        if mod.API_VERSION != ADDON_API_VERSION:
            log(f"addon {name} skipped: it needs addon API {mod.API_VERSION}, "
                f"this omnihear provides {ADDON_API_VERSION}")
            continue
        found.append(mod)
    _loaded[:] = found
    return list(found)


def start(ctx: Context) -> None:
    for mod in list(_loaded):
        try:
            mod.on_startup(ctx)
        except Exception as e:
            log(f"addon {mod.NAME} disabled: startup failed ({e})")
            _loaded.remove(mod)


def route_for(path: str):
    for mod in _loaded:
        prefix = mod.ROUTE_PREFIX
        if path == prefix or path.startswith(prefix + "/"):
            return mod
    return None


def post_allowed(headers, port: int) -> bool:
    """Refuse cross-site POSTs: a page on another site cannot send a JSON
    content type (or its own Origin) to this server without a CORS preflight,
    which is never answered."""
    ctype = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
    origin = headers.get("Origin")
    return ctype == "application/json" and origin in (
        None, f"http://127.0.0.1:{port}", f"http://localhost:{port}")


def host_allowed(headers, port: int) -> bool:
    """Refuse DNS-rebinding: only the loopback names (with or without the
    port) may be the Host."""
    host = (headers.get("Host") or "").lower()
    return host in {h for n in ("127.0.0.1", "localhost", "[::1]")
                    for h in (n, f"{n}:{port}")}


def dispatch(handler, method: str, port: int) -> bool:
    """Serve the request if an addon owns its path. True if it was handled."""
    url = urlparse(handler.path)
    mod = route_for(url.path)
    if mod is None:
        return False
    if not host_allowed(handler.headers, port):
        handler._send(403, {"error": "forbidden"})
        return True
    if method == "POST" and not post_allowed(handler.headers, port):
        handler._send(403, {"error": "forbidden"})
        return True
    try:
        mod.handle(handler, method, url)
    except Exception as e:
        log(f"addon {mod.NAME}: {method} {url.path} failed ({e})")
        try:
            handler._send(500, {"error": str(e)})
        except Exception:
            pass
    return True


def page_parts() -> dict:
    out = {"nav": "", "screens": "", "script": ""}
    for mod in _loaded:
        try:
            parts = mod.page_parts()
        except Exception as e:
            log(f"addon {mod.NAME}: page_parts failed ({e})")
            continue
        for key in out:
            out[key] += parts.get(key, "")
    return out


def _selftest() -> None:
    import tempfile
    import textwrap
    with tempfile.TemporaryDirectory() as tmp:
        def pkg(name, body):
            d = Path(tmp) / name
            d.mkdir()
            (d / "__init__.py").write_text(textwrap.dedent(body))
        common = textwrap.dedent('''
            NAME = "{n}"
            ROUTE_PREFIX = "/api/{n}"
            def handle(h, m, u): h.calls.append((m, u.path))
            def page_parts(): return {{"nav": "<a>{n}</a>"}}
            def on_startup(ctx): pass
        ''')
        pkg("omnihear_addon_demo", "API_VERSION = 1\n" + common.format(n="demo"))
        pkg("omnihear_addon_old", "API_VERSION = 0\n" + common.format(n="old"))
        pkg("omnihear_addon_broken", "raise RuntimeError('boom')\n")
        pkg("omnihear_addon_partial", "API_VERSION = 1\nNAME = 'partial'\n")
        pkg("not_an_addon", "API_VERSION = 1\n" + common.format(n="x"))
        sys.path.insert(0, tmp)
        try:
            mods = load([tmp])
        finally:
            sys.path.remove(tmp)
    assert [m.NAME for m in mods] == ["demo"], [m.NAME for m in mods]
    assert route_for("/api/demo") is mods[0]
    assert route_for("/api/demo/1/start") is mods[0]
    assert route_for("/api/demox") is None
    assert page_parts() == {"nav": "<a>demo</a>", "screens": "", "script": ""}
    ok = {"Content-Type": "application/json", "Host": "127.0.0.1:4738"}
    assert post_allowed(ok, 4738)
    assert post_allowed({**ok, "Origin": "http://127.0.0.1:4738"}, 4738)
    assert post_allowed({**ok, "Origin": "http://localhost:4738"}, 4738)
    assert not post_allowed({**ok, "Origin": "https://evil.example"}, 4738)
    assert not post_allowed({"Content-Type": "text/plain"}, 4738)
    assert not post_allowed({}, 4738)

    class H:
        def __init__(self, path, headers):
            self.path, self.headers, self.calls, self.sent = path, headers, [], []

        def _send(self, code, body, *a, **k):
            self.sent.append(code)

    h = H("/api/demo/x?y=1", ok)
    assert dispatch(h, "POST", 4738) and h.calls == [("POST", "/api/demo/x")]
    h = H("/api/demo/x", {"Content-Type": "text/plain"})
    assert dispatch(h, "POST", 4738) and h.sent == [403] and not h.calls
    h = H("/api/demo", {"Host": "localhost"})
    assert dispatch(h, "GET", 4738) and h.calls == [("GET", "/api/demo")]
    for bad in ("evil.example", "evil.example:4738", "127.0.0.1:1", ""):
        h = H("/api/demo", {"Host": bad})
        assert dispatch(h, "GET", 4738) and h.sent == [403] and not h.calls
    h = H("/api/demo", {"Host": "[::1]:4738", "Content-Type": "application/json"})
    assert dispatch(h, "POST", 4738) and h.calls
    assert not dispatch(H("/api/history", ok), "GET", 4738)
    print("addons selftest: ok")


if __name__ == "__main__":
    _selftest()
