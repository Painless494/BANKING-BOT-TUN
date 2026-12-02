"""Create a NEW backup encryption key. Prints it once and writes nothing to disk.

    python scripts/make_backup_key.py

Store it in TWO places that are NOT the bot's server or its database: for example your password manager and a printed sheet in a safe.
Then set it on the host as BACKUP_ENCRYPTION_KEY. Anyone with the Drive files but not this key cannot read them; anyone who loses this key
loses every backup and archive made with it. The key id shown is not secret: it is written into each encrypted file so the right key is found.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tunbank import archivecrypto as AC  # noqa: E402

k = AC.generate_key()
print("\nBACKUP_ENCRYPTION_KEY=" + k)
print(f"key id (not secret): {AC.key_id(k)}\n")
print("1. Save it in your password manager AND on paper, in two different safe places.")
print("2. Put it in the host's environment as BACKUP_ENCRYPTION_KEY. Never commit it, never paste it in Discord.")
print("3. To rotate later: set the NEW key as BACKUP_ENCRYPTION_KEY and move the old one to BACKUP_ENCRYPTION_KEY_PREVIOUS (old files stay readable).")
