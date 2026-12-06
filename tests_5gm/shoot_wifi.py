"""Screenshots of the wifi_manager dashboard (the visual reference), light and dark."""
import os, sys
from playwright.sync_api import sync_playwright
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shots")
URL = "http://127.0.0.1:8099/"
with sync_playwright() as p:
    b = p.chromium.launch()
    for scheme in ("light", "dark"):
        pg = b.new_page(viewport={"width": 1280, "height": 860}, color_scheme=scheme)
        for view in ("overview", "stations", "actions", "caps"):
            pg.goto(URL + "#/" + view)
            pg.wait_for_timeout(1500)
            pg.screenshot(path=f"{OUT}/wifi_{view}_{scheme}.png", full_page=False)
        pg.close()
    b.close()
print("ok")
