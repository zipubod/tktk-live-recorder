"""Generate a Telethon StringSession for mtproto mode (run locally, once).

    pip install telethon
    python scripts/make_session.py

Store the printed string ONLY in the GitHub secret TELEGRAM_SESSION_STRING.
It grants full access to that Telegram account - treat it like a password.
"""
import getpass

from telethon.sessions import StringSession
from telethon.sync import TelegramClient

api_id = int(input("api_id: ").strip())
api_hash = getpass.getpass("api_hash: ").strip()
with TelegramClient(StringSession(), api_id, api_hash) as client:
    print("\nTELEGRAM_SESSION_STRING =\n" + client.session.save())
