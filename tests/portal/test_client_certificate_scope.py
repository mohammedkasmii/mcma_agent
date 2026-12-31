"""Runner certificate binding reaches the real launcher with fake browsers.

No portal/network, no change to any capability's route authorization.
"""

import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from mcma.app.workstation_runner.app import _with_client_certificate
from mcma.core.client_certificate import ClientCertificateError, SINAUTO_ORIGIN
from mcma.portal import browser as module


@pytest.fixture
def harness(monkeypatch):
    # Importing this in tests is fine; production imports remain lazy.
    import playwright.async_api

    for name in ("DEBUG", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
                 "npm_config_https_proxy", "npm_config_proxy"):
        monkeypatch.delenv(name, raising=False)
    instances = []

    class Browser:
        def __init__(self, headless):
            self.headless = headless
            self.calls = []
            self.closed = False

        async def new_context(self, **options):
            self.calls.append(options)
            async def close():
                pass
            return SimpleNamespace(close=close)

        async def close(self):
            self.closed = True

    async def launch(*, headless):
        browser = Browser(headless)
        instances.append(browser)
        return browser

    class Playwright:
        async def __aenter__(self):
            return SimpleNamespace(chromium=SimpleNamespace(launch=launch))

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(playwright.async_api, "async_playwright", Playwright)
    return instances


def _certificate(marker="certificate-one"):
    return SimpleNamespace(
        origin=SINAUTO_ORIGIN,
        playwright_client_certificates=lambda: [{"origin": SINAUTO_ORIGIN, "pfx": marker.encode(), "passphrase": "fake"}],
    )


def test_scope_reaches_all_contexts_headed_and_headless_and_does_not_leak(harness):
    certificate = _certificate()

    async def operation(*, headless):
        async with module.launch_browser(headless=headless) as browser:
            await browser.new_context(storage_state={"cookies": [], "origins": []})

    async def scenario():
        bound = _with_client_certificate(operation, certificate)
        await bound(headless=True)
        await bound(headless=False)
        await operation(headless=True)

    asyncio.run(scenario())
    for browser in harness[:2]:
        assert len(browser.calls) == 2  # launch self-test + operation
        for options in browser.calls:
            assert options["client_certificates"][0]["origin"] == SINAUTO_ORIGIN
            assert options["client_certificates"][0]["pfx"] == b"certificate-one"
            assert options["ignore_https_errors"] is False
    assert "client_certificates" not in harness[2].calls[0]
    assert all(b.closed for b in harness)


def test_scope_is_task_local_and_restored_on_cancellation(harness):
    entered = asyncio.Event()

    async def scenario():
        async def bound_operation():
            with module.client_certificate_scope(_certificate()):
                entered.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(bound_operation())
        await entered.wait()
        async with module.launch_browser(headless=True) as browser:
            await browser.new_context()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert module._scoped_certificate.get() is None

    asyncio.run(scenario())
    assert all("client_certificates" not in c for b in harness for c in b.calls)


def test_scope_restores_on_error_and_refuses_other_origins():
    with pytest.raises(RuntimeError):
        with module.client_certificate_scope(_certificate()):
            raise RuntimeError("test")
    assert module._scoped_certificate.get() is None
    with pytest.raises(ClientCertificateError):
        with module.client_certificate_scope(SimpleNamespace(origin="https://other.invalid")):
            pytest.fail("unsafe origin accepted")


def test_no_enrollment_preserves_original_callable():
    async def operation():
        pass
    assert _with_client_certificate(operation, None) is operation


def test_unsafe_environment_refused_before_launch_even_with_a_scope(harness, monkeypatch):
    monkeypatch.setenv("DEBUG", "pw:protocol")

    async def scenario():
        with module.client_certificate_scope(_certificate()):
            with pytest.raises(ClientCertificateError):
                async with module.launch_browser(headless=True):
                    pytest.fail("unsafe launch allowed")

    asyncio.run(scenario())
    assert not harness


def test_runner_composition_binds_certificate_for_every_worker_operation(tmp_path, monkeypatch):
    """Exercise the composition root, with no Tk window or worker thread.

    Omitting any one binding (especially DRY_RUN versus headed login)
    reproduces the production failure and makes this test fail.
    """
    from mcma.app.workstation_runner import app

    certificate = _certificate()
    certificate.not_after = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)
    captured = {}

    class Gui:
        def _enqueue_status(self, *args):
            pass

        _enqueue_accounts = _enqueue_status
        _enqueue_job_status = _enqueue_status
        _enqueue_takeover = _enqueue_status

        def bind_takeover(self, gate):
            captured["takeover"] = gate

        def bind_controller(self, controller):
            captured["controller"] = controller

        def run(self):
            pass

    async def operation(*args, **kwargs):
        assert module._scoped_certificate.get() is certificate
        return "BOUND"

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(app, "load_workstation_client_certificate", lambda: certificate)
    monkeypatch.setattr(app, "select_production_crypto_backend", lambda: object())
    monkeypatch.setattr(app, "select_session_crypto_backend", lambda: object())
    monkeypatch.setattr(app, "RunnerApp", Gui)
    for name in ("perform_manual_login", "verify_saved_session", "run_dry_run_check",
                 "run_execute_check", "perform_notification_login"):
        monkeypatch.setattr(app, name, operation)
    assert app._run_with_mutex_held(None) == 0
    controller = captured["controller"]
    worker = controller._browser_worker
    jobs = controller._job_lifecycle_factory(object())
    onboarding = controller._onboarding_lifecycle_factory(object())

    async def scenario():
        assert await worker._perform_manual_login("acct-mcma-oujda") == "BOUND"
        assert await worker._verify_saved_session("acct-mcma-oujda", {}) == "BOUND"
        assert await jobs._run_dry_run_check(object(), "plan-hash") == "BOUND"
        assert await jobs._run_execute_check(SimpleNamespace(execution_profile="MODE_NORMAL_GOLDEN_CANARY"),
                                           "plan-hash", object(), None, None) == "BOUND"
        assert await onboarding._perform_login("acct-mamda-nador", lambda: None, 60) == "BOUND"
        assert module._scoped_certificate.get() is None

    asyncio.run(scenario())


def test_bad_certificate_refuses_runner_start_before_any_gui_or_worker(tmp_path, monkeypatch):
    from mcma.app.workstation_runner import app

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    def fail():
        raise ClientCertificateError("fixed test error")
    monkeypatch.setattr(app, "load_workstation_client_certificate", fail)
    monkeypatch.setattr(app, "RunnerApp", lambda: pytest.fail("GUI must not start"))
    messages = []
    monkeypatch.setattr(app, "_show_message_box", lambda title, message: messages.append(message))
    assert app._run_with_mutex_held(None) == 1
    assert len(messages) == 1 and "certificat" in messages[0]
