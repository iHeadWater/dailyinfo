"""Login URLs are navigation, never notice links."""

from __future__ import annotations

from url_guards import is_login_url

SSO_URL = (
    "https://sso.dlut.edu.cn/cas/login?service=http%3A%2F%2F202.118.69.24"
    "%2FuserAction%21do_casLogin.action"
)


def test_detects_the_dlut_sso_login_link():
    assert is_login_url(SSO_URL)


def test_detects_a_cas_login_path_on_another_host():
    assert is_login_url("https://portal.example.edu/cas/login?service=x")


def test_a_notice_url_is_not_a_login_url():
    assert not is_login_url(
        "http://scidep.dlut.edu.cn/content.jsp?urltype=news.NewsContentUrl"
        "&wbnewsid=79283"
    )


def test_an_empty_value_is_not_a_login_url():
    assert not is_login_url("")
    assert not is_login_url("   ")


def test_detects_cas_login_path_variants():
    assert is_login_url("https://portal.example.edu/cas/login/step2?service=x")
    assert is_login_url("https://portal.example.edu/cas/login;jsessionid=ABC")


def test_detects_a_bare_sso_host():
    assert is_login_url("http://sso/portal")


def test_invalid_or_non_string_values_are_not_login_urls():
    assert not is_login_url("http://[::1")
    assert not is_login_url(None)
