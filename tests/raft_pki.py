"""Throwaway certificate authorities for the Raft transport tests."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from tenir_governance.operations.raft_transport import RaftNodeCredentials, raft_node_uri


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _usage(*, authority: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=True, content_commitment=False, key_encipherment=False,
        data_encipherment=False, key_agreement=False, key_cert_sign=authority, crl_sign=authority,
        encipher_only=False, decipher_only=False,
    )


def _write(path, data: bytes) -> str:
    path = os.fspath(path)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
        handle.write(data)
    os.chmod(path, 0o600)
    return path


class Authority:
    """A self-signed authority that issues member certificates."""

    def __init__(self, common_name: str = "raft test authority"):
        self.key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.now(timezone.utc)
        public = self.key.public_key()
        self.certificate = (
            x509.CertificateBuilder()
            .subject_name(_name(common_name)).issuer_name(_name(common_name))
            .public_key(public).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(_usage(authority=True), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
            .sign(self.key, hashes.SHA256())
        )

    def pem(self) -> bytes:
        return self.certificate.public_bytes(serialization.Encoding.PEM)

    def issue(self, uris, *, lifetime=timedelta(days=1), age=timedelta(minutes=5),
              authority_certificate=False):
        """Return (certificate, key) for the given URI names."""
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.now(timezone.utc)
        builder = (
            x509.CertificateBuilder()
            .subject_name(_name("raft member")).issuer_name(self.certificate.subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - age).not_valid_after(now - age + lifetime)
            .add_extension(x509.BasicConstraints(ca=authority_certificate, path_length=None), critical=True)
            .add_extension(_usage(authority=authority_certificate), critical=True)
            .add_extension(x509.ExtendedKeyUsage([
                ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH,
            ]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), critical=False)
        )
        if uris:
            builder = builder.add_extension(x509.SubjectAlternativeName(
                [x509.UniformResourceIdentifier(uri) for uri in uris],
            ), critical=False)
        return builder.sign(self.key, hashes.SHA256()), key


def fingerprint(certificate: x509.Certificate) -> str:
    return certificate.fingerprint(hashes.SHA256()).hex()


class ClusterPKI:
    """Credential files of the members of one cluster, one directory each."""

    def __init__(self, directory, cluster_id: str = "test-cluster", authority: Authority | None = None):
        self.directory = os.fspath(directory)
        self.cluster_id = cluster_id
        self.authority = authority or Authority()
        self.certificates: dict[str, x509.Certificate] = {}

    def _folder(self, node_id: str) -> str:
        folder = os.path.join(self.directory, node_id.replace(":", "_").replace("[", "").replace("]", ""))
        os.makedirs(folder, exist_ok=True)
        return folder

    def credentials(self, node_id: str, *, authority: Authority | None = None, trusted=None,
                    uris=None, revoked=(), passphrase: bytes | None = None, **options) -> RaftNodeCredentials:
        """Issue a certificate for a member and (re)write its credential files."""
        folder = self._folder(node_id)
        issuer = authority or self.authority
        if uris is None:
            uris = [raft_node_uri(self.cluster_id, node_id)]
        certificate, key = issuer.issue(uris, **options)
        self.certificates[node_id] = certificate
        _write(os.path.join(folder, "node.pem"), certificate.public_bytes(serialization.Encoding.PEM))
        _write(os.path.join(folder, "node.key"), key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(passphrase) if passphrase
            else serialization.NoEncryption(),
        ))
        self.trust(node_id, trusted or [self.authority])
        self.revoke(node_id, revoked)
        return self.files(node_id)

    def files(self, node_id: str) -> RaftNodeCredentials:
        """The credential files of a member, as they are now."""
        folder = self._folder(node_id)
        return RaftNodeCredentials(
            cluster_id=self.cluster_id,
            certificate_file=os.path.join(folder, "node.pem"),
            private_key_file=os.path.join(folder, "node.key"),
            trust_bundle_file=os.path.join(folder, "trust.pem"),
            revoked_certificates_file=os.path.join(folder, "revoked.txt"),
        )

    def trust(self, node_id: str, authorities) -> None:
        _write(os.path.join(self._folder(node_id), "trust.pem"), b"".join(a.pem() for a in authorities))

    def revoke(self, node_id: str, fingerprints) -> None:
        _write(
            os.path.join(self._folder(node_id), "revoked.txt"),
            "".join(f"{item}\n" for item in fingerprints).encode("ascii"),
        )
