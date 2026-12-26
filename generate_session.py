# generate_session.py
import asyncio
import os

from dotenv import load_dotenv

# Pyrogram expects an event loop at import; Python 3.14+ no longer makes one
asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import Client  # noqa: E402

load_dotenv()

API_ID = int(os.getenv("TELEGRAM_API_ID"))
API_HASH = os.getenv("TELEGRAM_API_HASH")

print("Initializing Pyrogram to generate session string...")
app = Client("netradrive_temp", api_id=API_ID, api_hash=API_HASH)

with app:
    session_string = app.export_session_string()
    print("\n--- COPY THE STRING BELOW ---")
    print(session_string)
    print("-----------------------------\n")
    print("Add this string to your .env file as TELEGRAM_SESSION_STRING.")
