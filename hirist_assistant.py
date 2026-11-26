import os
import json
import time
import random
import re
import argparse
from playwright.sync_api import sync_playwright
from ai_provider import ask_ai, is_ai_available
from profile_manager import get_candidate_profile_prompt
from qa_engine import answer_hr_question
from universal_form_filler import solve_complex_form_with_ai

# Setup directories and files
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CHROMIUM_DATA_DIR = os.path.join(BASE_DIR, "hirist_data")
APPLIED_JOBS_FILE = os.path.join(BASE_DIR, "hirist_applied.json")
SKIPPED_JOBS_FILE = os.path.join(BASE_DIR, "hirist_skipped.json")
FAILED_JOBS_FILE = os.path.join(BASE_DIR, "hirist_failed.json")

MCANDIDATE_PROFILE = get_candidate_profile_prompt()
RESUME_PATH = os.path.join(BASE_DIR, "resume.pdf")

HIRIST_SEARCH_QUERIES = [
    "https://www.hirist.tech/search/software-developer-jobs.html",
    "https://www.hirist.tech/search/full-stack-developer-jobs.html",
    "https://www.hirist.tech/search/react-js-jobs.html",
    "https://www.hirist.tech/search/node-js-python-java-jobs.html",
]

# Helpers
def human_delay(min_sec=1.0, max_sec=2.5):
    time.sleep(random.uniform(min_sec, max_sec))

def load_json_list(filepath):
    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            try:
                data = json.load(f)
                return data if isinstance(data, list) else []
            except:
                pass
    return []

def save_json(filepath, data):
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)

applied_jobs = load_json_list(APPLIED_JOBS_FILE)
skipped_jobs = load_json_list(SKIPPED_JOBS_FILE)
failed_jobs = load_json_list(FAILED_JOBS_FILE)

applied_urls = {job.get("url", "").split("?")[0] for job in applied_jobs if job.get("url")}
skipped_urls = {job.get("url", "").split("?")[0] for job in skipped_jobs if job.get("url")}

def record_skipped(clean_url: str, title: str, reason: str):
    if clean_url:
        skipped_urls.add(clean_url)
        skipped_jobs.append({"url": clean_url, "title": title, "reason": reason})
        save_json(SKIPPED_JOBS_FILE, skipped_jobs)

def ensure_hirist_logged_in(page):
    """Zero-wait if logged in; pauses only if login prompt/wall appears."""
    try:
        login_btn = page.query_selector("button:has-text('Login'), a:has-text('Login')")
        if login_btn and login_btn.is_visible() and "login" in (page.url or "").lower():
            print("\n[!] Hirist login required. Waiting up to 60s (auto-resumes once logged in)...")
            for sec in range(60, 0, -1):
                if "login" not in (page.url or "").lower():
                    print("\n[✓] Login detected! Continuing automatically...")
                    return
                print(f"Waiting for login... {sec}s remaining.", end="\r")
                time.sleep(1)
    except Exception:
        pass

def solve_hirist_questions(page):
    """Answer Hirist modal/page inputs, radios, selects, and upload resume using QA Engine."""
    try:
        file_inputs = page.query_selector_all("input[type='file']")
        for fi in file_inputs:
            if os.path.exists(RESUME_PATH):
                try:
                    fi.set_input_files(RESUME_PATH)
                except:
                    pass

        # Answer radio groups
        radios = page.query_selector_all("input[type='radio']")
        if radios:
            by_name = {}
            for i, r in enumerate(radios):
                nm = r.get_attribute("name") or f"grp_{i}"
                by_name.setdefault(nm, []).append(r)
            for nm, r_list in by_name.items():
                if not any(r.is_checked() for r in r_list):
                    opts = []
                    for r in r_list:
                        rid = r.get_attribute("id") or ""
                        lbl = page.query_selector(f"label[for='{rid}']") if rid else None
                        opts.append(lbl.inner_text().strip() if lbl else "Option")
                    idx_str = answer_hr_question("Screening question", options=opts)
                    idx = int(idx_str) if idx_str.isdigit() and 0 <= int(idx_str) < len(r_list) else 0
                    try:
                        r_list[idx].click(force=True)
                    except:
                        pass

        # Answer text / number inputs
        inputs = page.query_selector_all("input:not([type='hidden']):not([type='file']):not([type='radio']):not([type='checkbox']):not([type='submit']):not([type='button']), textarea")
        for inp in inputs:
            if not inp.is_visible() or inp.is_disabled():
                continue
            ph = (inp.get_attribute("placeholder") or "").lower()
            if "search" in ph:
                continue
            if not inp.input_value().strip():
                lbl = inp.get_attribute("aria-label") or ph or "Answer"
                ans = answer_hr_question(lbl) or "0"
                inp.fill(str(ans)[:200])
                human_delay(0.2, 0.5)

        # Answer selects
        for s in page.query_selector_all("select"):
            if s.is_visible() and not s.is_disabled():
                opts = s.evaluate("el => Array.from(el.options).map(o => ({t: o.text.trim(), v: o.value})).filter(o => o.t && !['select','choose','--',''].includes(o.t.toLowerCase()))")
                if opts:
                    idx_str = answer_hr_question("Select option", options=[o["t"] for o in opts])
                    idx = int(idx_str) if idx_str.isdigit() and 0 <= int(idx_str) < len(opts) else 0
                    s.select_option(value=opts[idx]["v"]) if opts[idx]["v"] else s.select_option(label=opts[idx]["t"])
        return True
    except Exception as e:
        print(f"    [!] Hirist question solver note: {e}")
        return False

def run_hirist():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Run without actually clicking submit.")
    parser.add_argument("--target", type=int, default=999999, help="Target number of applications to submit.")
    parser.add_argument("--max-cycles", type=int, default=0, help="Number of full query cycles to run (0 = infinite).")
    args = parser.parse_args()

    with sync_playwright() as p:
        print("Launching Google Chrome (Hirist Zero-Interaction Mode)...")
        context = p.chromium.launch_persistent_context(
            CHROMIUM_DATA_DIR,
            channel="chrome",
            headless=False,
            viewport={"width": 1280, "height": 800},
            args=["--start-maximized", "--disable-blink-features=AutomationControlled"]
        )
        page = context.pages[0] if context.pages else context.new_page()

        target_applications = getattr(args, "target", 999999)
        max_cycles = getattr(args, "max_cycles", 0)
        applications_done = 0

        anti_keywords = [
            "senior", "lead", "principal", "manager", "architect",
            "sales", "marketing", "bpo", "support", "sr ", "sr.", "head", "director", "vp", "staff"
        ]

        visited_urls = set()
        cycle = 0
        first_nav = True

        while applications_done < target_applications:
            cycle += 1
            if max_cycles > 0 and cycle > max_cycles:
                print(f"\n[✓] Completed {max_cycles} full cycle(s) on Hirist.")
                break

            print(f"\n{'='*65}\n  🌐 HIRIST CYCLE {cycle} (0-2 Yrs | All India)\n{'='*65}")

            for q_idx, search_url in enumerate(HIRIST_SEARCH_QUERIES):
                if applications_done >= target_applications:
                    break

                print(f"\n[+] Query {q_idx+1}/{len(HIRIST_SEARCH_QUERIES)}: {search_url}")
                try:
                    page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
                except Exception as e:
                    print(f"  [!] Navigation note: {e}")

                if first_nav:
                    page.wait_for_timeout(2000)
                    ensure_hirist_logged_in(page)
                    first_nav = False

                empty_scroll_count = 0
                for page_num in range(1, 6):
                    if applications_done >= target_applications:
                        break

                    print(f"\n--- Scanning Page {page_num} ({applications_done} applied this run) ---")
                    try:
                        page.wait_for_selector("a[href*='/j/']", timeout=6000)
                    except:
                        pass
                    page.wait_for_timeout(2500)

                    job_cards = page.query_selector_all("a[href*='/j/']")
                    job_links = []
                    seen_in_page = set()
                    for card in job_cards:
                        try:
                            href = card.get_attribute("href")
                            if not href or "/j/" not in href:
                                continue
                            if href.startswith("/"):
                                href = "https://www.hirist.tech" + href
                            clean_url = href.split("?")[0]
                            if clean_url in applied_urls or clean_url in skipped_urls or clean_url in visited_urls or clean_url in seen_in_page:
                                continue
                            card_txt = card.inner_text().strip()
                            if any(ak in card_txt.lower() for ak in anti_keywords):
                                record_skipped(clean_url, card_txt, "anti_keyword")
                                continue
                            seen_in_page.add(clean_url)
                            job_links.append((href, clean_url))
                        except:
                            pass

                    if len(job_links) == 0:
                        empty_scroll_count += 1
                        if empty_scroll_count >= 2:
                            break
                        page.mouse.wheel(0, 2500)
                        page.wait_for_timeout(2000)
                        next_btn = page.query_selector("a[rel='next'], button[class*='next'], a[class*='next'], a:has-text('Next')")
                        if next_btn and next_btn.is_visible():
                            next_btn.click(force=True)
                            page.wait_for_timeout(3000)
                            continue
                        break

                    empty_scroll_count = 0

                    for job_url, clean_url in job_links:
                        if applications_done >= target_applications:
                            break

                        visited_urls.add(clean_url)
                        print(f"\nNavigating to: {clean_url}")

                        new_page = None
                        try:
                            new_page = context.new_page()
                            new_page.goto(job_url, wait_until="domcontentloaded", timeout=25000)
                            human_delay(1.5, 2.5)

                            title_el = new_page.query_selector("h1")
                            job_title = title_el.inner_text().strip() if title_el else "Unknown Role"
                            print(f"Title: {job_title}")

                            if any(ak in job_title.lower() for ak in anti_keywords):
                                print(f"  [Skipped] Senior/Non-fresher role: {job_title}")
                                record_skipped(clean_url, job_title, "anti_keyword")
                                continue

                            body_txt = new_page.inner_text("body").lower()
                            if "already applied" in body_txt:
                                print("  [Skipped] Already applied previously.")
                                applied_jobs.append({"url": clean_url, "title": job_title, "status": "Already Applied"})
                                applied_urls.add(clean_url)
                                save_json(APPLIED_JOBS_FILE, applied_jobs)
                                continue

                            apply_btn = new_page.query_selector("button:has-text('Apply'), a:has-text('Apply'), button[id*='apply']")
                            if not apply_btn or not apply_btn.is_visible():
                                print("  [Skipped] No Apply button found (already applied or closed).")
                                record_skipped(clean_url, job_title, "no_apply_button")
                                continue

                            btn_txt = apply_btn.inner_text().strip().lower()
                            if "applied" in btn_txt:
                                applied_jobs.append({"url": clean_url, "title": job_title, "status": "Already Applied"})
                                applied_urls.add(clean_url)
                                save_json(APPLIED_JOBS_FILE, applied_jobs)
                                continue

                            if args.dry_run:
                                print("  [Dry Run] Skipping actual Apply click.")
                                continue

                            print("  Found Apply button. Clicking...")
                            pages_before = len(context.pages)
                            apply_btn.click(force=True)
                            human_delay(2.0, 3.0)

                            if len(context.pages) > pages_before:
                                ext = context.pages[-1]
                                if "hirist.tech" not in (ext.url or "").lower():
                                    print(f"  [Skipped] Redirected to external site ({ext.url}).")
                                    record_skipped(clean_url, job_title, "external_redirect")
                                    if not ext.is_closed():
                                        ext.close()
                                    continue

                            solve_hirist_questions(new_page)

                            submit_selectors = "button:has-text('Submit'), button:has-text('Confirm'), button:has-text('Proceed'), button:has-text('Save'), input[type='submit'], button[id*='submit'], button[class*='submit']"
                            try:
                                new_page.wait_for_selector(submit_selectors, timeout=4000)
                            except:
                                pass

                            submit_btn = new_page.query_selector(submit_selectors)
                            if submit_btn and submit_btn.is_visible():
                                print("  Submitting application...")
                                submit_btn.click(force=True)
                                human_delay(2.5, 3.5)

                            post_body = new_page.inner_text("body").lower()
                            if "applied" in post_body or "success" in post_body or not submit_btn:
                                print("  ✅ Success!")
                                applied_jobs.append({"url": clean_url, "title": job_title, "status": "Applied"})
                                applied_urls.add(clean_url)
                                save_json(APPLIED_JOBS_FILE, applied_jobs)
                                applications_done += 1
                            else:
                                print("  [!] Submission not confirmed.")
                                failed_jobs.append({"url": clean_url, "title": job_title, "reason": "Submit not confirmed"})
                                save_json(FAILED_JOBS_FILE, failed_jobs)

                        except Exception as e:
                            error_msg = str(e)
                            print(f"  Error processing job: {error_msg}")
                            if "Target page, context or browser has been closed" in error_msg:
                                print("\n[!] Browser was closed manually. Stopping.")
                                return
                            failed_jobs.append({"url": clean_url, "reason": error_msg})
                            save_json(FAILED_JOBS_FILE, failed_jobs)
                        finally:
                            if new_page and not new_page.is_closed():
                                try:
                                    new_page.close()
                                except:
                                    pass

                    next_btn = page.query_selector("a[rel='next'], button[class*='next'], a[class*='next'], a:has-text('Next')")
                    if next_btn and next_btn.is_visible():
                        next_btn.click(force=True)
                        page.wait_for_timeout(3000)
                    else:
                        break

            if max_cycles == 0 and applications_done < target_applications:
                print("\n[♾️ Infinite Mode] Completed all Hirist queries. Waiting 60s before next cycle...")
                for sec in range(60, 0, -1):
                    print(f"  Resuming in {sec}s...", end="\r")
                    time.sleep(1)

        print(f"\n[+] Finished Hirist run. Applied to {applications_done} new jobs.")
        report_path = os.path.join(BASE_DIR, "hirist_final_report.md")
        with open(report_path, "w", encoding="utf-8") as f:
            f.write("# Hirist Automated Application Report\n\n")
            f.write(f"**Total Applications:** {applications_done}\n\n")
            f.write("### Successfully Applied:\n")
            recent = applied_jobs[-applications_done:] if applications_done > 0 else []
            if recent:
                for job in recent:
                    f.write(f"- {job['title']} ([Link]({job['url']}))\n")
            else:
                f.write("No new applications submitted during this run.\n")
        print(f"Report saved to: {report_path}")

if __name__ == "__main__":
    run_hirist()
