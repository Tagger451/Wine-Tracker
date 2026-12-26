#!/usr/bin/env python3
"""Print a value from web/wine/config.js for the GitHub workflows: url, key or ref."""
import re
import sys
from pathlib import Path

text = (Path(__file__).resolve().parent.parent / "web" / "wine" / "config.js").read_text()
url = (re.search(r'supabaseUrl:\s*"([^"]*)"', text) or [None, ""])[1].rstrip("/")
key = (re.search(r'supabaseKey:\s*"([^"]*)"', text) or [None, ""])[1]
ref = (re.match(r"https://([a-z0-9]+)\.supabase\.co$", url) or [None, ""])[1]
value = {"url": url, "key": key, "ref": ref}[sys.argv[1]]
if not value:
    sys.exit(f"web/wine/config.js has no Supabase {sys.argv[1]} yet: fill it in first (see README.md).")
print(value)
