"""Compress + encrypt (and the reverse) for backups and archives, streaming, so a big file never has to fit in memory.

File format ("TBK1"):   header | chunk | chunk | ... | final chunk
  header = magic(5) + key_id(8, ascii) + chunk_size(4) + nonce_prefix(8)          (the header is also authenticated)
  chunk  = length(4) + AES-256-GCM(ciphertext + 16-byte tag)
  nonce  = nonce_prefix + chunk counter (4 bytes);  associated data = header + counter + final-flag
The counter and the final flag are authenticated, so a reordered, dropped, duplicated or truncated chunk, a wrong key and a flipped bit are
all detected. The content is gzip-compressed first. The key is NEVER stored in the file: only an id (the first 8 hex digits of its SHA-256).
"""
from __future__ import annotations

import base64
import hashlib
import os
import secrets
import struct
import zlib
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"TBK1\n"
CHUNK = 1024 * 1024
TAG = 16


class CryptoError(Exception):
    """Safe to show: never contains key material."""


def generate_key() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()


def _raw(key: str) -> bytes:
    try:
        k = base64.urlsafe_b64decode(key.strip() + "=" * (-len(key.strip()) % 4))
    except Exception as exc:  # noqa: BLE001
        raise CryptoError("the backup encryption key is not valid base64") from exc
    if len(k) != 32:
        raise CryptoError("the backup encryption key must be 32 bytes (use scripts/make_backup_key.py)")
    return k


def key_id(key: str) -> str:
    return hashlib.sha256(_raw(key)).hexdigest()[:8]


def load_keys(env=None) -> dict:
    """{key_id: key}. BACKUP_ENCRYPTION_KEY is the current key; BACKUP_ENCRYPTION_KEY_PREVIOUS (comma separated) are old keys kept so older
    files can still be opened after a rotation."""
    env = env if env is not None else os.environ
    out = {}
    for k in [env.get("BACKUP_ENCRYPTION_KEY", "")] + [x for x in env.get("BACKUP_ENCRYPTION_KEY_PREVIOUS", "").split(",")]:
        if k.strip():
            out[key_id(k)] = k.strip()
    return out


def current_key(env=None) -> tuple[str, str]:
    env = env if env is not None else os.environ
    k = env.get("BACKUP_ENCRYPTION_KEY", "").strip()
    if not k:
        raise CryptoError("BACKUP_ENCRYPTION_KEY is not set: nothing can be encrypted, so no backup is made")
    return key_id(k), k


def _hash_file(path: Path, algo: str) -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(CHUNK), b""):
            h.update(b)
    return h.hexdigest()


def encrypt_file(src: Path, dst: Path, key: str) -> dict:
    """gzip + encrypt src into dst. Returns sizes and hashes: plain_sha256 (of src), sha256 and md5 (of the encrypted file as stored)."""
    raw, kid = _raw(key), key_id(key)
    aes = AESGCM(raw)
    prefix = secrets.token_bytes(8)
    header = MAGIC + kid.encode() + struct.pack(">I", CHUNK) + prefix
    comp = zlib.compressobj(6, zlib.DEFLATED, 31)
    plain_h, out_h, out_md5 = hashlib.sha256(), hashlib.sha256(), hashlib.md5()                     # noqa: S324 - Drive reports md5 for checking uploads
    plain_n = out_n = counter = 0
    buf = b""

    def emit(f, data: bytes, final: bool):
        nonlocal counter, out_n
        ct = aes.encrypt(prefix + struct.pack(">I", counter), data, header + struct.pack(">I", counter) + (b"\x01" if final else b"\x00"))
        rec = struct.pack(">I", len(ct)) + ct
        f.write(rec)
        out_h.update(rec)
        out_md5.update(rec)
        out_n += len(rec)
        counter += 1

    tmp = dst.with_suffix(dst.suffix + ".partial")
    with open(src, "rb") as fin, open(tmp, "wb") as fout:
        fout.write(header)
        out_h.update(header)
        out_md5.update(header)
        out_n += len(header)
        while True:
            block = fin.read(CHUNK)
            if not block:
                break
            plain_n += len(block)
            plain_h.update(block)
            buf += comp.compress(block)
            while len(buf) > CHUNK:
                emit(fout, buf[:CHUNK], False)
                buf = buf[CHUNK:]
        buf += comp.flush()
        while len(buf) > CHUNK:
            emit(fout, buf[:CHUNK], False)
            buf = buf[CHUNK:]
        emit(fout, buf, True)                                    # the final chunk always exists and is flagged
        fout.flush()
        os.fsync(fout.fileno())
    os.replace(tmp, dst)
    return {"plain_bytes": plain_n, "bytes": out_n, "plain_sha256": plain_h.hexdigest(), "sha256": out_h.hexdigest(), "md5": out_md5.hexdigest(), "key_id": kid}


def decrypt_blocks(src: Path, keys: dict):
    """Yield the decrypted, decompressed content block by block, verifying every chunk and the end of the stream as it goes. A problem
    raises CryptoError (so a caller that has been writing a file must discard it)."""
    with open(src, "rb") as fin:
        header = fin.read(len(MAGIC) + 8 + 4 + 8)
        if len(header) < len(MAGIC) + 20 or not header.startswith(MAGIC):
            raise CryptoError("this is not a TUN Bank encrypted file")
        kid = header[len(MAGIC):len(MAGIC) + 8].decode(errors="replace")
        if kid not in keys:
            raise CryptoError(f"no key with id {kid} is available (key id is not a secret; set BACKUP_ENCRYPTION_KEY or BACKUP_ENCRYPTION_KEY_PREVIOUS)")
        aes = AESGCM(_raw(keys[kid]))
        prefix = header[-8:]
        decomp = zlib.decompressobj(31)
        counter, final_seen = 0, False
        while True:
            head = fin.read(4)
            if not head:
                break
            if final_seen:
                raise CryptoError("data follows the final chunk: the file was altered")
            if len(head) < 4:
                raise CryptoError("the file is truncated")
            (length,) = struct.unpack(">I", head)
            ct = fin.read(length)
            if len(ct) != length or length < TAG:
                raise CryptoError("the file is truncated")
            nonce = prefix + struct.pack(">I", counter)
            aad_base = header + struct.pack(">I", counter)
            try:
                data = aes.decrypt(nonce, ct, aad_base + b"\x00")
            except InvalidTag:
                try:
                    data = aes.decrypt(nonce, ct, aad_base + b"\x01")
                    final_seen = True
                except InvalidTag:
                    raise CryptoError("wrong key, or the file is corrupted or has been tampered with") from None
            out = decomp.decompress(data)
            if out:
                yield out
            counter += 1
        if not final_seen:
            raise CryptoError("the file is truncated: its final chunk is missing")
        tail = decomp.flush()
        if tail:
            yield tail
        if not decomp.eof:
            raise CryptoError("the compressed data is incomplete")


def decrypt_file(src: Path, dst: Path, keys: dict) -> dict:
    """Decrypt + decompress src into dst. Nothing is left at dst unless every chunk verified."""
    tmp = dst.with_suffix(dst.suffix + ".partial")
    plain_h, n = hashlib.sha256(), 0
    try:
        with open(tmp, "wb") as fout:
            for block in decrypt_blocks(src, keys):
                fout.write(block)
                plain_h.update(block)
                n += len(block)
        os.replace(tmp, dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    with open(src, "rb") as f:
        kid = f.read(len(MAGIC) + 8)[len(MAGIC):].decode(errors="replace")
    return {"plain_bytes": n, "plain_sha256": plain_h.hexdigest(), "key_id": kid}


def verify_file(src: Path, keys: dict) -> dict:
    """Prove a file decrypts and decompresses completely, WITHOUT writing the content anywhere. Returns its plain size and sha256."""
    plain_h, n = hashlib.sha256(), 0
    for block in decrypt_blocks(src, keys):
        plain_h.update(block)
        n += len(block)
    return {"plain_bytes": n, "plain_sha256": plain_h.hexdigest()}


def file_md5(path: Path) -> str:
    return _hash_file(path, "md5")


def file_sha256(path: Path) -> str:
    return _hash_file(path, "sha256")
