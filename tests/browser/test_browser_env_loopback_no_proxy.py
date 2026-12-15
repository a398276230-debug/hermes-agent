"""Loopback CDP dials must never go through a proxy (#110565).

``websockets>=14`` connects with ``proxy=True`` and resolves the proxy via
``urllib.request.getproxies()``, which on macOS reads the *system* proxy even with no
``*_proxy`` env vars. The browser child env therefore carries loopback ``NO_PROXY`` entries
(both casings, operator entries kept), and the in-process CDP dials pass ``proxy=None``
for loopback URLs only.
"""

import pytest

import browser.session as bs
from agent.proxy_bypass import add_loopback_no_proxy, loopback_connect_kwargs, loopback_request_kwargs


@pytest.fixture
def stub_sanitized_env(monkeypatch):
    """Replace the credential-scrub layer with a fixed dict so the test sees exactly what
    ``build_browser_env`` adds on top."""
    from terminal_backends import local
    holder = {}
    monkeypatch.setattr(local, "hermes_subprocess_env", lambda inherit_credentials=False: dict(holder))
    return holder


def test_browser_env_appends_loopback_to_operator_no_proxy(stub_sanitized_env):
    stub_sanitized_env["NO_PROXY"] = "git.internal, 10.0.0.0/8"
    env = bs.build_browser_env()
    assert env["NO_PROXY"] == "git.internal,10.0.0.0/8,127.0.0.1,localhost,::1"
    assert env["no_proxy"] == env["NO_PROXY"]


def test_routed_browser_uses_its_own_proxy_without_inheriting_launch_proxy(monkeypatch):
    from agent.secret_scope import reset_secret_scope, set_secret_scope
    from hermes_constants import get_hermes_home

    monkeypatch.setenv("HTTP_PROXY", "http://launch.invalid:3128")
    monkeypatch.setenv("AGENT_BROWSER_PROXY", "http://launch.invalid:3128")
    token = set_secret_scope({"HTTPS_PROXY": "http://profile.invalid:8080", "NO_PROXY": "internal.invalid"},
                             profile_home=str(get_hermes_home() / "routed"))
    try:
        env = bs.build_browser_env()
    finally:
        reset_secret_scope(token)
    assert env["HTTPS_PROXY"] == "http://profile.invalid:8080"
    assert env["NO_PROXY"] == "internal.invalid,127.0.0.1,localhost,::1"
    assert env["no_proxy"] == env["NO_PROXY"]
    assert "HTTP_PROXY" not in env
    assert "AGENT_BROWSER_PROXY" not in env


@pytest.mark.parametrize("settings, proxy, bypass", [
    ({"AGENT_BROWSER_PROXY": "proxy.invalid:8080", "AGENT_BROWSER_PROXY_BYPASS": "intranet.invalid"},
     "http://proxy.invalid:8080", "intranet.invalid"),
    ({"HTTPS_PROXY": "http://proxy.invalid:8080", "NO_PROXY": "intranet.invalid, localhost"},
     "https=http://proxy.invalid:8080", "intranet.invalid;localhost"),
])
def test_chromium_launch_translates_proxy_without_spawning(monkeypatch, tmp_path, settings, proxy, bypass):
    from browser import launcher

    seen = []

    def capture_spawn(argv, env, user_data_dir):
        seen.extend(argv)
        raise OSError("simulated spawn failure")

    monkeypatch.setattr(launcher, "_spawn", capture_spawn)
    monkeypatch.setattr("browser.session_cloud.chromium_args", list)
    browser, error = launcher.launch_chromium(
        "proxy-test", executable="chromium", user_data_dir=str(tmp_path / "chromium"), headed=False,
        sandbox_bypass=False, env=settings,
    )
    assert browser is None
    assert "simulated spawn failure" in error
    assert f"--proxy-server={proxy}" in seen
    assert f"--proxy-bypass-list={bypass}" in seen


def test_operator_no_proxy_wildcard_is_left_alone():
    # ``*,127.0.0.1,...`` is no longer the wildcard for urllib/requests: appending would flip a
    # bypass-everything config into proxy-everything-but-loopback.
    assert add_loopback_no_proxy({"NO_PROXY": "*"}) == {"NO_PROXY": "*"}


NO_PROXIES = {"proxies": {"http": None, "https": None}}


@pytest.mark.parametrize("url, expected, http_expected", [
    ("ws://127.0.0.1:9222/devtools/browser/abc", {"proxy": None}, NO_PROXIES),
    ("ws://localhost:9222/devtools/browser/abc", {"proxy": None}, NO_PROXIES),
    ("ws://[::1]:9222/devtools/browser/abc", {"proxy": None}, NO_PROXIES),
    ("http://127.0.0.2:9222", {"proxy": None}, NO_PROXIES),
    ("http://[::ffff:127.0.0.1]:9222", {"proxy": None}, NO_PROXIES),
    ("ws://localhost.evil.com:9222/devtools/browser/abc", {}, {}),
    ("wss://connect.browserbase.com/cdp?apiKey=x", {}, {}),
])
def test_in_process_cdp_dial_disables_proxy_only_for_loopback(url, expected, http_expected):
    assert loopback_connect_kwargs(url) == expected
    assert loopback_request_kwargs(url) == http_expected
