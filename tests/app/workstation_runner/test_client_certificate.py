"""Only generated test certificates; no network or production secrets."""

import datetime as dt
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from mcma.app.workstation_runner import client_certificate as module
from mcma.core.client_certificate import ClientCertificateError, SINAUTO_ORIGIN


def _factory():
    path = Path(__file__).resolve().parents[2] / "central" / "client_cert_factory.py"
    spec = importlib.util.spec_from_file_location("runner_test_cert_factory", path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


factory = _factory()


class Backend:
    """An opaque test token, not encryption. Real DPAPI has its own test below."""
    def __init__(self):
        self.raw = None
        self.fail = False

    def protect(self, raw):
        if self.fail:
            raise RuntimeError(factory.TEST_PASSPHRASE)
        self.raw = raw
        return b"opaque-test-token"

    def unprotect(self, sealed):
        if sealed != b"opaque-test-token" or self.fail:
            raise RuntimeError(factory.TEST_PASSPHRASE)
        return self.raw


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("DEBUG", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
                 "npm_config_https_proxy", "npm_config_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def bundle():
    return factory.client_bundle()


def test_missing_enrollment_preserves_compatibility(tmp_path):
    assert module.WorkstationCertificateStore(tmp_path / "missing", Backend()).load() is None


def test_install_load_roundtrip_fixed_origin_no_plaintext_on_disk(tmp_path, bundle):
    path = tmp_path / "certificate.bin"
    backend = Backend()
    store = module.WorkstationCertificateStore(path, backend)
    installed = store.install(bundle, factory.TEST_PASSPHRASE)
    loaded = store.load()
    assert loaded.origin == SINAUTO_ORIGIN
    assert installed.fingerprint_sha256 == loaded.fingerprint_sha256
    assert bundle not in path.read_bytes()
    assert factory.TEST_PASSPHRASE.encode() not in path.read_bytes()
    assert factory.TEST_PASSPHRASE not in repr(loaded)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["certificate.bin"]


def test_invalid_replacement_preserves_the_existing_enrollment(tmp_path, bundle):
    path = tmp_path / "certificate.bin"
    backend = Backend()
    store = module.WorkstationCertificateStore(path, backend)
    before = store.install(bundle, factory.TEST_PASSPHRASE).fingerprint_sha256
    with pytest.raises(ClientCertificateError):
        store.install(bundle, "wrong-password")
    assert store.load().fingerprint_sha256 == before
    assert list(tmp_path.iterdir()) == [path]


def test_replace_failure_leaves_old_file_and_removes_temporary_ciphertext(tmp_path, bundle, monkeypatch):
    path = tmp_path / "certificate.bin"
    store = module.WorkstationCertificateStore(path, Backend())
    store.install(bundle, factory.TEST_PASSPHRASE)
    old_bytes = path.read_bytes()

    def fail(*args):
        raise OSError(factory.TEST_PASSPHRASE)

    monkeypatch.setattr(module.os, "replace", fail)
    with pytest.raises(ClientCertificateError) as error:
        store.install(bundle, factory.TEST_PASSPHRASE)
    assert factory.TEST_PASSPHRASE not in str(error.value)
    assert path.read_bytes() == old_bytes
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("case", ["corrupt", "decryption", "oversized_file", "oversized_plaintext",
                                      "origin", "version", "bool_version", "extra_key", "password"])
def test_bad_enrollment_fails_closed_without_secret_text(tmp_path, bundle, case):
    path = tmp_path / "certificate.bin"
    backend = Backend()
    store = module.WorkstationCertificateStore(path, backend)
    store.install(bundle, factory.TEST_PASSPHRASE)
    if case == "corrupt":
        path.write_bytes(b"corrupt")
    elif case == "decryption":
        backend.fail = True
    elif case == "oversized_file":
        path.write_bytes(b"x" * (module.MAX_SEALED_BYTES + 1))
    elif case == "oversized_plaintext":
        backend.raw = b"x" * (module.MAX_ENVELOPE_BYTES + 1)
    else:
        envelope = json.loads(backend.raw)
        envelope.update({
            "origin": {"origin": "https://other.invalid"}, "version": {"version": 2},
            "bool_version": {"version": True}, "extra_key": {"extra": "x"},
            "password": {"password": "wrong-password"},
        }[case])
        backend.raw = json.dumps(envelope).encode()
    with pytest.raises(ClientCertificateError) as error:
        store.load()
    assert factory.TEST_PASSPHRASE not in str(error.value)
    assert error.value.__suppress_context__


@pytest.mark.parametrize("kind", ["expired", "server_auth", "legacy"])
def test_validates_usage_dates_and_accepts_legacy_bundle_encoding(tmp_path, kind):
    ca = factory.make_ca()
    options = {}
    if kind == "expired":
        now = dt.datetime.now(dt.timezone.utc)
        options = {"not_before": now - dt.timedelta(days=3), "not_after": now - dt.timedelta(days=1)}
    elif kind == "server_auth":
        options = {"eku": (factory.SERVER_AUTH,)}
    key, cert = factory.issue(ca, **options)
    pfx = factory.pack(key, cert, legacy=(kind == "legacy"))
    store = module.WorkstationCertificateStore(tmp_path / "certificate.bin", Backend())
    if kind == "legacy":
        assert store.install(pfx, factory.TEST_PASSPHRASE).origin == SINAUTO_ORIGIN
        assert store.load().origin == SINAUTO_ORIGIN
    else:
        with pytest.raises(ClientCertificateError):
            store.install(pfx, factory.TEST_PASSPHRASE)
        assert not store._path.exists()


@pytest.mark.parametrize("name", ["DEBUG", "HTTPS_PROXY", "https_proxy", "ALL_PROXY"])
def test_unsafe_environment_refuses_loading_and_install(tmp_path, bundle, monkeypatch, name):
    store = module.WorkstationCertificateStore(tmp_path / "certificate.bin", Backend())
    store.install(bundle, factory.TEST_PASSPHRASE)
    monkeypatch.setenv(name, "pw:protocol" if name == "DEBUG" else "https://proxy.invalid")
    with pytest.raises(ClientCertificateError):
        store.load()
    with pytest.raises(ClientCertificateError):
        store.install(bundle, factory.TEST_PASSPHRASE)


def test_cli_refuses_a_non_terminal_before_reading_any_password(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(module, "select_production_crypto_backend", Backend)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(module.getpass, "getpass", lambda *a: pytest.fail("password prompt reached"))
    assert module.main(["install", "unused.p12"]) == 1
    assert not module.default_certificate_path().exists()


def test_cli_uses_hidden_password_prompts_and_reports_no_secret(tmp_path, bundle, monkeypatch, capsys):
    path = factory.write_owner_only(tmp_path / "source.p12", bundle)
    backend = Backend()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(module, "select_production_crypto_backend", lambda: backend)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    prompts = []

    def password(prompt):
        prompts.append(prompt)
        return factory.TEST_PASSPHRASE

    monkeypatch.setattr(module.getpass, "getpass", password)
    assert module.main(["install", str(path)]) == 0
    assert len(prompts) == 2
    assert module.main(["check"]) == 0
    output = capsys.readouterr()
    assert factory.TEST_PASSPHRASE not in output.out + output.err
    assert path.read_bytes() == bundle


def test_cli_password_window_installs_without_echoing_or_using_terminal_getpass(tmp_path, bundle, monkeypatch, capsys):
    path = factory.write_owner_only(tmp_path / "source.p12", bundle)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(module, "select_production_crypto_backend", Backend)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(module, "_prompt_password_window", lambda: factory.TEST_PASSPHRASE)
    monkeypatch.setattr(module.getpass, "getpass", lambda *args: pytest.fail("terminal prompt used"))
    assert module.main(["install", str(path), "--password-window"]) == 0
    output = capsys.readouterr()
    assert factory.TEST_PASSPHRASE not in output.out + output.err


def test_password_window_starts_masked_and_can_reveal_and_confirm(tk_root, capsys):
    from tkinter import ttk

    def fill_dialog():
        frame = tk_root.winfo_children()[0]
        entries = [w for w in frame.winfo_children() if isinstance(w, ttk.Entry)]
        assert len(entries) == 2
        assert all(w.cget("show") == "*" for w in entries)
        for entry in entries:
            entry.insert(0, factory.TEST_PASSPHRASE)
        toggle = next(w for w in frame.winfo_children() if isinstance(w, ttk.Checkbutton))
        toggle.invoke()
        assert all(w.cget("show") == "" for w in entries)
        buttons = [w for w in frame.winfo_children() if isinstance(w, ttk.Frame)][0]
        next(w for w in buttons.winfo_children() if w.cget("text") == "Confirmer").invoke()

    tk_root.after(0, fill_dialog)
    assert module._prompt_password_window(tk_root) == factory.TEST_PASSPHRASE
    output = capsys.readouterr()
    assert factory.TEST_PASSPHRASE not in output.out + output.err


def test_password_window_cancel_does_not_install(tk_root):
    tk_root.after(0, tk_root.quit)
    with pytest.raises(ClientCertificateError, match="cancelled"):
        module._prompt_password_window(tk_root)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI only")
def test_real_dpapi_protects_certificate_and_password_and_reopens(tmp_path, bundle):
    path = tmp_path / "certificate.bin"
    store = module.WorkstationCertificateStore(path, module.select_production_crypto_backend())
    original = store.install(bundle, factory.TEST_PASSPHRASE)
    sealed = path.read_bytes()
    assert bundle not in sealed and factory.TEST_PASSPHRASE.encode() not in sealed
    reopened = module.WorkstationCertificateStore(path, module.select_production_crypto_backend()).load()
    assert reopened.fingerprint_sha256 == original.fingerprint_sha256


@pytest.mark.skipif(os.name != "posix", reason="symlinks need POSIX")
def test_symlink_is_rejected_even_when_it_points_to_a_missing_file(tmp_path):
    path = tmp_path / "certificate.bin"
    path.symlink_to(tmp_path / "missing")
    with pytest.raises(ClientCertificateError):
        module.WorkstationCertificateStore(path, Backend()).load()
