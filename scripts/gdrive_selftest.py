"""Prove the REAL Google Drive account works before relying on it: create folders, upload an encrypted test file, verify its checksum on Drive,
download it, decrypt it, compare, and report the account's free space. Leaves one tiny file in 'TUN Bank Records/selftest'.

    GDRIVE_CLIENT_ID=... GDRIVE_CLIENT_SECRET=... GDRIVE_REFRESH_TOKEN=... BACKUP_ENCRYPTION_KEY=... python scripts/gdrive_selftest.py
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tunbank import archivecrypto as AC  # noqa: E402
from tunbank.gdrive import DriveClient, DriveError  # noqa: E402


async def main() -> int:
    drive = DriveClient.from_env()
    if drive is None:
        print("Set GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET and GDRIVE_REFRESH_TOKEN.")
        return 1
    kid, key = AC.current_key()
    d = Path(tempfile.mkdtemp())
    try:
        src = d / "hello.txt"
        src.write_bytes(b"TUN Bank Drive self-test\n" * 2000)
        enc = AC.encrypt_file(src, d / "t.tbk", key)
        root = os.environ.get("GDRIVE_ROOT_FOLDER", "TUN Bank Records")
        folder = await drive.ensure_folder([root, "selftest"])
        remote = await drive.upload_file(d / "t.tbk", f"selftest-{enc['sha256'][:8]}.tbk", folder, {"kind": "SELFTEST"})
        await drive.verify(remote["id"], enc["bytes"], enc["md5"])
        await drive.download(remote["id"], d / "back.tbk")
        AC.decrypt_file(d / "back.tbk", d / "back.txt", AC.load_keys())
        assert (d / "back.txt").read_bytes() == src.read_bytes()
        q = await drive.quota()
        print("OK: uploaded, checksum verified on Drive, downloaded, decrypted, identical.")
        print("Drive storage:", f"{q['used'] / 1e9:.2f} GB used" + (f" of {q['limit'] / 1e9:.0f} GB ({q['pct']:.1f}%)" if q["limit"] else " (no limit reported)"))
        return 0
    except DriveError as exc:
        print("FAILED:", exc)
        return 1
    finally:
        for p in d.glob("*"):
            p.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
