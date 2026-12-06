"""Side-by-side images: wifi_manager dashboard (left) vs gNB Manager dashboard (right)."""
import os
from playwright.sync_api import sync_playwright
D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shots")
PAIRS = [("overview", "overview"), ("stations", "ues"), ("actions", "ledger"), ("caps", "node")]
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={"width": 2580, "height": 900})
    for scheme in ("light", "dark"):
        for w, g in PAIRS:
            bg = "#0e1116" if scheme == "dark" else "#f5f7fa"
            html = (f'<body style="margin:0;background:{bg};display:flex;gap:20px;align-items:flex-start">'
                    f'<img src="file://{D}/wifi_{w}_{scheme}.png" style="width:1280px">'
                    f'<img src="file://{D}/gnb_{g}_{scheme}.png" style="width:1280px;height:860px;object-fit:cover;object-position:top"></body>')
            path = f"{D}/_cmp.html"; open(path, "w").write(html)
            pg.goto("file://" + path); pg.wait_for_timeout(300)
            pg.screenshot(path=f"{D}/compare_{g}_{scheme}.png", clip={"x": 0, "y": 0, "width": 2580, "height": 860})
    os.remove(f"{D}/_cmp.html"); b.close()
