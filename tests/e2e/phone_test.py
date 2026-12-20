"""End-to-end phone test: two family members, one goes offline in the store.

Needs the server running with `docker compose up -d` from the repo root, plus
`pip install playwright pillow && playwright install chromium`.
Run from the repo root:  python tests/e2e/phone_test.py
It stops and starts the container to simulate leaving home, and adds test
bottles, so point it at a throwaway copy, not your real family list.
"""
import json, os, subprocess, tempfile, time, urllib.request
from pathlib import Path
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

BASE = os.environ.get("WINE_URL", "http://localhost:8080")
CHROME = os.environ.get("CHROME")  # optional path to a Chrome binary
SRV = str(Path(__file__).resolve().parents[2])
LABEL = os.path.join(tempfile.mkdtemp(), "label.jpg")
im = Image.new("RGB", (900, 1400), (240, 230, 210))
ImageDraw.Draw(im).rectangle([150, 400, 750, 1000], fill=(120, 20, 50))
im.save(LABEL, quality=85)

def compose(*a):
    subprocess.run(["docker", "compose", *a], cwd=SRV, check=True, capture_output=True)

def pill(p):
    return p.locator("#sync-pill").inner_text()

def wait_pill(p, text, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        if text in pill(p):
            return
        time.sleep(0.3)
    raise AssertionError(f"pill is {pill(p)!r}, wanted {text!r}")

with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=CHROME) if CHROME else pw.chromium.launch()
    phone = pw.devices["iPhone 13"]
    josh = browser.new_context(**{k: v for k, v in phone.items() if k != "default_browser_type"})
    p = josh.new_page()
    p.on("pageerror", lambda e: print("PAGE ERROR (josh):", e))
    p.goto(BASE)
    p.fill("#who-form input[name=name]", "josh")
    p.click("#who-form button.primary")
    p.wait_for_timeout(500)
    assert p.locator("#me-name").inner_text() == "Josh"

    # 1. type a bottle in, rate it
    p.click("#manual")
    p.fill("#wine-form input[name=name]", "Rioja Reserva")
    p.fill("#wine-form input[name=winery]", "Marqués de Cáceres")
    p.fill("#wine-form input[name=year]", "2018")
    p.select_option("#wine-form select[name=type]", "Red")
    p.click("#sheet-scale [data-score=\"9\"]")
    p.fill("#wine-form input[name=note]", "great with steak")
    p.click("#wine-form button[value=save]")
    wait_pill(p, "Backed up at home")
    print("1 ok:", pill(p))

    # 2. server goes away (in the store)
    compose("stop")
    p.set_input_files("#camera", LABEL)
    p.wait_for_selector("#sheet[open]")
    p.wait_for_timeout(500)
    print("   label status offline:", p.locator("#label-status").inner_text() or "(none, label reading off)")
    p.fill("#wine-form input[name=name]", "Vinho Verde")
    p.select_option("#wine-form select[name=type]", "White")
    p.click("#wine-form button[value=save]")
    p.locator(".card", has_text="Rioja").locator(".scale [data-score=\"6\"]").click()
    wait_pill(p, "2 waiting for home Wi-Fi")
    p.screenshot(path=os.path.join(tempfile.gettempdir(), "wine-offline.png"), full_page=True)
    print("2 ok:", pill(p))

    # 3. back home: syncs
    compose("start")
    for _ in range(40):
        try:
            urllib.request.urlopen(BASE + "/api/health", timeout=1); break
        except Exception:
            time.sleep(0.5)
    p.click("#sync-pill")
    wait_pill(p, "Backed up at home")
    data = json.loads(urllib.request.urlopen(urllib.request.Request(
        BASE + "/api/sync", data=b'{"since":0}', headers={"Content-Type": "application/json"})).read())
    names = sorted(w["name"] for w in data["wines"])
    assert names == ["Rioja Reserva", "Vinho Verde"], names
    photo = [w["photo"] for w in data["wines"] if w["name"] == "Vinho Verde"][0]
    assert photo.startswith("/photos/"), photo
    assert urllib.request.urlopen(BASE + photo).status == 200
    rioja = [r for r in data["ratings"] if r["person"] == "Josh"][0]
    assert rioja["verdict"] == "fine" and rioja["score"] == 6 and rioja["note"] == "great with steak", rioja
    print("3 ok: server has", names, "photo", photo)

    # 4. Mom on her own phone
    mom = browser.new_context(**{k: v for k, v in phone.items() if k != "default_browser_type"})
    m = mom.new_page()
    m.on("pageerror", lambda e: print("PAGE ERROR (mom):", e))
    m.goto(BASE)
    m.wait_for_selector("#who[open]")
    assert "Josh" in m.locator("#people").inner_text()
    m.fill("#who-form input[name=name]", "Mom")
    m.click("#who-form button.primary")
    m.wait_for_selector(".card")
    m.locator(".card", has_text="Rioja").locator(".scale [data-score=\"2\"]").click()
    m.locator(".card", has_text="Vinho").locator(".scale [data-score=\"10\"]").click()
    wait_pill(m, "Backed up at home")
    print("4 ok: mom sees", m.locator(".card h3").all_inner_texts())

    # 5. Josh sees Mom's ratings and filters work
    p.click("#sync-pill")
    wait_pill(p, "Backed up at home")
    p.wait_for_timeout(300)
    fam = p.locator(".card", has_text="Rioja").locator(".family").inner_text()
    assert "Mom: Not for me" in fam and "You: It's fine" in fam, fam
    p.click(".chip[data-filter=family-love]")
    shown = p.locator(".card h3").all_inner_texts()
    assert shown == ["Vinho Verde"], shown
    p.click(".chip[data-filter=unrated]")
    shown = p.locator(".card h3").all_inner_texts()
    assert shown == ["Vinho Verde"], shown
    p.click(".chip[data-filter=all]")
    p.fill("#search", "tempranillo cáceres")
    p.fill("#search", "cáceres")
    assert p.locator(".card h3").all_inner_texts() == ["Rioja Reserva"]
    p.fill("#search", "")
    p.screenshot(path=os.path.join(tempfile.gettempdir(), "wine-home.png"), full_page=True)
    print("5 ok: family line:", fam)

    # 6. CSV
    csv_text = urllib.request.urlopen(BASE + "/api/export.csv").read().decode()
    assert "Not for me" in csv_text and "Loved it" in csv_text
    print("6 ok: csv rows", len(csv_text.strip().splitlines()) - 1)
    browser.close()
print("ALL PASSED")
