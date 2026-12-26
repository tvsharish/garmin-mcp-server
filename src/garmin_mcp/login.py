"""One-time interactive login (handles MFA). Saves tokens locally and prints a
base64 bundle you can store as the GARMIN_TOKENS_B64 GitHub secret."""
import base64
import getpass
import io
import os
import tarfile
from pathlib import Path

from garminconnect import Garmin

TOKENSTORE = Path(os.environ.get("GARMINTOKENS", "~/.garminconnect")).expanduser()


def main() -> None:
    email = input("Garmin email: ").strip()
    password = getpass.getpass("Garmin password: ")
    g = Garmin(email, password, prompt_mfa=lambda: input("MFA code: ").strip())
    TOKENSTORE.mkdir(parents=True, exist_ok=True)
    # A stale token file would be tried first and fail with 401; force a real credential login.
    for stale in TOKENSTORE.glob("*"):
        if stale.is_file():
            stale.unlink()
    g.login(str(TOKENSTORE))
    print(f"Logged in. Tokens saved to {TOKENSTORE}")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in TOKENSTORE.iterdir():
            tar.add(p, arcname=p.name)
    b64 = base64.b64encode(buf.getvalue()).decode()
    out = TOKENSTORE.parent / "garmin_tokens_b64.txt"
    out.write_text(b64)
    print(f"\nGitHub secret value written to: {out}")
    print("Add it as repository secret GARMIN_TOKENS_B64, then delete that file.")


if __name__ == "__main__":
    main()
