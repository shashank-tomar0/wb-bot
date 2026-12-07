from app.web.ui import COMPONENTS, NAV, STATIC_DIR, badge, empty, esc, notice, page


def test_every_linked_component_stylesheet_exists():
    for name in COMPONENTS:
        assert (STATIC_DIR / "dh" / f"{name}.css").is_file(), name
    assert (STATIC_DIR / "app.css").is_file()


def test_page_marks_the_active_nav_item_and_escapes_title():
    html = page("<b>x</b>", "<p>body</p>", active="/approvals", subtitle="a & b")
    assert '<a href="/approvals" aria-current="page">' in html
    assert "&lt;b&gt;x&lt;/b&gt;" in html and "a &amp; b" in html
    assert html.count('aria-current="page"') == 1
    assert all(f'href="{path}"' in html for path, _, _ in NAV)


def test_refresh_only_when_asked():
    assert "http-equiv" not in page("t", "", active="/logs")
    assert 'content="5"' in page("t", "", active="/logs", refresh_s=5)


def test_helpers_escape_their_text():
    assert "&lt;script&gt;" in badge("<script>")
    assert "&lt;script&gt;" in notice("<script>", "bad") and 'role="alert"' in notice("x", "bad")
    assert "&lt;i&gt;" in empty("<i>", "<i>")
    assert esc(None) == ""
