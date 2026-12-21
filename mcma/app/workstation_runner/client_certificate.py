"""Local SinAuto mTLS enrollment for an interactive Windows user.

The entire P12 AND its password are DPAPI CURRENT_USER encrypted in one
atomic file, separate from pairing and portal cookies. No server upload,
plaintext password file, secret argument, or environment value is used.
Run the install command from the employee's own Windows account.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import sys
import tempfile
import warnings
from pathlib import Path

from mcma.app.workstation_runner.identity import select_production_crypto_backend
from mcma.core.client_certificate import (
    ClientCertificateError, MAX_PASSPHRASE_BYTES, MAX_PFX_BYTES, SINAUTO_ORIGIN,
    decode_passphrase, environment_problems, read_protected_file, validate_pkcs12,
)

MAX_ENVELOPE_BYTES = 96 * 1024
MAX_SEALED_BYTES = MAX_ENVELOPE_BYTES + 65536


def default_certificate_path() -> Path:
    directory = os.environ.get("LOCALAPPDATA")
    if not directory:
        raise ClientCertificateError("LOCALAPPDATA is not available")
    return Path(directory) / "MCMA Runner" / "sinauto-client.bin"


def _check_environment() -> None:
    if environment_problems(os.environ):
        raise ClientCertificateError("unsafe environment for a client-certificate browser")


class WorkstationCertificateStore:
    def __init__(self, path: Path, backend):
        self._path = Path(path)
        self._backend = backend

    def install(self, pfx: bytes, password: str):
        """Validate before changing disk; preserve the old enrollment on failure."""
        _check_environment()
        if not isinstance(pfx, bytes) or len(pfx) > MAX_PFX_BYTES:
            raise ClientCertificateError("the client certificate bundle is too large")
        if not isinstance(password, str) or len(password.encode("utf-8")) > MAX_PASSPHRASE_BYTES:
            raise ClientCertificateError("the client certificate password is invalid")
        password = decode_passphrase(password.encode("utf-8"))
        certificate = validate_pkcs12(pfx, password, origin=SINAUTO_ORIGIN)
        raw = json.dumps({
            "version": 1, "origin": SINAUTO_ORIGIN,
            "pfx": base64.b64encode(pfx).decode("ascii"), "password": password,
        }).encode("utf-8")
        temporary = None
        try:
            sealed = self._backend.protect(raw)
            if len(sealed) > MAX_SEALED_BYTES:
                raise ValueError
            self._path.parent.mkdir(parents=True, exist_ok=True)
            if self._path.is_symlink():
                raise ValueError
            with tempfile.NamedTemporaryFile(dir=self._path.parent, prefix=".sinauto-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(sealed)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._path)
        except Exception:
            raise ClientCertificateError("the workstation client certificate could not be stored") from None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass  # ciphertext only; cleanup must not replace the fixed storage error
        return certificate

    def load(self):
        """Missing = not enrolled. Corruption/expiry/decryption errors refuse use."""
        if not os.path.lexists(self._path):
            return None
        _check_environment()
        try:
            sealed = read_protected_file(
                self._path, label="the encrypted workstation client certificate", max_bytes=MAX_SEALED_BYTES,
            )
            raw = self._backend.unprotect(sealed)
            if len(raw) > MAX_ENVELOPE_BYTES:
                raise ValueError
            envelope = json.loads(raw)
            if not isinstance(envelope, dict) or set(envelope) != {"version", "origin", "pfx", "password"}:
                raise ValueError
            if type(envelope["version"]) is not int or envelope["version"] != 1:
                raise ValueError
            if envelope["origin"] != SINAUTO_ORIGIN:
                raise ValueError
            password = envelope["password"]
            if not isinstance(password, str) or len(password.encode("utf-8")) > MAX_PASSPHRASE_BYTES:
                raise ValueError
            password = decode_passphrase(password.encode("utf-8"))
            pfx = base64.b64decode(envelope["pfx"], validate=True)
            if len(pfx) > MAX_PFX_BYTES:
                raise ValueError
        except Exception:
            raise ClientCertificateError("the workstation client certificate could not be loaded; install it again") from None
        return validate_pkcs12(pfx, password, origin=SINAUTO_ORIGIN)


def load_workstation_client_certificate():
    return WorkstationCertificateStore(
        default_certificate_path(), select_production_crypto_backend(),
    ).load()


def _prompt_password_window(root=None) -> str:
    """Local revealable fields; the password never enters console output."""
    import tkinter as tk
    from tkinter import ttk

    root = root if root is not None else tk.Tk()
    root.title("Certificat SinAuto — mot de passe")
    frame = ttk.Frame(root, padding=18)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="Mot de passe du certificat (.p12)").pack(anchor="w")
    password = ttk.Entry(frame, width=72, show="*", exportselection=False)
    password.pack(fill="x", pady=(4, 12))
    ttk.Label(frame, text="Confirmez le mot de passe").pack(anchor="w")
    confirmation = ttk.Entry(frame, width=72, show="*", exportselection=False)
    confirmation.pack(fill="x", pady=(4, 12))
    visible = tk.BooleanVar(master=root, value=False)

    def reveal():
        mask = "" if visible.get() else "*"
        password.configure(show=mask)
        confirmation.configure(show=mask)

    ttk.Checkbutton(frame, text="Afficher le mot de passe", variable=visible, command=reveal).pack(anchor="w")
    status = ttk.Label(frame, text="Vous pouvez coller le mot de passe avec Ctrl+V.")
    status.pack(anchor="w", pady=12)
    result = []

    def accept(*_args):
        value = password.get()
        if not value:
            status.configure(text="Saisissez le mot de passe.")
        elif value != confirmation.get():
            status.configure(text="Les deux mots de passe ne correspondent pas.")
        else:
            result.append(value)
            root.quit()

    buttons = ttk.Frame(frame)
    buttons.pack(anchor="e")
    ttk.Button(buttons, text="Annuler", command=root.quit).pack(side="left", padx=6)
    ttk.Button(buttons, text="Confirmer", command=accept).pack(side="left")
    root.protocol("WM_DELETE_WINDOW", root.quit)
    root.bind("<Return>", accept)
    root.bind("<Escape>", lambda _event: root.quit())
    password.focus_set()
    try:
        root.mainloop()
    finally:
        root.destroy()
    if not result:
        raise ClientCertificateError("certificate installation cancelled")
    return result[0]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Installer le certificat client SinAuto pour cet utilisateur Windows.")
    parser.add_argument("command", choices=("install", "check"))
    parser.add_argument("p12_path", nargs="?")
    parser.add_argument("--password-window", action="store_true",
                        help="Saisir/coller le mot de passe dans une fenêtre avec une case Afficher.")
    args = parser.parse_args(argv)
    if (args.command == "install") != bool(args.p12_path):
        parser.error("install requires a P12 path; check takes no path")
    if args.password_window and args.command != "install":
        parser.error("--password-window applies only to install")
    try:
        store = WorkstationCertificateStore(default_certificate_path(), select_production_crypto_backend())
        if args.command == "install":
            if not sys.stdin.isatty():
                raise ClientCertificateError("installation requires an interactive terminal")
            pfx = read_protected_file(Path(args.p12_path), label="the source client certificate", max_bytes=MAX_PFX_BYTES)
            if args.password_window:
                password = _prompt_password_window()
            else:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", getpass.GetPassWarning)
                    password = getpass.getpass("Mot de passe du certificat SinAuto : ")
                    confirmation = getpass.getpass("Confirmez le mot de passe : ")
                if password != confirmation:
                    raise ClientCertificateError("the passwords do not match")
            certificate = store.install(pfx, password)
        else:
            certificate = store.load()
            if certificate is None:
                raise ClientCertificateError("no workstation client certificate is installed")
        print("SinAuto client certificate ready")
        print("SHA256=" + certificate.fingerprint_sha256)
        print("EXPIRES=" + certificate.not_after.isoformat())
        print("Restart MCMA Poste Agent after installing or replacing the certificate.")
        return 0
    except ClientCertificateError as exc:
        print("FAIL: " + str(exc), file=sys.stderr)
    except Exception:
        print("FAIL: workstation certificate setup failed", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
