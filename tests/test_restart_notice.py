"""Pages left open across a server restart: the page that asked reloads, others are prompted."""
import subprocess
import sys

import pytest

from skystack import restart_notice as R


def test_server_id_is_per_process():
    other = subprocess.run([sys.executable, "-c", "from skystack import restart_notice as R; print(R.server_id())"],
                           capture_output=True, text=True, check=True).stdout.strip()
    assert other and R.server_id() == R.server_id() != other


@pytest.fixture
def page():
    sync = pytest.importorskip("playwright.sync_api")
    with sync.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception:
            pytest.skip("no Chromium for playwright")
        page = browser.new_page()
        page.set_content("<body></body>")
        page.evaluate("window.marker = 1")
        yield page
        browser.close()


def _run(page, html):
    page.evaluate(html.replace("<script>", "").replace("</script>", ""))


def test_prompted_only_when_the_server_changes(page):
    _run(page, R.watch_html("a"))
    _run(page, R.watch_html("a"))
    assert page.locator("#skystack-restarted").count() == 0
    _run(page, R.watch_html("b"))
    _run(page, R.watch_html("c"))
    assert page.locator("#skystack-restarted").count() == 1
    page.get_by_role("button", name="Not now").click()
    assert page.get_by_role("button", name="Reload now").count() == 1   # still offered
    assert page.evaluate("window.marker") == 1                          # nothing reloaded by itself


def test_the_page_that_asked_reloads(page):
    _run(page, R.watch_html("a"))
    _run(page, R.asked_html())
    with page.expect_navigation():
        _run(page, R.watch_html("b"))
    assert page.locator("#skystack-restarted").count() == 0
