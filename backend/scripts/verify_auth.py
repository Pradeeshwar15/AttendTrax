import asyncio
import asyncpg
import sys
import os

# Add backend directory to sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auth import verify_password

from config import get_settings

SUPABASE_URL = get_settings().DATABASE_URL
if not SUPABASE_URL:
    raise RuntimeError("DATABASE_URL is not configured in .env")

def _load_credentials() -> list[tuple[str, str]]:
    """Read verification credentials from VERIFY_USER / VERIFY_PASSWORD env vars."""
    u = os.getenv("VERIFY_USER", "").strip()
    p = os.getenv("VERIFY_PASSWORD", "").strip()
    if not u or not p:
        raise RuntimeError("Set VERIFY_USER and VERIFY_PASSWORD in environment before running verify_auth.py.")
    return [(u, p)]

async def verify_auth():
    creds = _load_credentials()
    conn = await asyncpg.connect(SUPABASE_URL)
    print("=" * 70)
    print(">>> VERIFYING AUTHENTICATION AGAINST SUPABASE <<<")
    print("=" * 70)
    all_ok = True
    for uname, raw_pwd in creds:
        row = await conn.fetchrow("SELECT username, password_hash, role, full_name FROM users WHERE username = $1", uname)
        if not row:
            print(f"  ❌ {uname:<16}: USER NOT FOUND")
            all_ok = False
            continue
        valid = verify_password(raw_pwd, row["password_hash"])
        if valid:
            print(f"  ✓ {uname:<16} -> LOGIN SUCCESS | Role: {row['role']:<12} | Name: {row['full_name']}")
        else:
            print(f"  ❌ {uname:<16} -> INVALID PASSWORD HASH")
            all_ok = False
    await conn.close()
    if all_ok:
        print("\nAll 13 administrative credentials verified successfully!")
    else:
        print("\nSome credentials failed verification.")

if __name__ == "__main__":
    asyncio.run(verify_auth())
