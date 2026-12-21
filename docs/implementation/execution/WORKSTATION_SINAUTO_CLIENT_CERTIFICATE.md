# SinAuto client certificate on a Windows workstation

`ERR_BAD_SSL_CLIENT_AUTH_CERT` means the automated browser cannot complete
SinAuto's TLS client authentication. Saved cookies and OTP do not carry
the TLS private key. The central notification browser and workstation
browsers each need access to an agency-authorized client certificate.

The public `mcma-ca.crt` used for the runner-to-central connection is
different from SinAuto's private `.p12` client bundle.

## Enrollment

Quit MCMA Poste Agent. Run these commands in PowerShell as the Windows
user who runs the application (not a different administrator account).
Place the original authorized bundle at `Downloads\sinauto-client.p12`.

```powershell
$RunnerDir = Join-Path $env:LOCALAPPDATA "Programs\MCMA Runner\app"
Set-Location -LiteralPath $RunnerDir

& ".\.venv\Scripts\python.exe" -m mcma.app.workstation_runner.client_certificate install "$env:USERPROFILE\Downloads\sinauto-client.p12"
if ($LASTEXITCODE -ne 0) { throw "Certificate enrollment failed." }

& ".\.venv\Scripts\python.exe" -m mcma.app.workstation_runner.client_certificate check
```

Enter the P12 password twice at the hidden prompts. It is never a command
argument, environment value, plaintext password file, or platform upload.
For a long password, append `--password-window` to the install command.
A local window accepts paste and has an **Afficher le mot de passe**
checkbox. Both fields start masked; revealing them affects only this
window and does not echo the password to PowerShell.
Output contains only the certificate fingerprint and expiry. Compare them
with the agency's certificate, then restart the runner.

## Storage and scope

The P12 and password are encrypted together with DPAPI CURRENT_USER in
`%LOCALAPPDATA%\MCMA Runner\sinauto-client.bin`. Installation validates
the client-auth usage, key, password and current certificate dates before
an atomic replacement. Loading validates them again at runner startup.
Corruption, wrong-user decryption and expired certificates refuse startup
with a fixed visible error. Missing enrollment preserves the previous
no-certificate behavior for installations that have not enrolled yet.

The original P12 is not altered. Retain it according to agency policy;
keep it out of Git, messages, test fixtures and application uploads.

The validated certificate is bound to `https://sinauto.mamda-mcma.ma`
only, using the same browser wrapper as central notifications. Each
runner operation receives a task-local binding: agent login, saved-session
verification, DRY_RUN, the supervised canary and notification login/OTP.
Every context retains its existing route guard, TLS verification, final
action blocks and browser-operation ownership. No write gate is changed.

Playwright protocol debugging and outbound proxy environment variables
are refused when the certificate is used. Rotation takes effect on restart.
Re-run `install` to replace a certificate; pairing and saved portal sessions
are separate and are not removed by certificate installation.

## Verification

Verify the encrypted enrollment with `check`, restart the runner, confirm
the intended MCMA account reaches Prêt, then create a fresh DRY_RUN.
`PORTAL_READ_FAILED` is generic: a certificate fix removes the TLS blocker
but does not prove the portal search, identity extraction or network
contracts match the current site. An unsuccessful DRY_RUN must still be
diagnosed before enabling any canary execution.

There is a separate known identity-read limitation: plans relying on an
insurer reference cannot currently be confirmed by `observe_identity`,
which reads the registration and SinAuto ID but always returns
`insurer_reference=None`. Confirm the real portal's reference field and
implement its reviewed read mapping before testing such dossiers. Do not
remove the expected reference or substitute a Wexia claim ID to bypass
that check.

Central-server deployment is unnecessary for this workstation-only fix.
The real agency P12 is installed only on authorized workstations; tests
use newly generated, disposable certificates and never contact SinAuto.
