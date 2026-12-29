"""One ephemeral, pinned TLS invitation on one explicitly selected interface.

There is no HTTP server, web view, broadcast, persistent login, upload operation,
file-name parameter or provider request. The compatibility contract is in
docs/ANDROID.md. This module is imported only when preparing a transfer.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import ipaddress
from pathlib import Path
import re
import secrets
import socket
import ssl
import tempfile
import threading
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from music_vault.core.runtime_policy import RuntimePolicy
from music_vault.phone.manifest import CHUNK, Share

PRIVATE = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
SESSION_SECONDS = 30 * 60
_REQUEST = re.compile(rb"MV1 ([A-Za-z0-9_-]{43}) ([A-Za-z0-9_-]{43}) (manifest|done|[0-9a-f]{64})\n")


@dataclass(frozen=True)
class Interface:
    address: str
    prefix: int

    def allowed(self) -> bool:
        try:
            local = ipaddress.IPv4Interface(f"{self.address}/{self.prefix}")
        except ValueError:
            return False
        return (local.network.prefixlen <= 30
                and local.ip not in (local.network.network_address, local.network.broadcast_address)
                and any(local.network.subnet_of(block) for block in PRIVATE))


def _certificate(address: str) -> tuple[ssl.SSLContext, str]:
    """Use a new key per invitation; the temporary PEM is password protected."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Music Vault")])
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(seconds=SESSION_SECONDS + 300))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(address))]), False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    password = secrets.token_urlsafe(32).encode("ascii")
    with tempfile.TemporaryDirectory(prefix="mv-pair-") as tmp:
        chain = Path(tmp) / "identity.pem"
        with chain.open("xb") as stream:
            stream.write(cert.public_bytes(serialization.Encoding.PEM))
            stream.write(key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.BestAvailableEncryption(password),
            ))
        context.load_cert_chain(str(chain), password=password)
    return context, cert.fingerprint(hashes.SHA256()).hex()


class Session:
    """Run on a worker. Stop can be called on any thread, including during TLS."""

    def __init__(self, share: Share, interface: Interface, policy: RuntimePolicy):
        # Loopback is for isolated protocol tests only, never a UI option.
        if (not policy.background_provider_work_allowed
                or not RuntimePolicy.from_environment().background_provider_work_allowed
                or not (interface.allowed() or interface == Interface("127.0.0.1", 32))):
            raise ValueError("Local sharing unavailable")
        self._share = share
        self._interface = interface
        self._network = ipaddress.ip_network(f"{interface.address}/{interface.prefix}", strict=False)
        self._token = secrets.token_urlsafe(32).encode("ascii")
        self._client: bytes | None = None
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._active: socket.socket | None = None
        self._expires = 0.0
        self._started = False

    def stop(self) -> None:
        self._stopped.set()
        with self._lock:
            if self._active is not None:
                try:
                    # Interrupt Winsock without replacing an in-flight SSLSocket's
                    # OpenSSL state (SSLSocket.shutdown clears it before shutdown).
                    socket.socket.shutdown(self._active, socket.SHUT_RDWR)
                except OSError:
                    pass

    def _open(self) -> bool:
        return not self._stopped.is_set() and time.monotonic() < self._expires

    def _authorize(self, request: bytes) -> str | None:
        match = _REQUEST.fullmatch(request)
        if not match or not secrets.compare_digest(match[1], self._token):
            return None
        command = match[3].decode("ascii")
        if self._client is None:
            if command != "manifest":
                return None
            self._client = match[2]
        return command if secrets.compare_digest(match[2], self._client) else None

    def _command(self, conn: ssl.SSLSocket) -> str | None:
        # One request at a time. Dripping partial headers must not monopolize
        # the only receiver or extend the invitation beyond its deadline.
        deadline = min(self._expires, time.monotonic() + 8.0)
        raw = bytearray()
        while len(raw) < 192 and self._open():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            conn.settimeout(remaining)
            block = conn.recv(192 - len(raw))
            if not block:
                break
            raw.extend(block)
            if b"\n" in block:
                conn.settimeout(8.0)
                return self._authorize(bytes(raw))
        return None

    def _serve(self, conn: ssl.SSLSocket, notify: Callable[[str, object], None]) -> bool:
        while self._open():
            cmd = self._command(conn)
            if cmd is None or not self._open():
                break
            if cmd == "manifest":
                notify("paired", None)
                body = self._share.manifest
                conn.sendall(f"MV1 {len(body)}\n".encode("ascii") + body)
                return False  # no idle connection while the listener reviews
            if cmd == "done":
                conn.sendall(b"MV1 0\n")
                return True
            blob = self._share.blobs.get(cmd)
            if blob is None:
                break
            with blob.reader() as stream:
                remaining = blob.size
                conn.sendall(f"MV1 {remaining}\n".encode("ascii"))
                while remaining:
                    if not self._open():
                        return False
                    block = stream.read(min(CHUNK, remaining))
                    if not block:
                        raise OSError("Transfer interrupted")
                    conn.sendall(block)
                    remaining -= len(block)
                    notify("sent", len(block))
        return False

    def run(self, notify: Callable[[str, object], None]) -> None:
        with self._lock:
            if self._started:
                raise RuntimeError("Invitation already used")
            self._started = True
        address = self._interface.address
        context, pin = _certificate(address)
        if self._stopped.is_set():
            return
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind((address, 0))
            listener.listen(3)
            listener.settimeout(0.25)
            self._expires = time.monotonic() + SESSION_SECONDS
            invitation = f"mv1:{address}:{listener.getsockname()[1]}:{pin}:{self._token.decode('ascii')}"
            notify("ready", (invitation, self._expires))
            while self._open():
                try:
                    raw, peer = listener.accept()
                except TimeoutError:
                    continue
                with raw:
                    if ipaddress.ip_address(peer[0]) not in self._network or not self._open():
                        continue
                    raw.settimeout(0.5)
                    try:
                        with context.wrap_socket(raw, server_side=True, do_handshake_on_connect=False) as conn:
                            with self._lock:
                                if not self._open():
                                    return
                                self._active = conn
                            handshake_until = time.monotonic() + 6.0
                            while self._open() and time.monotonic() < handshake_until:
                                try:
                                    conn.do_handshake()
                                    break
                                except TimeoutError:
                                    continue
                            else:
                                continue
                            conn.settimeout(8.0)
                            if self._serve(conn, notify):
                                notify("complete", None)
                                return
                    except OSError:
                        # Reject bad handshakes, dropped connections or changed
                        # files without logging any payload, token or location.
                        continue
                    finally:
                        with self._lock:
                            self._active = None
        if not self._stopped.is_set():
            notify("expired", None)
