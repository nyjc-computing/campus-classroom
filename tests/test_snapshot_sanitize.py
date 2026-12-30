"""Snapshot scrub contract (documents.sanitize_snapshot, #206).

sanitize_snapshot keeps the STORED export artifact clean of active
content (write-side guarantee from #78) without mangling lookalike
text (#206). The contract:

  1. Text that merely looks like an event handler or javascript: URL —
     inside textarea text nodes, benign attribute values, comments —
     survives byte-for-byte.
  2. Real on* attributes are dropped whole; javascript: URLs in URL
     attributes are emptied.
  3. Script bodies still come out whole-string, including unclosed.
  4. srcdoc values are scrubbed recursively (the old whole-string
     regex reached into them; the tag walk must keep doing so).
  5. Nothing to scrub => the exact input bytes come back.

Run:  python tests/test_snapshot_sanitize.py   (exit 1 on violation)
"""

import importlib.util
import sys
from pathlib import Path

# Load by file path: importing apps.classroom pulls the whole app
# factory (campus_python, flask_campus); documents.py is stdlib-only,
# so this test runs with nothing installed.
_spec = importlib.util.spec_from_file_location(
    "documents_under_test",
    Path(__file__).resolve().parents[1] / "apps" / "classroom" / "documents.py",
)
_documents = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_documents)
sanitize_snapshot = _documents.sanitize_snapshot

checks = []


def check(name, got, want):
    ok = want(got) if callable(want) else got == want
    checks.append((name, ok))
    detail = "" if ok else f"\n      got:  {got!r}\n      want: {want!r}"
    print(f"{'PASS' if ok else 'FAIL'}  {name}{detail}")


# 1. The #206 case: a textarea whose value contains ` onclick=` (quotes
#    stay raw in serialized text nodes; `<` is escaped) survives
#    byte-for-byte. The old whole-string regex deleted ` onclick=x` from
#    the stored copy.
textarea_css = (
    '<textarea aria-label="CSS">.x::after { content: " onclick=x y"; }'
    "</textarea>"
)
check(
    "textarea lookalike event handler survives",
    sanitize_snapshot(textarea_css),
    textarea_css,
)

textarea_js_url = (
    '<textarea>&lt;a href="javascript:alert(1)"&gt;hi&lt;/a&gt;</textarea>'
)
check(
    "textarea lookalike javascript: URL survives",
    sanitize_snapshot(textarea_js_url),
    textarea_js_url,
)

check(
    "benign attribute value containing the phrase survives",
    sanitize_snapshot('<div title="use onclick=x carefully">hi</div>'),
    '<div title="use onclick=x carefully">hi</div>',
)

comment = "<!-- <div onclick=x> -->"
check("comment lookalike survives", sanitize_snapshot(comment), comment)

# 2. Real active content still goes.
check(
    "quoted on* attribute dropped whole",
    sanitize_snapshot('<div onclick="steal()" class="ok">hi</div>'),
    '<div class="ok">hi</div>',
)
check(
    "unquoted on* attribute dropped",
    sanitize_snapshot("<img src=x onerror=alert(1)>"),
    "<img src=x>",
)
check(
    "javascript: href emptied, attribute kept",
    sanitize_snapshot('<a href="javascript:alert(1)">x</a>'),
    '<a href="">x</a>',
)
check(
    "javascript: src unquoted emptied",
    sanitize_snapshot('<iframe src=javascript:alert(1) title="t"></iframe>'),
    '<iframe src="" title="t"></iframe>',
)

# 3. Script removal is unchanged.
check(
    "closed script block removed",
    sanitize_snapshot("<script>alert(1)</script><p onclick=x>y</p>"),
    "<p>y</p>",
)
check(
    "unclosed script block removed",
    sanitize_snapshot("<p>a</p><script>evil never ends"),
    "<p>a</p>",
)

# 4. srcdoc values scrub recursively, quote char preserved.
check(
    "srcdoc inner on* attribute scrubbed",
    sanitize_snapshot('<iframe srcdoc="<p onclick=bad>hi</p>"></iframe>'),
    '<iframe srcdoc="<p>hi</p>"></iframe>',
)
check(
    "srcdoc inner script scrubbed",
    sanitize_snapshot("<iframe srcdoc='<p>a</p><script>x</script>'></iframe>"),
    "<iframe srcdoc='<p>a</p>'></iframe>",
)
check(
    "srcdoc lookalike text survives",
    sanitize_snapshot('<iframe srcdoc="<p>not onclick=x really</p>"></iframe>'),
    '<iframe srcdoc="<p>not onclick=x really</p>"></iframe>',
)

# 5. Byte identity when there is nothing to scrub.
benign_doc = (
    "<!DOCTYPE html><html><head><meta charset='utf-8'>"
    "<title>CSS Stylist</title></head>"
    '<body data-slug="css-stylist"><h1 style="color:#36f">Hi</h1>'
    "<textarea>.a::before { content: ' onclick=\"quoted\" y'; }</textarea>"
    "<!-- saved state onclick=nothing --></body></html>"
)
check("benign doc round-trips byte-for-byte", sanitize_snapshot(benign_doc), benign_doc)

# Idempotency: scrubbing an already-scrubbed snapshot changes nothing.
scrubbed_once = '<div onclick="x" data-a=\' onclick=b\'>t</div>'
check(
    "scrub is idempotent",
    sanitize_snapshot(sanitize_snapshot(scrubbed_once)),
    sanitize_snapshot(scrubbed_once),
)

failed = [name for name, ok in checks if not ok]
print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
if failed:
    sys.exit(1)
