# Bundled third-party dependency

This directory carries an unmodified distribution wheel for the optional
Emby remote-control WebSocket client.  `embyToLocalPlayer` is not the upstream
`websocket-client` project; the wheel is only a fallback for installations
where the user has not installed that dependency separately.

- Package/version: `websocket-client==1.8.0`
- Wheel: `websocket_client-1.8.0-py3-none-any.whl`
- Source (official PyPI file):
  <https://files.pythonhosted.org/packages/5a/84/44687a29792a70e111c5c477230a72c4b957d88d16141199bf9acb7537a3/websocket_client-1.8.0-py3-none-any.whl>
- PyPI release metadata: <https://pypi.org/project/websocket-client/1.8.0/>
- SHA256:
  `17b44cc997f5c498e809b22cdf2d9c7a9e71c02c8cc2b6c56e7c2d1239bfa526`
- License: Apache-2.0 (the original license text is included in the wheel at
  `websocket_client-1.8.0.dist-info/LICENSE`; the metadata declares
  `License: Apache-2.0`).

The runtime verifies this exact SHA256 before adding the wheel to `sys.path`.
It never installs the wheel, runs package scripts, or downloads anything at
runtime.  A normal system/user `websocket-client` import remains preferred.

The current Windows beta bundles CPython 3.9 x86 wheels for CloudDrive2
(`grpcio`, `protobuf` and `typing-extensions`). HTTP requests use the Python
standard library. `utils/dependency_bootstrap.py` verifies the three wheels and
extracts them into a private cache on first launch. Its manifest holds the exact
filenames and SHA-256 digests. Keep this generated cache out of source packages.

## Upgrading

Do not edit a wheel by hand.  To update one, download the matching CPython 3.9 x86 or pure Python wheel
for the intended version directly from the matching official PyPI release,
verify it with `Get-FileHash -Algorithm SHA256` (or `hashlib.sha256`), replace
the file unchanged, and update the filename, digest mapping in
`utils/dependency_bootstrap.py`, tests, and this note.  Keep `requirements.txt`
pinned to the same version until the replacement has been reviewed.
