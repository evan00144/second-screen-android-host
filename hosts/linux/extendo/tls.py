"""TLS identity for Wi-Fi connections: a self-signed EC certificate, pinned by devices.

Devices trust the certificate by its SHA-256 fingerprint, learned during PIN
pairing, so no CA or hostname is involved. The key never leaves
$XDG_CONFIG_HOME/extendo/tls/ (mode 0700/0600).
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import socket
import ssl
import subprocess
from pathlib import Path
from typing import Optional

from .config import default_path

log = logging.getLogger(__name__)


class TlsUnavailable(RuntimeError):
    pass


def tls_dir() -> Path:
    return default_path().parent / "tls"


def _generate(cert: Path, key: Path) -> None:
    openssl = shutil.which("openssl")
    if openssl is None:
        raise TlsUnavailable("openssl not found (sudo apt install openssl)")
    cert.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(cert.parent, 0o700)
    temporary_key, temporary_cert = key.with_name(key.name + ".tmp"), cert.with_name(cert.name + ".tmp")
    subject = f"/CN=Extendo host {socket.gethostname()[:40]}"
    old_umask = os.umask(0o077)
    try:
        result = subprocess.run(
            [openssl, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
             "-nodes", "-days", "36500", "-subj", subject, "-sha256",
             "-keyout", str(temporary_key), "-out", str(temporary_cert)],
            capture_output=True, text=True, timeout=30)
    finally:
        os.umask(old_umask)
    if result.returncode != 0:
        raise TlsUnavailable(f"openssl failed: {result.stderr.strip()[-300:]}")
    temporary_key.replace(key)
    temporary_cert.replace(cert)
    log.info("created the Wi-Fi TLS certificate in %s", cert.parent)


class TlsIdentity:
    def __init__(self, directory: Optional[Path] = None) -> None:
        directory = directory or tls_dir()
        self.cert_path = directory / "host.crt"
        self.key_path = directory / "host.key"
        if not (self.cert_path.is_file() and self.key_path.is_file()):
            _generate(self.cert_path, self.key_path)
        der = ssl.PEM_cert_to_DER_cert(self.cert_path.read_text())
        self.fingerprint = hashlib.sha256(der).digest()
        self._context: Optional[ssl.SSLContext] = None

    @property
    def fingerprint_hex(self) -> str:
        return self.fingerprint.hex()

    def server_context(self) -> ssl.SSLContext:
        if self._context is not None:
            return self._context
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.cert_path, self.key_path)
        # Sessions are long-lived and reconnects are rare; tickets only add traffic.
        context.num_tickets = 0
        self._context = context
        return context
