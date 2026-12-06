"""Test 4: the dashboard, opened from file:// in headless Chromium, every non-localhost request blocked.

    python tests_5gm/test_dashboard.py
"""

import os
import signal
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import REPO, check, get, ric, sim, stop, summary, wait_for, xapp  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

API = "http://127.0.0.1:8090"
DASH = "file://" + os.path.join(REPO, "uric", "xapps", "gnb_manager_dashboard.html")
SHOTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shots")


def main():
    procs = []
    external, console_errors = [], []
    try:
        procs.append(ric())
        wait_for(lambda: get("http://127.0.0.1:8080/api/ric")[0] == 200, 15)
        procs.append(sim())
        procs.append(xapp())
        wait_for(lambda: len([u for u in get(API + "/api/ues")[1] if u["ue_id"] and u["cell"]]) >= 9, 30)

        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(viewport={"width": 1280, "height": 900}, color_scheme="light")

            def router(route):
                u = urllib.parse.urlsplit(route.request.url)
                if u.scheme == "file" or u.hostname in ("127.0.0.1", "localhost"):
                    return route.continue_()
                external.append(route.request.url)
                return route.abort()

            ctx.route("**/*", router)
            page = ctx.new_page()
            page.on("console", lambda m: m.type == "error" and console_errors.append(m.text))
            page.on("pageerror", lambda e: console_errors.append(str(e)))

            # ------------------------------------------------ first load: no dialog, default endpoint
            page.goto(DASH)
            page.wait_for_selector("#conn.pill-live", timeout=15000)
            check("first load connects to http://127.0.0.1:8090 without any pop-up",
                  page.input_value("#ep") == "http://127.0.0.1:8090" and page.locator("dialog[open]").count() == 0)
            page.fill("#ep", "http://127.0.0.1:8097")
            page.click("#ep-form button[type='submit']")
            page.wait_for_selector("#conn.pill-off", timeout=10000)
            bad = "Cannot reach" in page.text_content("#banner") and "8097" in page.text_content("#banner")
            page.fill("#ep", "127.0.0.1:8090")
            page.click("#ep-form button[type='submit']")
            page.wait_for_selector("#conn.pill-live", timeout=15000)
            check("top-bar endpoint + Connect: wrong port -> unreachable, right one -> live (http:// added)",
                  bad and page.input_value("#ep") == "http://127.0.0.1:8090")
            errors_wrong_port = len(console_errors)
            page.wait_for_selector("#conn.pill-live", timeout=15000)
            check("connection pill: live (SSE)", page.text_content("#conn") == "live")
            page.wait_for_function("document.querySelectorAll('#sec-nodes .card').length === 3", timeout=10000)
            check("overview: 3 node cards", page.locator("#sec-nodes .card").count() == 3)
            page.wait_for_timeout(2500)
            v1 = page.locator("[data-m^='n|gnb_00101_e00|DRB.UEThpDl']").first.get_attribute("title")
            page.wait_for_timeout(2500)
            v2 = page.locator("[data-m^='n|gnb_00101_e00|DRB.UEThpDl']").first.get_attribute("title")
            check("overview: KPIs update live", v1 and v2 and v1 != v2, f"{v1} -> {v2}")
            page.screenshot(path=f"{SHOTS}/gnb_overview_light.png")

            # ------------------------------------------------ UE list
            page.goto(DASH + "#/ues")
            page.wait_for_selector("#sec-uelist table")
            n_rows = page.locator("#sec-uelist tbody tr").count()
            check("UEs view: every UE listed", n_rows == len(get(API + "/api/ues")[1]), f"{n_rows} rows")
            page.wait_for_timeout(1200)
            page.screenshot(path=f"{SHOTS}/gnb_ues_light.png")

            # ------------------------------------------------ node: slice quota through the UI
            node = "gnb_00101_e00"
            page.goto(DASH + "#/node/" + node)
            page.wait_for_selector("form[data-form='slice-quota']")
            page.wait_for_timeout(1500)
            page.screenshot(path=f"{SHOTS}/gnb_node_light.png", full_page=True)
            f = page.locator("form[data-form='slice-quota']")
            f.locator("input[name='max']").fill("20")
            f.locator("button[type='submit']").click()
            page.wait_for_selector("dialog[open] .diff")
            check("slice quota: preview dialog shows the tree", "Slice-level PRB quota" in page.text_content("#dlg-body")
                  and "max 20 %" in page.text_content("#dlg-body"))
            page.screenshot(path=f"{SHOTS}/gnb_confirm_light.png")
            page.click("#dlg-ok")
            page.wait_for_function("document.getElementById('dlg-title').textContent.startsWith('Control')", timeout=10000)
            check("slice quota via UI: acknowledged", page.text_content("#dlg-title") == "Control acknowledged",
                  page.text_content("#dlg-body")[:160])
            page.screenshot(path=f"{SHOTS}/gnb_result_light.png")
            page.click("#dlg-ok")
            led = get(API + "/api/ledger")[1]
            check("slice quota via UI: in the xApp ledger", led and led[0]["via"] == "slice-quota" and led[0]["inputs"]["max"] == 20
                  and led[0]["success"])
            page.wait_for_function("document.querySelector('#sec-applied').textContent.includes('PLMN')", timeout=5000)
            check("node page: slice quota shown as last applied by this xApp", "last applied by this xApp" in page.text_content("#sec-applied"))

            # generic form: partial tree -> sent, refused by the node (failure cause shown)
            g = page.locator("form[data-form='generic'][data-style='2'][data-action='6']")
            el = g.locator(".gen-el[data-pid='12']").first
            el.locator("[data-role='t']").select_option("int")
            el.locator("[data-role='v']").fill("50")
            g.locator("button[type='submit']").click()
            page.wait_for_selector("dialog[open] .diff")
            tree_ok = '"12"' in page.text_content("#dlg-body") and '"list"' in page.text_content("#dlg-body")
            page.click("#dlg-ok")
            page.wait_for_function("document.getElementById('dlg-title').textContent.startsWith('Control')", timeout=10000)
            check("generic form: typed tree built from the advertised tree; node failure cause shown",
                  tree_ok and page.text_content("#dlg-title") == "Control failed" and "control-message-invalid" in page.text_content("#dlg-body"))
            page.click("#dlg-ok")

            # restore the quota through the API (not part of the UI checks)
            from common import post
            post(f"{API}/api/nodes/{node}/slice-quota", {"sst": 1, "min": 0, "max": 100, "dedicated": 0})

            # ------------------------------------------------ UE: handover through the UI
            ues = get(API + "/api/ues?node=gnb_00101_e01")[1]
            ue = next(u for u in ues if u["cell"])
            target = sorted(c["nci"] for c in get(API + "/api/cells")[1] if c["node"] == "gnb_00101_e02")[0]
            page.goto(DASH + "#/ue/" + urllib.parse.quote(ue["key"]))
            page.wait_for_selector("form[data-form='handover'] select option", state="attached")
            page.wait_for_timeout(1500)
            page.screenshot(path=f"{SHOTS}/gnb_ue_light.png", full_page=True)
            hf = page.locator("form[data-form='handover']")
            hf.locator("select[name='target']").select_option(str(target))
            hf.locator("button[type='submit']").click()
            page.wait_for_selector("dialog[open] .diff")
            page.click("#dlg-ok")
            page.wait_for_function("document.getElementById('dlg-title').textContent.startsWith('Control')", timeout=10000)
            check("handover via UI: acknowledged", page.text_content("#dlg-title") == "Control acknowledged",
                  f"{ue['key']} -> {target:#x}")
            page.click("#dlg-ok")
            moved = wait_for(lambda: "gnb_00101_e02" in page.text_content("#sec-uhead"), 10)
            check("UE page: serving node updated after the handover", bool(moved))
            ok = wait_for(lambda: "match" in page.text_content("#sec-uapplied"), 10)
            check("UE page: applied vs reported serving cell = match", bool(ok))
            page.screenshot(path=f"{SHOTS}/gnb_ue_after_light.png", full_page=True)

            # ------------------------------------------------ ledger
            page.goto(DASH + "#/ledger")
            page.wait_for_selector("#sec-ledger table")
            rows = page.locator("#sec-ledger tbody tr").count()
            check("ledger view: every control listed", rows == len(get(API + "/api/ledger")[1]), f"{rows} rows")
            page.locator("#sec-ledger [data-act='led-open']").first.click()
            check("ledger view: details show request tree and outcome", "Decoded outcome" in page.text_content("#sec-ledger"))
            page.screenshot(path=f"{SHOTS}/gnb_ledger_light.png")

            # ------------------------------------------------ dark theme, 800 px
            for view, name in (("#/overview", "overview"), ("#/node/" + node, "node"), ("#/ue/" + urllib.parse.quote(ue["key"]), "ue"),
                               ("#/ues", "ues"), ("#/ledger", "ledger")):
                page.emulate_media(color_scheme="dark")
                page.goto(DASH + view)
                page.wait_for_timeout(2000)
                page.screenshot(path=f"{SHOTS}/gnb_{name}_dark.png", full_page=name in ("node", "ue"))
            page.emulate_media(color_scheme="light")
            page.set_viewport_size({"width": 800, "height": 900})
            page.goto(DASH + "#/node/" + node)
            page.wait_for_timeout(2000)
            sw = page.evaluate("document.documentElement.scrollWidth")
            check("800 px: no horizontal page overflow", sw <= 800, f"scrollWidth {sw}")
            page.screenshot(path=f"{SHOTS}/gnb_node_800.png", full_page=True)

            # ------------------------------------------------ xApp down -> unreachable banner, no invented data
            page.set_viewport_size({"width": 1280, "height": 900})
            page.goto(DASH + "#/overview")
            page.wait_for_selector("#conn.pill-live", timeout=10000)
            errors_while_up = [e for i, e in enumerate(console_errors)
                               if i >= errors_wrong_port or "Failed to load resource" not in e]
            stop(procs[2])
            page.wait_for_selector("#conn.pill-off", timeout=20000)
            check("xApp stopped: banner says unreachable", "Cannot reach" in page.text_content("#banner"))
            page.screenshot(path=f"{SHOTS}/gnb_unreachable_light.png")
            browser.close()
        check("no console errors while the xApp is up", not errors_while_up, "; ".join(errors_while_up[:3]))
        js = [e for e in console_errors if "Failed to load resource" not in e]
        check("no JavaScript error after the xApp is stopped", not js, "; ".join(js[:3]))
        check("no request to any host but localhost", not external, ", ".join(external[:3]))
    finally:
        for pr in procs:
            stop(pr, sig=signal.SIGTERM)
    return summary()


if __name__ == "__main__":
    t = time.time()
    ok = main()
    print(f"({time.time() - t:.0f} s)")
    sys.exit(0 if ok else 1)
