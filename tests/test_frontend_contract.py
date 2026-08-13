"""The contract between app.js and index.html, pinned server-side.

The panel has now shipped two total-outage bugs with the same shape: JavaScript
referencing DOM that did not exist, throwing during boot, and leaving a rendered
panel that never opened its WebSocket. Both were invisible to stubbed harnesses
because the stubs returned a fake element for every id — a browser returns null.

These tests parse the real files. No browser, no stubs that lie.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "src" / "atrium" / "web" / "static"
APP_JS = (STATIC / "app.js").read_text()
INDEX = (STATIC / "index.html").read_text()

HTML_IDS = set(re.findall(r'id="([^"]+)"', INDEX))


def _bootstrap_ids() -> list[str]:
    match = re.search(r"for \(const id of \[([\s\S]*?)\]\) \{", APP_JS)
    assert match, "could not find the el[] bootstrap list in app.js"
    return re.findall(r"'([^']+)'", match.group(1))


def test_every_bootstrapped_id_exists_in_the_html():
    missing = [i for i in _bootstrap_ids() if i not in HTML_IDS]
    assert not missing, (
        f"app.js expects ids missing from index.html: {missing} — in a real "
        f"browser these are null and boot dies before the WebSocket opens"
    )


def test_every_direct_lookup_exists_in_the_html():
    # $('some-id') calls outside the bootstrap list.
    direct = set(re.findall(r"\$\('([^']+)'\)", APP_JS))
    missing = [i for i in direct if i not in HTML_IDS]
    assert not missing, f"direct getElementById targets missing from HTML: {missing}"


def test_server_frames_all_have_client_handlers():
    """Every frame type the server emits must be in the client dispatch table."""
    panel_py = (
        Path(__file__).resolve().parents[1] / "src" / "atrium" / "surfaces" / "panel.py"
    ).read_text()
    emitted = set(re.findall(r'"type":\s*"([a-z.]+)"', panel_py))

    dispatch = re.search(r"switch \(msg\.type\) \{([\s\S]*?)\n\}", APP_JS)
    assert dispatch, "could not find the dispatch switch in app.js"
    handled = set(re.findall(r"case '([a-z.]+)'", dispatch.group(1)))

    unhandled = emitted - handled
    assert not unhandled, (
        f"server emits frame types the panel silently drops: {sorted(unhandled)}"
    )


@pytest.mark.skipif(
    subprocess.run(["which", "node"], capture_output=True).returncode != 0,
    reason="node not available",
)
def test_boot_reaches_connect_even_with_hostile_dom_and_hung_zoom():
    """Drive the real app.js with a browser-faithful DOM: missing ids are null.

    The two shipped outages were (1) awaiting a Zoom SDK promise that never
    settles and (2) a null deref on a missing element — both before connect().
    This harness reproduces both conditions at once and requires the socket to
    open anyway.
    """
    harness = r"""
const fs = require('fs');
// argv layout for `node - <app> <html>`: [node, '-', app, html]
const html = fs.readFileSync(process.argv[3], 'utf8');
const htmlIds = new Set([...html.matchAll(/id="([^"]+)"/g)].map(m => m[1]));

function fakeEl() {
  return new Proxy({ dataset: {}, style: {}, classList: { toggle(){}, add(){}, remove(){} },
    children: [], hidden: true, textContent: '', className: '', value: '' }, {
    get(t, p) {
      if (p in t) return t[p];
      if (p === 'appendChild' || p === 'append' || p === 'remove' || p === 'replaceWith'
          || p === 'addEventListener' || p === 'setAttribute' || p === 'focus'
          || p === 'scrollIntoView' || p === 'removeChild') return () => {};
      if (p === 'querySelectorAll') return () => [];
      return undefined;
    },
    set(t, p, v) { t[p] = v; return true; },
  });
}
global.document = {
  // Browser-faithful: null for ids that are NOT in the real HTML.
  getElementById: (id) => (htmlIds.has(id) ? fakeEl() : null),
  createElement: () => fakeEl(),
  querySelectorAll: () => [],
  body: fakeEl(),
  addEventListener() {},
};
global.location = { protocol: 'https:', host: 'example.test', search: '' };
let ws = null;
global.WebSocket = class { constructor(u) { ws = u; this.readyState = 0; }
  addEventListener() {} send() {} static OPEN = 1; };
global.zoomSdk = { config: () => new Promise(() => {}) };  // hangs forever
global.navigator = { clipboard: {} };
global.URLSearchParams = URLSearchParams;

const appSrc = fs.readFileSync(process.argv[2], 'utf8');
try { new Function(appSrc)(); }
catch (e) { console.log(JSON.stringify({ threw: e.message, ws })); process.exit(0); }
setTimeout(() => { console.log(JSON.stringify({ threw: null, ws })); }, 200);
"""
    result = subprocess.run(
        ["node", "-", str(STATIC / "app.js"), str(STATIC / "index.html")],
        input=harness,
        capture_output=True,
        text=True,
        timeout=30,
    )
    lines = result.stdout.strip().splitlines()
    assert lines, f"node produced no output; stderr: {result.stderr[-400:]}"
    line = lines[-1]
    outcome = json.loads(line)
    assert outcome["ws"], (
        f"boot never reached connect(): threw={outcome['threw']!r} — "
        f"a rendered panel with no socket is the worst shipped failure mode"
    )
