#!/usr/bin/env python3
"""Sync voicestudio-space/ (this repo) -> the Voice Studio Space on HF.

Runs on GitHub Actions with secrets.HF_TOKEN — works around the local machine's
HF token being read-only. Prints a clear verdict for each failure mode:
dead token / read-only token / hardware param rejected.
"""
import os
import shutil
import subprocess
import sys
import tempfile

from huggingface_hub import HfApi

SPACE_ID = "asrithreddi/voicestudio"  # original owner/account -> original URL restored
SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "voicestudio-space")
REF_URL = "https://huggingface.co/spaces/k2-fsa/OmniVoice"


def fail(msg: str):
    print(f"FAIL: {msg}")
    sys.exit(1)


def dig(d, *keys, default=None):
    for k in keys:
        if isinstance(d, dict):
            d = d.get(k)
        else:
            d = getattr(d, k, None)
        if d is None:
            return default
    return d


token = os.environ.get("HF_TOKEN", "").strip()
if not token:
    fail("HF_TOKEN secret is empty")

api = HfApi(token=token)

# 1. probe the token
try:
    who = api.whoami()
except Exception as e:
    fail(f"token invalid or dead (old account?): {e}")
name = dig(who, "name") or dig(who, "id") or "?"
role = dig(who, "auth", "accessToken", "role", default="unknown")
print(f"token OK: {name} (role: {role})")
if role == "read":
    fail("token is READ-ONLY - need a write-role token to create the Space")

# 2. base = clone of the reference Space (proven-good omnivoice/ + requirements)
work = tempfile.mkdtemp()
ref = os.path.join(work, "ref")
subprocess.run(["git", "clone", "--depth", "1", REF_URL, ref], check=True)
shutil.rmtree(os.path.join(ref, ".git"), ignore_errors=True)

# 3. overlay our app + README (the contract-critical parts)
shutil.copy(os.path.join(SRC, "app.py"), os.path.join(ref, "app.py"))
shutil.copy(os.path.join(SRC, "README.md"), os.path.join(ref, "README.md"))

# 4. create the Space (private, ZeroGPU) + upload
try:
    api.create_repo(SPACE_ID, repo_type="space", private=True,
                    space_sdk="gradio", space_hardware="zero-a10g",
                    exist_ok=True)
    print("created with hardware=zero-a10g")
except Exception as e:
    print(f"create_repo(zero-a10g) failed: {e}\nretrying without hardware...")
    try:
        api.create_repo(SPACE_ID, repo_type="space", private=True,
                        space_sdk="gradio", exist_ok=True)
        print("created without hardware (set it in Space settings later)")
    except Exception as e2:
        fail(f"create_repo failed: {e2}")

try:
    api.upload_folder(repo_id=SPACE_ID, folder_path=ref, repo_type="space")
except Exception as e:
    fail(f"upload failed: {e}")

print(f"UPLOADED -> https://huggingface.co/spaces/{SPACE_ID}")
print(f"web       -> https://{SPACE_ID.replace('/', '-')}.hf.space")
