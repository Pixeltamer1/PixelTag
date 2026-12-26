"""PixelTag provenance engine: Ed25519-signed ownership manifests.

A manifest records who signed an image, when, and the SHA-256 of its picture data.
It is signed with the user's private key and stored in the metadata, so later
changes to the picture or to the manifest can be detected.

What a valid signature proves: the holder of that key signed this exact picture.
It does not prove who that person is. Anyone can sign with a key of their own and
type any name, so compare the fingerprint with one the creator has published.

Signed bytes: the manifest as JSON with sorted keys, no spaces, UTF-8.
"pixel_sha256" is metadata_engine.image_fingerprint(): the stored picture data with
its dimensions, bit depth and colour information. Stored data is hashed rather than
decoded pixels because JPEG decoders round differently between versions, which would
make untouched images look tampered. Saving the picture again in another program
therefore counts as a change, even at maximum quality.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import metadata_engine as engine

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    AVAILABLE = True
except ImportError:  # tagging still works; signing and verifying are switched off
    AVAILABLE = False

SCHEMA = "PixelTag-Provenance-v1"
KEY_FILE_NAME = "pixeltag_private.pem"

INTACT, TAMPERED, UNSIGNED, UNCHECKED = "SIGNED & INTACT", "TAMPERED", "UNSIGNED", "NOT CHECKED"

_FIELDS = {"schema": str, "creator": str, "copyright": str, "website": str, "ai_opt_out": bool,
           "pixel_sha256": str, "timestamp_utc": str, "public_key_fp": str}


class ProvenanceError(Exception):
    """A key problem; the message is safe to show to users."""


# --------------------------------------------------------------------------
# Keys
# --------------------------------------------------------------------------

def _raw(public_key) -> bytes:
    return public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def fingerprint(public_key: bytes) -> str:
    """Short SHA-256 fingerprint of a raw 32-byte public key, e.g. "3F9A-01BC-77D2-E410"."""
    digest = hashlib.sha256(public_key).hexdigest()[:16].upper()
    return "-".join(digest[i:i + 4] for i in range(0, 16, 4))


def load_public_key(path) -> bytes:
    """Read an exported public key file and return the raw key for verify_file()."""
    try:
        key = serialization.load_pem_public_key(Path(path).read_bytes())
    except ValueError as exc:
        raise ProvenanceError("That file is not a public key.") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise ProvenanceError("That file is not an Ed25519 public key.")
    return _raw(key)


class Signer:
    """The user's signing identity."""

    def __init__(self, private_key):
        self._key = private_key
        self.public_key = _raw(private_key.public_key())
        self.fingerprint = fingerprint(self.public_key)

    @classmethod
    def load(cls, folder) -> "Signer | None":
        """Load the existing key, or return None if there is none yet."""
        path = Path(folder) / KEY_FILE_NAME
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return None
        try:
            key = serialization.load_pem_private_key(data, password=None)
        except (ValueError, TypeError) as exc:
            key, cause = None, exc
        else:
            cause = None
        if not isinstance(key, Ed25519PrivateKey):
            # Never replace it: a new key would be a new identity.
            raise ProvenanceError(f"The signing key is damaged. Restore it from a backup: {path}") from cause
        return cls(key)

    @classmethod
    def load_or_create(cls, folder) -> "Signer":
        signer = cls.load(folder)
        if signer:
            return signer
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        path = folder / KEY_FILE_NAME
        try:  # "exclusive" mode: a key that appeared meanwhile is never overwritten
            handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return cls.load_or_create(folder)
        try:
            with os.fdopen(handle, "wb") as fh:
                fh.write(pem)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return cls(key)

    def export_public_key(self, path):
        """Write the public key as PEM. Refuses to replace a private key file."""
        path = Path(path)
        if path.exists() and b"PRIVATE KEY" in path.read_bytes()[:4096]:
            raise ProvenanceError("That file holds a private key. Choose another name.")
        path.write_bytes(self._key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))

    def sign(self, own: engine.Ownership, pixel_sha256: str) -> str:
        """Return the signed envelope to embed. Pass this method to engine.protect_file()."""
        own = own.cleaned()
        manifest = {
            "schema": SCHEMA,
            "creator": own.creator,
            "copyright": own.copyright,
            "website": own.website,
            "ai_opt_out": own.ai_opt_out,
            "pixel_sha256": pixel_sha256,
            "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "public_key_fp": self.fingerprint,
        }
        return json.dumps({
            "manifest": manifest,
            "algorithm": "Ed25519",
            "public_key": base64.b64encode(self.public_key).decode(),
            "signature": base64.b64encode(self._key.sign(_canonical(manifest))).decode(),
        }, separators=(",", ":"))  # pure ASCII, so no tool can mangle its encoding


# --------------------------------------------------------------------------
# Verifying
# --------------------------------------------------------------------------

def _canonical(manifest: dict) -> bytes:
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


@dataclass
class Verdict:
    status: str               # INTACT, TAMPERED, UNSIGNED or UNCHECKED
    detail: str
    pixel_sha256: str         # of the image as it is now
    manifest: dict | None = None
    public_key: bytes = b""
    signature: str = ""
    trusted: bool = False     # signed with the key the caller expected
    tags_differ: bool = False  # the readable tags no longer match the signed ones

    def to_text(self) -> str:
        rows = [("Verdict", self.status), ("Detail", self.detail), ("Current SHA-256", self.pixel_sha256)]
        if self.manifest:
            m = self.manifest
            rows += [("Signed SHA-256", m["pixel_sha256"]), ("Signed at (UTC)", m["timestamp_utc"]),
                     ("Signed creator", m["creator"] or "not set"),
                     ("Signed copyright", m["copyright"] or "not set"),
                     ("Signed website", m["website"] or "not set"),
                     ("Signed AI opt-out", "yes" if m["ai_opt_out"] else "no"),
                     ("Key fingerprint", m["public_key_fp"]),
                     ("Public key", base64.b64encode(self.public_key).decode()),
                     ("Signature", self.signature)]
        return "PROVENANCE\n" + "".join(f"  {name:<17}  {value}\n" for name, value in rows)


def _open_envelope(text: str) -> tuple:
    """Return (manifest, public_key, signature_text, signature); raise ValueError if malformed."""
    try:
        envelope = json.loads(text)
        manifest = envelope["manifest"]
        key = base64.b64decode(envelope["public_key"], validate=True)
        signature = base64.b64decode(envelope["signature"], validate=True)
    except (KeyError, TypeError, binascii.Error, RecursionError) as exc:
        raise ValueError("malformed envelope") from exc
    if (not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA
            or any(type(manifest.get(name)) is not kind for name, kind in _FIELDS.items())
            or len(key) != 32 or len(signature) != 64):
        raise ValueError("malformed manifest")
    return manifest, key, envelope["signature"], signature


def _judge(text: str, current: str, expected_key: bytes | None) -> Verdict:
    try:
        manifest, key, signature_text, signature = _open_envelope(text)
        signed = _canonical(manifest)
    except ValueError:
        return Verdict(TAMPERED, "The signed manifest is damaged or not a known version.", current)

    verdict = Verdict(TAMPERED, "", current, manifest, key, signature_text, trusted=key == expected_key)
    try:
        Ed25519PublicKey.from_public_bytes(key).verify(signature, signed)
        valid = manifest["public_key_fp"] == fingerprint(key)
    except (InvalidSignature, ValueError):
        valid = False
    if not valid:
        verdict.trusted = False
        verdict.detail = "The signature is not valid. The manifest was altered after signing."
    elif manifest["pixel_sha256"] != current:
        verdict.detail = "The image was edited or saved again after signing."
    else:
        verdict.status = INTACT
        verdict.detail = "Valid signature. The image is unchanged since signing."
    return verdict


def verify_bytes(data: bytes, expected_key: bytes | None = None) -> Verdict:
    """Check an image. expected_key is the raw public key to compare the signer with."""
    current = engine.image_fingerprint(data)
    envelopes = list(dict.fromkeys(engine.read_manifests(data)))
    if not envelopes:
        return Verdict(UNSIGNED, "No cryptographic signature in this file.", current)
    if not AVAILABLE:
        return Verdict(UNCHECKED, "Signature found. Install cryptography to check it.", current)
    # PNG carries two copies. One surviving valid copy is still full proof.
    verdicts = [_judge(text, current, expected_key) for text in envelopes]
    return next((v for v in verdicts if v.status == INTACT),
                next((v for v in verdicts if v.manifest), verdicts[0]))


def verify_file(path, expected_key: bytes | None = None, report: engine.Report | None = None) -> Verdict:
    """Check a file, and optionally that the tags in `report` still match the signed ones."""
    verdict = verify_bytes(Path(path).read_bytes(), expected_key)
    if verdict.status == INTACT and report:
        signed = verdict.manifest
        verdict.tags_differ = any(signed[name] and signed[name] != getattr(report, name)
                                  for name in ("creator", "copyright", "website"))
        if verdict.tags_differ:
            verdict.detail = "Image unchanged, but its visible tags differ from the signed ones."
    return verdict
