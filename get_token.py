"""Log in as a test user and copy the token to the clipboard (testing only)."""
import getpass
import os
import subprocess

import httpx
from dotenv import load_dotenv

load_dotenv()

response = httpx.post(
    os.environ["SUPABASE_URL"].rstrip("/") + "/auth/v1/token",
    params={"grant_type": "password"},
    headers={"apikey": os.environ["SUPABASE_PUBLISHABLE_KEY"]},
    json={"email": input("Test user email: ").strip(),
          "password": getpass.getpass("Test user password: ")},
    timeout=10,
)
if response.status_code != 200:
    raise SystemExit(f"Login failed: {response.text}")

subprocess.run("clip", input=response.json()["access_token"], text=True, check=True)
print("Token copied. Paste it into Authorize on the /docs page.")