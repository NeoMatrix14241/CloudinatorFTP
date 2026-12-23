"""
Source contract of the folder browser on the public share page (5.50.8): what
static/js/shared.js must keep doing so that a near miss on the small checkbox can never start
a download. No browser, no server.

* a click on a FILE row (anywhere but the checkbox or the download button) selects or unselects
  it and never downloads it; only the row's own download button calls ``_downloadItem``;
* the checkbox and a click on the row go through the same ``_applySelection`` so the selection
  set, the row highlight and the "N selected" bar cannot disagree;
* "Download selected" ignores a second click while the zip is being prepared, puts the button
  back afterwards, and does not revoke the blob address in the same tick as the click (some
  browsers start the save after the click returns);
* the template carries the hashes of the files it loads (a stale hash silently blocks the script).
"""

import base64
import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHARED_JS = (ROOT / "static" / "js" / "shared.js").read_text(encoding="utf-8")
SHARED_CSS = (ROOT / "static" / "css" / "shared.css").read_text(encoding="utf-8")
SHARED_HTML = (ROOT / "templates" / "shared.html").read_text(encoding="utf-8")


def _function(name, source=SHARED_JS):
    """The text of a top-level `function name(...) { ... }` (or async function)."""
    match = re.search(rf"^(?:async )?function {name}\(", source, re.M)
    assert match, f"{name} not found"
    start = match.start()
    end = source.index("\n}\n", start) + 3
    return source[start:end]


def _row_click_handler():
    body = _function("_renderList")
    begin = body.index("row.addEventListener('click'")
    return body[begin : body.index("\n        });\n", begin)]


def test_a_click_on_a_file_row_never_downloads_it():
    handler = _row_click_handler()
    assert "_downloadItem" not in handler, handler
    assert "window.location" not in handler


def test_a_click_on_a_file_row_toggles_its_checkbox_through_the_shared_helper():
    handler = _row_click_handler()
    assert "cb.checked = !cb.checked" in handler
    assert "_applySelection(cb)" in handler


def test_a_folder_row_still_opens_the_folder():
    handler = _row_click_handler()
    assert "_loadFolder(row.dataset.path, true)" in handler


def test_the_clicks_on_the_checkbox_and_on_the_download_button_do_not_reach_the_row():
    handler = _row_click_handler()
    assert "e.target.closest('.browser-check')" in handler
    assert "e.target.closest('.browser-download-btn')" in handler
    body = _function("_renderList")
    assert "e.stopPropagation()" in body


def test_only_the_download_button_downloads_a_single_file():
    calls = [m.start() for m in re.finditer(r"_downloadItem\(", SHARED_JS)]
    # the definition, plus the one call in the download button's own handler
    assert len(calls) == 2, calls
    body = _function("_renderList")
    button = body[body.index("'.browser-download-btn'") :]
    assert "_downloadItem(btn.dataset.path)" in button


def test_the_checkbox_change_goes_through_the_same_helper():
    body = _function("_renderList")
    assert "_applySelection(cb)" in body[body.index("'.browser-check'") :]
    helper = _function("_applySelection")
    assert "_browseSelected.add" in helper and "_browseSelected.delete" in helper
    assert "classList.toggle('selected'" in helper
    assert "_updateSelectionBar()" in helper


def test_download_selected_guards_against_a_double_click_and_restores_the_button():
    body = _function("_downloadSelected")
    assert "_zipBusy" in body
    assert "finally" in body and "_zipBusy = false" in body.split("finally", 1)[1]
    assert "btn.disabled = false" in body.split("finally", 1)[1]


def test_the_blob_address_is_not_revoked_in_the_same_tick_as_the_click():
    body = _function("_downloadSelected")
    revokes = [m.start() for m in re.finditer(r"revokeObjectURL", body)]
    assert len(revokes) == 1
    line_start = body.rfind("\n", 0, revokes[0]) + 1
    line = body[line_start : body.index("\n", revokes[0])]
    assert "setTimeout(" in line, line


def test_the_zip_is_saved_under_the_name_the_server_sent():
    body = _function("_downloadSelected")
    assert "Content-Disposition" in body
    assert "'selected.zip'" in body  # only the fallback


def test_the_css_gives_the_checkbox_a_real_hit_area_and_styles_a_selected_row():
    assert re.search(
        r"\.browser-check \{[^}]*width: 20px;[^}]*height: 20px;", SHARED_CSS
    )
    assert ".browser-row.selected" in SHARED_CSS
    assert ".btn-download:disabled" in SHARED_CSS


def _sri(path):
    digest = hashlib.sha384((ROOT / "static" / path).read_bytes()).digest()
    return "sha384-" + base64.b64encode(digest).decode()


def test_shared_html_carries_the_current_hashes_of_shared_js_and_shared_css():
    for rel in ("js/shared.js", "css/shared.css"):
        assert (
            _sri(rel) in SHARED_HTML
        ), f"stale integrity for {rel}: run tools/sri_validator.py --fix"
