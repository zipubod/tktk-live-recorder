"""Print chat ids the bot has recently seen (send the bot a message / add it to the channel first).

    TELEGRAM_BOT_TOKEN=123:abc python scripts/get_chat_id.py
"""
import os

import requests

token = os.environ["TELEGRAM_BOT_TOKEN"]
data = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20).json()
seen = {}
for update in data.get("result", []):
    for key in ("message", "channel_post", "my_chat_member"):
        chat = (update.get(key) or {}).get("chat")
        if chat:
            seen[chat["id"]] = chat.get("title") or chat.get("username") or chat.get("first_name")
for chat_id, name in seen.items():
    print(chat_id, name)
if not seen:
    print("No updates yet: post something in the chat/channel (bot must be admin in channels).")
