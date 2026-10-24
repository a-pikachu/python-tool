from playwright.sync_api import sync_playwright
import datetime
import os
import random
import re
import shutil
import sys
import tempfile
import time
import traceback
from dotenv import load_dotenv
import psycopg2

BASE_DIR = os.path.dirname(os.path.abspath(__file__)) 
env_path = os.path.join(BASE_DIR, "..", ".env") 
load_dotenv(env_path)

sys.stdout.reconfigure(encoding='utf-8')

PRODUCTS = [
    {"label": "Car Culture", "sku": "0508182"},
    {"label": "Pop Culture", "sku": "1504099"},
    {"label": "F1", "sku": "1504098"},
    {"label": "Team Transport", "sku": "0508495"},
]

STORES = {
    "Vancouver, SW Marine, BC": "marine vancouver",
    "Cambie & 7th, BC": "cambie vancouver",
    "Vancouver, Grandview & Boundary, BC": "grandview vancouver",
    "North Vancouver Main, BC": "north vancouver",
}

def save_to_postgres(product_label, product_sku, results):
    recorded_at = datetime.datetime.now(datetime.timezone.utc)
    try:
        conn = psycopg2.connect(
            dbname=os.getenv("DB_NAME", "openclaw"),
            user=os.getenv("DB_USER", "openclaw"),
            password=os.getenv("DB_PASSWORD", "openclaw"),
            host=os.getenv("DB_HOST", "localhost"), 
            port=os.getenv("DB_PORT", "6543")
        )
        cur = conn.cursor()

        for store_name, stock_level in results.items():
            if stock_level < 0:
                continue

            cur.execute("""
                INSERT INTO canadian_tire_inventory 
                (recorded_at, product_label, product_sku, store_name, stock_level)
                VALUES (%s, %s, %s, %s, %s)
            """, (recorded_at, product_label, product_sku, store_name, stock_level))

        conn.commit()
        cur.close()
        conn.close()
        print(f"Successfully wrote inventory for {product_label} to PostgreSQL.")
    except Exception as e:
        print(f"Database insertion error for {product_label}: {e}")
        traceback.print_exc()

def dismiss_any_popup(page):
    """Aggressively clears modals, sign-in prompts, newsletters, and restores pointer/scroll access."""
    selectors = [
        "div[class*='sign-in'] button[aria-label*='Close']",
        "div[class*='modal'] button[aria-label*='Close']",
        "button.modal-close-button",
        "div.abtest-freeshipping_modal button:has-text('Continue Shopping')",
        "div[class*='freeshipping'] button:has-text('Continue Shopping')",
        "button:has-text('Continue Shopping')",
        "button:has-text('No thanks')",
        "button:has-text('Maybe later')",
    ]
    for sel in selectors:
        try:
            el = page.locator(sel).first
            if el.count() > 0 and el.is_visible():
                el.click(force=True, timeout=1200)
                page.wait_for_timeout(300)
        except Exception:
            pass

    try:
        page.evaluate("""() => {
            document.querySelectorAll('div[class*="sign-in"], div[class*="modal"], div.abtest-freeshipping_modal, div[class*="freeshipping"], div.modal-backdrop, div.overlay').forEach(el => el.remove());
            document.body.style.overflow = 'auto';
            document.body.style.pointerEvents = 'auto';
            document.documentElement.style.overflow = 'auto';
        }""")
    except Exception as e:
        print(f"Popup cleanup evaluation error: {e}")

def search_and_navigate_to_product(page, sku):
    """
    Inputs the SKU, triggers search submission, and verifies page navigation.
    """
    homepage_url = "https://www.canadiantire.ca"

    for attempt in range(1, 4):
        try:
            dismiss_any_popup(page)
            print(f"Search attempt {attempt} for SKU {sku}...")

            result = page.evaluate("""(skuVal) => {
                function findSearchInput() {
                    const searchHosts = document.querySelectorAll('nl-search-bar, div[class*="search-bar"], header, form');
                    for (let host of searchHosts) {
                        if (host.shadowRoot) {
                            const inp = host.shadowRoot.querySelector('input[type="search"], input[type="text"]');
                            if (inp) return inp;
                        }
                    }
                    return document.querySelector('header input[type="search"], header input[type="text"], input[id*="search"], input[name*="search"], input[placeholder*="Search"]');
                }

                const input = findSearchInput();
                if (!input) return { status: false, reason: "Search input element not found in DOM or Shadow DOM" };

                input.focus();
                input.value = '';
                input.dispatchEvent(new Event('input', { bubbles: true }));
                
                input.value = skuVal;
                input.dispatchEvent(new Event('input', { bubbles: true }));
                input.dispatchEvent(new Event('change', { bubbles: true }));

                const searchBtn = document.querySelector('button[type="submit"], button[aria-label*="Search"], .search-button, nl-search-bar button');
                if (searchBtn) {
                    searchBtn.click();
                    return { status: true, method: "button.click" };
                }

                const form = input.closest('form');
                if (form) {
                    form.submit();
                    return { status: true, method: "form.submit" };
                }

                return { status: true, method: "input_only" };
            }""", sku)

            page.wait_for_timeout(500)
            page.keyboard.press("Enter")

            page.wait_for_timeout(4000)
            dismiss_any_popup(page)

            current_url = page.url.lower()
            if ("search" in current_url or "pdp" in current_url or sku in current_url) and current_url.rstrip('/') != homepage_url:
                print(f"Successfully navigated to product page for SKU {sku}: {page.url}")
                page.wait_for_timeout(2500)
                return True

            print(f"Attempt {attempt} did not navigate (URL: {page.url}). Retrying...")
            page.goto(f"{homepage_url}/en.html", wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(2500)

        except Exception as e:
            print(f"Search attempt {attempt} failed with exception for SKU {sku}: {e}")
            page.wait_for_timeout(2000)

    print(f"Failed to navigate to product page for SKU {sku} after 3 attempts.")
    return False

def open_retail_store_selector(page):
    """
    Ensures lazy-loaded inventory components render by scrolling, clearing overlays, 
    and recursively searching both standard DOM and Shadow DOM trees for store triggers.
    """
    for attempt in range(1, 4):
        try:
            dismiss_any_popup(page)

            # Trigger IntersectionObserver / lazy hydration by scrolling down
            page.evaluate("window.scrollTo(0, 350);")
            page.wait_for_timeout(1000)

            # Deep JS click handler that searches across standard and Shadow DOM nodes
            clicked = page.evaluate("""() => {
                function searchAndClick(root) {
                    if (!root) return false;
                    
                    // Look for buttons, links, or custom store trigger components
                    const candidates = Array.from(root.querySelectorAll('button, a, span, [role="button"], [class*="store"]'));
                    for (let el of candidates) {
                        const txt = (el.innerText || el.textContent || '').toLowerCase();
                        if (txt.includes('check other stores') || 
                            txt.includes('check store inventory') || 
                            txt.includes('change store') || 
                            txt.includes('select store')) {
                            
                            el.scrollIntoView({ block: 'center' });
                            el.click();
                            return true;
                        }
                    }

                    // Recursively walk Shadow Roots
                    const allElements = Array.from(root.querySelectorAll('*'));
                    for (let el of allElements) {
                        if (el.shadowRoot) {
                            if (searchAndClick(el.shadowRoot)) return true;
                        }
                    }
                    return false;
                }
                return searchAndClick(document);
            }""")

            if clicked:
                try:
                    page.wait_for_selector("div.nl-overlay div[role='dialog'] input[type='text']", timeout=8000)
                    return True
                except:
                    print(f"Store selector clicked on attempt {attempt}, but modal input did not appear in time.")

            # Fallback to Playwright native locator strategy
            possible_selectors = [
                "text=Check other stores",
                "button:has-text('Check other stores')",
                "a:has-text('Check other stores')",
                "text=Check store inventory",
                "text=Change Store",
                "[data-testid*='store-selector']"
            ]
            for sel in possible_selectors:
                loc = page.locator(sel)
                if loc.count() > 0 and loc.last.is_visible():
                    loc.last.click(force=True)
                    page.wait_for_selector("div.nl-overlay div[role='dialog'] input[type='text']", timeout=8000)
                    return True

            page.wait_for_timeout(1500)

        except Exception as e:
            print(f"Store selector attempt {attempt} failed: {e}")
            page.wait_for_timeout(1000)

    print("Failed to open retail store selector after 3 attempts.")
    return False

def search_and_scrape_first_card(page, search_text, match_name):
    """Scrapes store inventory results from the open modal overlay."""
    try:
        container = page.locator("div.nl-overlay div[role='dialog'] .nl-textinput").first
        container.wait_for(state="visible", timeout=5000)
        page.wait_for_timeout(300)
    except Exception as e:
        print(f"Modal container not visible for {match_name}: {e}")
        return match_name, -1

    search = page.locator("div.nl-overlay div[role='dialog'] input[type='text']").first
    suggestion_clicked = False
    
    for attempt in range(1, 4):
        try:
            search.click(force=True)
            search.fill("")
            page.keyboard.type(search_text, delay=25)
            page.wait_for_timeout(800)
            suggestions = page.locator("li[class*='autocomplete'], li[class*='option']")
            suggestions.first.wait_for(state="visible", timeout=2500)
            suggestions.first.click(force=True)
            page.wait_for_timeout(1200)
            suggestion_clicked = True
            break
        except Exception as e:
            print(f"Suggestion click attempt {attempt} failed for {match_name}: {e}")
            page.wait_for_timeout(400)

    if not suggestion_clicked:
        print(f"Could not click suggestion for store: {match_name}")
        return match_name, -1

    clean_key = match_name.split(",")[0].strip().lower()
    try:
        page.locator(f"div.nl-overlay div[role='dialog'] li:has(h3:has-text('{clean_key}'))").first.wait_for(state="visible", timeout=5000)
    except Exception as e:
        print(f"Store card matching '{clean_key}' did not appear: {e}")
        return match_name, -1

    cards = page.locator("div.nl-overlay div[role='dialog'] li:has(h3)")
    count = cards.count()

    for i in range(count):
        card = cards.nth(i)
        name_el = card.locator("h3").first
        if not name_el.count():
            continue
        card_name = name_el.inner_text().strip()
        if match_name.lower() != card_name.lower():
            continue

        stock_el = card.locator("span.nl-tag").first
        if not stock_el.count():
            return match_name, -1

        stock_text = stock_el.inner_text().strip().lower()
        if "out of stock" in stock_text:
            return match_name, 0

        m = re.search(r"(\d+)", stock_text)
        if m:
            return match_name, int(m.group(1))

    return match_name, -1

def main():
    user_data_dir = tempfile.mkdtemp(prefix="chrome_profile_")
    print(f"Using isolated profile directory: {user_data_dir}")

    try:
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                channel="chrome",
                headless=False,
                viewport={"width": 1280, "height": 800},
                permissions=["geolocation"],
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ],
            )
            
            context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            page = context.new_page()
            url = "https://www.canadiantire.ca"
            
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            print("Waiting for initial page scripts and search component to stabilize...")
            
            try:
                page.wait_for_selector("header, nl-search-bar, input[type='search']", timeout=15000)
            except:
                pass
            page.wait_for_timeout(4000)

            for product in PRODUCTS:
                label = product["label"]
                sku = product["sku"]

                print(f"\n==============================")
                print(f"Searching product: {label} (SKU: {sku})")
                print(f"==============================")

                if not search_and_navigate_to_product(page, sku):
                    print(f"Navigation failed for SKU {sku}. Resetting to homepage.")
                    page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(3000)
                    continue
                    
                results = {}
                for store_label, search_query in STORES.items():
                    print(f"\nChecking store: {store_label}")
                    if not open_retail_store_selector(page):
                        print(f"Skipping {store_label} — modal did not open")
                        results[store_label] = -1
                        continue
                    
                    quantity = -1
                    for attempt in range(1, 3):
                        _, quantity = search_and_scrape_first_card(page, search_query, store_label)
                        if quantity != -1:
                            break
                        time.sleep(random.uniform(1.5, 3.5))

                    print(f"{store_label} → {quantity} In Stock")
                    results[store_label] = quantity

                    try:
                        close_btn = page.locator("div.nl-overlay button[aria-label='Close'], div.nl-overlay button.nl-dialog__close").first
                        if close_btn.count() > 0:
                            close_btn.click(force=True)
                            page.wait_for_timeout(500)
                    except Exception as e:
                        print(f"Warning: Could not close store modal: {e}")

                save_to_postgres(product_label=label, product_sku=sku, results=results)
                
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2000)
                dismiss_any_popup(page)

                sleep_duration = random.uniform(15.0, 30.0)
                print(f"\nSleeping for {sleep_duration:.1f} seconds...")
                time.sleep(sleep_duration)

            context.close()
    except Exception as e:
        print(f"Fatal error in main execution loop: {e}")
        traceback.print_exc()
    finally:
        shutil.rmtree(user_data_dir, ignore_errors=True)
        print("Cleaned up profile directory.")

if __name__ == "__main__":
    main()

