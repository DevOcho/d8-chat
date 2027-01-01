"""
Accessibility e2e: axe-core (WCAG 2.0/2.1, levels A and AA) on the main screens.

axe-core is a dev dependency (``npm install``); its bundle is injected into
each page and run against the whole document, or against the region a test
opened (a modal, the right panel, the quick switcher). Any violation fails
the test with axe's rule id, the offending elements and how to fix them.

Not covered by axe (manual checks): reading order and announcements with a
real screen reader, keyboard traps inside third-party widgets (the emoji
picker), and anything only reachable after actions these tests don't take.
Dark mode is checked by switching the theme attribute in place, which is
what the theme setting does on load.
"""

import time
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from .helpers import (
    REALTIME_TIMEOUT,
    message_container,
    open_general_channel,
    open_thread,
    send_message,
    send_thread_reply,
    unique_text,
    wait_for_chat_ready,
    wait_for_message_with_text,
)

AXE_BUNDLE = (
    Path(__file__).resolve().parents[2] / "node_modules" / "axe-core" / "axe.min.js"
)
WCAG_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]

pytestmark = pytest.mark.skipif(
    not AXE_BUNDLE.exists(), reason="axe-core isn't installed: run `npm install`"
)


# A message mid fade-in (.just-arrived) or still in flight (.pending-message,
# dimmed), or a modal, panel or menu still fading in, is partly transparent, so
# axe would measure a contrast it never settles at. Endless animations
# (spinners) never finish, so they don't count.
AT_REST = """() => !document.querySelector('.just-arrived, .pending-message')
    && document.getAnimations().every((a) => a.playState !== 'running'
        || a.effect.getComputedTiming().endTime === Infinity)"""


def wait_until_at_rest(page: Page, timeout: float = 5) -> None:
    """Wait for the page's messages and animations to settle.

    Polled from here: given a plain expression, ``page.wait_for_function``
    re-checks it with ``eval`` inside the page. The CSP blocks that, so the wait
    failed at random: it worked only when the first check passed.
    """
    deadline = time.monotonic() + timeout
    while not page.evaluate(AT_REST):
        assert time.monotonic() < deadline, "the page was still animating"
        page.wait_for_timeout(50)


def axe_violations(page: Page, context: str | None = None) -> list[dict]:
    """Run axe on the page (or the element matching ``context``)."""
    wait_until_at_rest(page)
    # Evaluated over DevTools rather than injected as a <script>: the page's
    # CSP (script-src 'self') would block an injected inline script.
    if not page.evaluate("typeof window.axe === 'object'"):
        page.evaluate(AXE_BUNDLE.read_text(encoding="utf-8") + "\n;0")
    return page.evaluate(
        """async ([selector, tags]) => {
            const root = selector ? document.querySelector(selector) : document;
            const result = await axe.run(root, { runOnly: { type: 'tag', values: tags } });
            return result.violations.map((v) => ({
                id: v.id,
                impact: v.impact,
                help: v.help,
                url: v.helpUrl,
                nodes: v.nodes.map((n) => ({ target: n.target.join(' '), summary: n.failureSummary })),
            }));
        }""",
        [context, WCAG_TAGS],
    )


def assert_accessible(page: Page, where: str, context: str | None = None) -> None:
    violations = axe_violations(page, context)
    if not violations:
        return
    lines = [f"{len(violations)} accessibility violation(s) on {where}:"]
    for v in violations:
        lines.append(f"  [{v['impact']}] {v['id']}: {v['help']} ({v['url']})")
        for node in v["nodes"][:5]:
            lines.append(f"      {node['target']}")
            for detail in (node["summary"] or "").splitlines()[1:3]:
                lines.append(f"        {detail.strip()}")
    pytest.fail("\n".join(lines), pytrace=False)


def test_login_page_is_accessible(page: Page, base_url):
    page.goto(base_url + "/")
    expect(page.locator("form[action='/login']")).to_be_visible()
    assert_accessible(page, "the login page")


def test_forgot_password_page_is_accessible(page: Page, base_url):
    page.goto(base_url + "/forgot-password")
    assert_accessible(page, "the forgot-password page")


def open_general_with_a_thread(page: Page) -> None:
    """#general with a thread root on screen, so its "1 reply" link is scanned
    too: whether the newest page holds one otherwise depends on earlier runs."""
    open_general_channel(page)
    text = unique_text("a11y thread")
    send_message(page, text)
    wait_for_message_with_text(page, text)
    container = message_container(page, text)
    parent_id = open_thread(page, container)
    send_thread_reply(page, parent_id, unique_text("a11y reply"))
    expect(container.locator("a", has_text="1 reply")).to_be_visible(
        timeout=REALTIME_TIMEOUT
    )
    panel = page.locator("#right-panel-offcanvas")
    panel.locator("[data-bs-dismiss='offcanvas']").click()
    expect(panel).to_be_hidden()


def test_chat_is_accessible(logged_in_page: Page):
    open_general_with_a_thread(logged_in_page)
    assert_accessible(logged_in_page, "#general")


def test_chat_is_accessible_in_dark_mode(logged_in_page: Page):
    open_general_with_a_thread(logged_in_page)
    logged_in_page.evaluate(
        "document.documentElement.setAttribute('data-bs-theme', 'dark')"
    )
    assert_accessible(logged_in_page, "#general in dark mode")


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_message_menu_is_accessible(logged_in_page: Page, theme):
    """The right-click menu on a message, then its reaction picker."""
    page = logged_in_page
    open_general_channel(page)
    page.evaluate(
        "t => document.documentElement.setAttribute('data-bs-theme', t)", theme
    )
    text = unique_text("a11y menu")
    send_message(page, text)
    wait_for_message_with_text(page, text)
    container = message_container(page, text)
    container.get_by_text(text).first.click(button="right")
    menu = container.locator(".message-context-menu")
    expect(menu).to_be_visible()
    assert_accessible(
        page, f"the message menu ({theme})", f"#{container.get_attribute('id')}"
    )
    menu.get_by_title("Add Reaction").click()
    expect(page.locator("#context-menu-emoji-picker")).to_be_visible()
    assert_accessible(
        page, f"the reaction picker ({theme})", "#context-menu-emoji-picker"
    )


def test_quick_switcher_is_accessible(logged_in_page: Page):
    open_general_channel(logged_in_page)
    logged_in_page.keyboard.press("Control+k")
    expect(logged_in_page.locator("#quick-switcher")).to_be_visible()
    assert_accessible(logged_in_page, "the quick switcher", "#quick-switcher")


def test_start_dm_modal_is_accessible(logged_in_page: Page):
    open_general_channel(logged_in_page)
    logged_in_page.locator("button[title='Start a new message']").click()
    expect(logged_in_page.locator("#htmx-modal.show")).to_be_visible(
        timeout=REALTIME_TIMEOUT
    )
    expect(logged_in_page.locator("#htmx-modal input.form-control")).to_be_visible(
        timeout=REALTIME_TIMEOUT
    )
    assert_accessible(logged_in_page, "the new-message modal", "#htmx-modal")


def test_profile_panel_is_accessible(logged_in_page: Page):
    open_general_channel(logged_in_page)
    logged_in_page.locator("#sidebar-profile-button").click()
    expect(logged_in_page.locator("#profile-header-card")).to_be_visible(
        timeout=REALTIME_TIMEOUT
    )
    assert_accessible(logged_in_page, "the profile panel", "#right-panel-offcanvas")


def test_unreads_and_threads_views_are_accessible(logged_in_page: Page):
    open_general_with_a_thread(logged_in_page)
    logged_in_page.locator("#unreads-link").click()
    expect(
        logged_in_page.locator("#chat-messages-container > div[data-conversation-id]")
    ).to_have_count(0, timeout=REALTIME_TIMEOUT)
    assert_accessible(logged_in_page, "Unreads")
    logged_in_page.locator("#threads-link").click()
    expect(logged_in_page.locator("#threads-view")).to_be_attached(
        timeout=REALTIME_TIMEOUT
    )
    assert_accessible(logged_in_page, "Threads")
    # A thread opens from the keyboard too.
    item = logged_in_page.locator("#thread-list-container a").first
    item.focus()
    item.press("Enter")
    panel = logged_in_page.locator("#right-panel-offcanvas")
    expect(panel).to_be_visible(timeout=REALTIME_TIMEOUT)
    expect(panel.locator("[id^='thread-replies-list-']")).to_be_attached()


def test_search_results_are_accessible(logged_in_page: Page):
    wait_for_chat_ready(logged_in_page)
    search = logged_in_page.locator("#global-search-input")
    search.fill("e2e")
    search.press("Enter")
    expect(logged_in_page.locator("#search-results-overlay .nav-tabs")).to_be_visible(
        timeout=REALTIME_TIMEOUT
    )
    assert_accessible(logged_in_page, "search results", "#search-results-overlay")


@pytest.mark.parametrize(
    "path, where",
    [
        ("/admin/", "the admin dashboard"),
        ("/admin/users", "admin users"),
        ("/admin/channels", "admin channels"),
        ("/admin/oncall", "admin on-call"),
    ],
)
def test_admin_pages_are_accessible(logged_in_page: Page, base_url, path, where):
    logged_in_page.goto(base_url + path)
    expect(logged_in_page.locator("#admin-content")).to_be_visible()
    assert_accessible(logged_in_page, where)
