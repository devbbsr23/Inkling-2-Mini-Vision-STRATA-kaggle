"""Pre-push scan: forbidden file names + credential-looking text in every tracked/untracked-not-ignored file. Prints file:line and rule only, never the value.
Usage: python tools/scan_secrets.py        (exit code 1 on any finding)"""
import re, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FORBID_NAMES = re.compile(r"(^|/)(api_key[^/]*\.txt|auth\.json|\.env[^/]*|id_(rsa|ed25519)[^/]*|[^/]*\.(db|db-wal|db-shm|sqlite3?|pem|key|tar\.gz|zip))$", re.I)
ALLOWED_NAMES = re.compile(r"api_key_view_command_for_me\.txt\.example$")
RULES = {
    "private_key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "openai_sk": r"\bsk-[A-Za-z0-9_\-]{20,}",
    "github_token": r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}",
    "aws_key": r"\bAKIA[0-9A-Z]{16}\b",
    "bearer_literal": r"Bearer\s+[A-Za-z0-9_\-\.=]{24,}",
    "assigned_secret": r"(?i)\b(?:api[_-]?key|secret|token|passw(?:or)?d)\b[\"']?\s*[:=]\s*[\"'][A-Za-z0-9_\-\.=/+]{16,}[\"']",
    "scrypt_hash_field": r"(?i)\"(?:hash|salt)\"\s*:\s*\"[A-Za-z0-9+/=_\-]{20,}\"",
    "tunnel_host": r"(?i)[a-z0-9-]+\.trycloudflare\.com",
}
CR = {k: re.compile(v) for k, v in RULES.items()}


def files():
    out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, capture_output=True, text=True)
    if out.returncode == 0:
        return [ROOT / f for f in out.stdout.splitlines() if f]
    return [p for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts]


def main():
    bad = 0
    for p in files():
        rel = p.relative_to(ROOT).as_posix()
        if FORBID_NAMES.search(rel) and not ALLOWED_NAMES.search(rel):
            print("FORBIDDEN FILE:", rel); bad += 1; continue
        try:
            if p.stat().st_size > 3_000_000:
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            for k, c in CR.items():
                if c.search(line):
                    print("%s:%d: %s" % (rel, i, k)); bad += 1
    print("scan: %d finding(s)" % bad)
    sys.exit(1 if bad else 0)


main()
