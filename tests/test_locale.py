"""Locale message and locale helper tests."""

from __future__ import annotations

from types import SimpleNamespace

from hhcortex import locale


def make_request(accept: str = "", preference: str = "", override: str = ""):
    headers = {}
    if accept:
        headers["Accept-Language"] = accept
    if override:
        headers["X-HHCortex-Language"] = override
    cookies = {locale.COOKIE: preference} if preference else {}
    return SimpleNamespace(headers=headers, cookies=cookies)


def test_request_language():
    tests = [
        ("international browser", "en-US,en;q=0.9", "", "", locale.ENGLISH),
        ("other browser language", "fr-CA,fr;q=0.9,zh;q=0.5", "", "", locale.ENGLISH),
        ("Chinese browser", "en;q=0.5,zh-TW;q=0.9", "", "", locale.CHINESE),
        ("saved preference", "zh-CN", "en", "", locale.ENGLISH),
        ("API override", "en-US", "en", "zh", locale.CHINESE),
        ("legacy integration", "", "", "", locale.CHINESE),
        ("fetch without a language preference", "*", "", "", locale.CHINESE),
        ("wildcard before explicit English", "*,en-US;q=0.8", "", "", locale.ENGLISH),
        ("wildcard before explicit Chinese", "*,zh-TW;q=0.8", "", "", locale.CHINESE),
        ("unspecified language", "und", "", "", locale.CHINESE),
    ]
    for name, accept, preference, override, want in tests:
        req = make_request(accept, preference, override)
        assert locale.request_language(req) == want, name


def test_internal_requests_carry_locale_without_browser_headers():
    token = locale.language_context(locale.ENGLISH)
    try:
        req = make_request()
        assert locale.request_language(req) == locale.ENGLISH
        req = make_request("*")
        # Wildcards and unspecified languages carry no preference and fall back to context.
        assert locale.request_language(req) == locale.ENGLISH
    finally:
        locale.reset_context(token)


def test_for_message_and_contains_han():
    assert locale.contains_han("你好 world")
    assert not locale.contains_han("hello")
    assert locale.for_message("") == locale.CHINESE
    assert locale.for_message("   ") == locale.CHINESE
    assert locale.for_message("请修复") == locale.CHINESE
    assert locale.for_message("fix the bug") == locale.ENGLISH


def test_message_translation_preserves_unknown_text():
    assert len(locale._english_messages()) == 210
    translated, ok = locale.english_message("对齐默认分支到基线")
    assert ok and translated == "Align default branch with baseline"
    assert locale.translate(locale.ENGLISH, "对齐默认分支到基线") == "Align default branch with baseline"
    assert locale.translate(locale.ENGLISH, "no-such-copy") == "no-such-copy"
    assert locale.translate(locale.CHINESE, "对齐默认分支到基线") == "对齐默认分支到基线"
    assert locale.text(locale.ENGLISH, "中", "en") == "en"
    assert locale.text(locale.CHINESE, "中", "en") == "中"