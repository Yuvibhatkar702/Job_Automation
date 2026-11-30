import os
import json
import time
import sys
import random
import re
import argparse
import subprocess
from datetime import datetime
from playwright.sync_api import sync_playwright
from universal_form_filler import solve_complex_form_with_ai
from ai_provider import ask_ai, is_ai_available
from profile_manager import get_candidate_profile_prompt
from qa_engine import answer_hr_question

def is_naukri_quota_expired(text: str) -> bool:
    """Detect Naukri daily quota limit messages."""
    t = (text or "").lower()
    return any(phrase in t for phrase in [
        "daily quota has been expired",
        "quota has been expired",
        "daily quota",
        "daily apply limit",
        "daily application limit",
        "maximum applications for today",
        "limit reached for today",
        "exceeded the daily limit"
    ])

DRAWER_SELECTORS = [
    "div.chatbot_DrawerContainer",
    "div[class*='chatbot_Drawer' i]",
    "div[class*='chatbot' i]",
    "section[class*='chatbot' i]",
    "div[class*='apply-drawer' i]",
    "div[class*='applyDrawer' i]",
    "div[class*='screeningQuestions' i]",
    "div[class*='screening' i]",
    "div[class*='apply-modal' i]",
    "div.drawer-wrapper",
    "div.apply-message-container",
    "div[role='dialog']",
    "div[class*='drawer' i]",
]

def find_active_drawer(page):
    """Find the active Naukri chatbot/questionnaire drawer, ignoring header/nav drawers."""
    for sel in DRAWER_SELECTORS:
        try:
            elements = page.query_selector_all(sel)
            for el in elements:
                if not el or not el.is_visible():
                    continue
                cls = (el.get_attribute("class") or "").lower()
                if "gnb" in cls or "nav" in cls or "header" in cls:
                    continue
                box = el.bounding_box()
                if box and box.get("width", 0) >= 240 and box.get("height", 0) >= 200:
                    return el, sel
        except:
            pass
    return None, ""

def click_save_if_present(page, drawer=None):
    """Helper to find and click an enabled Save/Submit button (button or clickable div/span) inside the active drawer/modal."""
    scope = drawer
    if not scope:
        scope, _ = find_active_drawer(page)
    if not scope:
        return False

    try:
        target_text = scope.evaluate("""(root) => {
            const validLabels = new Set([
                "save", "save & apply", "save and apply", "save & continue",
                "submit", "submit application", "confirm", "proceed"
            ]);
            const isVis = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                const st = window.getComputedStyle(el);
                return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none';
            };
            const isDisabled = (el) => {
                if (!el) return true;
                const cls = (typeof el.className === 'string' ? el.className : '').toLowerCase();
                return Boolean(
                    el.disabled ||
                    el.getAttribute('disabled') !== null ||
                    el.getAttribute('aria-disabled') === 'true' ||
                    cls.includes('disabled')
                );
            };

            // Search inside root, and if root's parent is a drawer/chatbot wrapper, include its footer too
            const containers = [root];
            if (root.parentElement) {
                const pCls = (typeof root.parentElement.className === 'string' ? root.parentElement.className : '').toLowerCase();
                if (pCls.includes('drawer') || pCls.includes('chatbot') || root.parentElement.getAttribute('role') === 'dialog') {
                    containers.push(root.parentElement);
                }
            }

            document.querySelectorAll('[data-ai-save-btn]').forEach(e => e.removeAttribute('data-ai-save-btn'));

            for (const cont of containers) {
                const cands = Array.from(cont.querySelectorAll("button, div, span, a, input[type='submit'], [role='button']"));
                // Pick the last/innermost matching visible & enabled element
                for (let i = cands.length - 1; i >= 0; i--) {
                    const el = cands[i];
                    if (!isVis(el)) continue;
                    const txt = (el.tagName === 'INPUT' ? (el.value || '') : (el.innerText || '')).trim();
                    const tl = txt.toLowerCase();
                    if (!validLabels.has(tl)) continue;
                    // Skip wrapper elements that contain a child with the exact same text
                    const hasSameChild = Array.from(el.children).some(ch => isVis(ch) && (ch.innerText || '').trim().toLowerCase() === tl);
                    if (hasSameChild) continue;
                    if (isDisabled(el) || isDisabled(el.parentElement)) continue;
                    el.setAttribute('data-ai-save-btn', '1');
                    return txt;
                }
            }
            return "";
        }""", scope)

        if target_text:
            btn = page.query_selector("[data-ai-save-btn='1']")
            if btn:
                print(f"  [AI] Clicking Save/Submit button ('{target_text}')...")
                try:
                    btn.scroll_into_view_if_needed()
                    btn.click(timeout=3000)
                except:
                    try:
                        btn.evaluate("el => { el.click(); el.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true})); }")
                    except:
                        btn.click(force=True)
                time.sleep(2.5)
                return True
    except Exception:
        pass
    return False

def solve_naukri_chatbot(page, profile):
    """
    Robust Naukri Chatbot & Questionnaire Solver.
    Accurately solves:
    1. Multi-turn Chatbot drawer & Naukri Campus Questionnaire (loops through all questions until drawer closes).
    2. Scopes all DOM queries strictly inside the active chatbot drawer so job page elements behind it are never touched.
    3. Triggers native Playwright clicks on React radio/chip options so the Save button activates properly.
    4. Enforces mandatory question completion before clicking Save to avoid 'Incomplete information' rejection.
    """
    print("  [AI] Initiating Naukri Chatbot / Questionnaire Solver...")
    if not is_ai_available():
        print("  [AI] Note: External AI key not active. Proceeding with QA Engine memory and deterministic heuristics.")

    # ── Phase 0: Quick page state check ────────────────────────────────────
    time.sleep(2.5)
    page_text = ""
    try:
        page_text = page.inner_text("body").lower()
    except:
        pass

    if is_naukri_quota_expired(page_text):
        print("  [!] Naukri daily quota expired!")
        return "QUOTA_EXPIRED"
    if "saveapply" in page.url.lower() or ("oops" in page_text and "incomplete" in page_text):
        print("  [!] Naukri error: application rejected due to incomplete information.")
        return False
    if "successfully applied" in page_text or "applied successfully" in page_text or "application submitted" in page_text:
        print("  [✓] Already applied successfully (instant apply).")
        return True

    # ── Phase 1: Wait for chatbot drawer / modal container ────────────────
    drawer = None
    drawer_sel = ""
    for _ in range(4):
        drawer, drawer_sel = find_active_drawer(page)
        if drawer:
            print(f"  [AI] Found application container: {drawer_sel}")
            break
        time.sleep(0.8)

    if not drawer:
        form_inputs = page.query_selector_all(
            "input:not([type='hidden']):not([type='file']):not([placeholder*='Search' i]), select, textarea"
        )
        visible_inputs = [inp for inp in form_inputs if inp.is_visible()]
        if visible_inputs:
            print("  [AI] No drawer detected. Found form inputs. Handing to form filler...")
            return solve_complex_form_with_ai(page, profile)
        print("  [!] No chatbot drawer or form appeared after clicking Apply.")
        return False

    # ── Phase 2: Conversational / Form solving loop ───────────────────────
    last_answered_state = ""
    stuck_rounds = 0
    MAX_TURNS = 20

    for turn in range(MAX_TURNS):
        time.sleep(1.5)

        # Step 1: Check terminal states (Success / Error / Drawer closed)
        try:
            curr_url = page.url.lower()
            body_lower = page.inner_text("body").lower()
            if is_naukri_quota_expired(body_lower):
                print("  [!] Naukri daily quota expired!")
                return "QUOTA_EXPIRED"
            if "saveapply" in curr_url or ("oops" in body_lower and "incomplete" in body_lower):
                print("  [!] Naukri error page: Application incomplete.")
                return False

            if any(s in body_lower for s in [
                "successfully applied", "applied successfully", "application has been sent",
                "already applied", "thank you for applying", "your application is submitted",
                "application submitted successfully"
            ]):
                print("  [✓] Confirmed application success banner!")
                return True

            drawer, drawer_sel = find_active_drawer(page)
            if not drawer and turn > 0:
                print("  [✓] Chatbot / questionnaire drawer closed. Application submitted successfully.")
                return True
            if not drawer:
                print("  [!] Drawer closed unexpectedly on turn 0.")
                return False
        except:
            pass

        # Step 2: Extract latest bot question strictly inside `drawer`
        question_text = ""
        try:
            bot_messages = drawer.evaluate("""(root) => {
                const skipPhrases = [
                    "thank you for showing", "kindly answer all", "type message",
                    "save", "submit", "cancel", "close"
                ];
                // Prefer explicit chat message / question nodes
                const specific = root.querySelectorAll(
                    ".botMsg, .bot-msg, .chatbot-msg, div[class*='bot-message' i], " +
                    "div[class*='botMsg' i], div[class*='msg-bot' i], div[class*='msgText' i], " +
                    "div[class*='question' i], label[class*='question' i], p[class*='question' i], " +
                    "div[class*='bubble' i], div[class*='chat-msg' i], li[class*='bot' i]"
                );
                const msgs = [];
                const addIfValid = (el) => {
                    if (!el || el.offsetParent === null) return;
                    // Skip nodes that contain radio inputs or option lists
                    if (el.querySelector("input[type='radio'], input[type='checkbox'], select")) return;
                    const t = (el.innerText || "").trim();
                    if (!t || t.length < 4) return;
                    const tl = t.toLowerCase();
                    if (skipPhrases.some(sp => tl.includes(sp)) || tl === "skip this question" || tl === "skip") return;
                    msgs.push(t);
                };
                specific.forEach(addIfValid);
                if (msgs.length === 0) {
                    // Fallback: scan leaf text blocks inside drawer (excluding buttons/labels/inputs)
                    root.querySelectorAll("p, span, div, h2, h3, h4").forEach(el => {
                        if (el.closest("button, label, ul, ol, [role='radiogroup']")) return;
                        if (el.children.length > 0 && el.querySelector("p, div, input, button, label")) return;
                        addIfValid(el);
                    });
                }
                // Deduplicate preserving order
                const unique = [];
                const seen = new Set();
                for (const m of msgs) {
                    const norm = m.toLowerCase();
                    if (!seen.has(norm)) {
                        seen.add(norm);
                        unique.push(m);
                    }
                }
                return unique;
            }""")
            if bot_messages:
                question_text = bot_messages[-1]
        except Exception:
            pass

        # Step 3: Handle RADIO BUTTONS & OPTION CONTAINERS strictly inside `drawer`
        radio_groups_answered = 0
        try:
            # Explicit check for "Graduate" vs "Student (We do NOT hire students)"
            grad_opt = drawer.query_selector("label:has-text('Graduate'), div:has-text('Graduate'), span:has-text('Graduate')")
            student_opt = drawer.query_selector("*:has-text('We do NOT hire students')")
            if grad_opt and student_opt and grad_opt.is_visible():
                is_selected = grad_opt.evaluate("""el => {
                    const r = el.querySelector("input[type='radio']") || (el.tagName === 'LABEL' ? document.querySelector("input#" + el.getAttribute("for")) : null);
                    if (r && r.checked) return true;
                    return el.classList.contains("selected") || el.classList.contains("active") || el.getAttribute("aria-checked") === "true";
                }""")
                if not is_selected:
                    print("  [AI Radio]: Detected 'Graduate' vs 'Student (We do NOT hire students)'. Selecting 'Graduate'...")
                    try:
                        grad_opt.click()
                    except:
                        grad_opt.click(force=True)
                    radio_groups_answered += 1
                    time.sleep(0.5)

            radio_data = drawer.evaluate("""(root) => {
                // Clear previous temporary tags
                root.querySelectorAll('[data-ai-radio-grp]').forEach(el => {
                    el.removeAttribute('data-ai-radio-grp');
                    el.removeAttribute('data-ai-radio-idx');
                });

                const results = [];
                const skipPhrases = ["thank you for showing", "kindly answer all"];
                const isGreeting = (t) => !t || skipPhrases.some(sp => t.toLowerCase().includes(sp));

                const isElemVisible = (el) => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    return (r.width > 0 && r.height > 0) || el.offsetParent !== null;
                };

                // Helper to find the clickable label/row for a radio input
                const getRowTarget = (r) => {
                    if (r.id) {
                        const lbl = root.querySelector('label[for="' + CSS.escape(r.id) + '"]');
                        if (lbl && isElemVisible(lbl)) return lbl;
                    }
                    const closestLbl = r.closest('label');
                    if (closestLbl && isElemVisible(closestLbl)) return closestLbl;
                    const closestOpt = r.closest('div[class*="radio" i], div[class*="option" i], li');
                    if (closestOpt && isElemVisible(closestOpt) && closestOpt.querySelectorAll('input[type="radio"]').length === 1) return closestOpt;
                    return (r.parentElement && isElemVisible(r.parentElement)) ? r.parentElement : r;
                };

                // Helper to find closest visible question text preceding a radio element
                const findPrecedingQuestion = (anchorEl) => {
                    const msgNodes = Array.from(root.querySelectorAll(
                        ".botMsg, .bot-msg, .chatbot-msg, div[class*='bot-message' i], " +
                        "div[class*='botMsg' i], div[class*='msgText' i], div[class*='question' i], " +
                        "label[class*='question' i], p[class*='question' i], legend, p"
                    )).filter(el => isElemVisible(el) && !el.querySelector("input[type='radio']") && !isGreeting((el.innerText || "").trim()));
                    let best = "";
                    for (const m of msgNodes) {
                        const pos = m.compareDocumentPosition(anchorEl);
                        if (pos & Node.DOCUMENT_POSITION_FOLLOWING) {
                            const txt = (m.innerText || "").trim();
                            if (txt.length >= 4 && !["save", "skip this question", "skip"].includes(txt.toLowerCase())) {
                                best = txt;
                            }
                        }
                    }
                    return best;
                };

                // 1. Standard radio inputs inside drawer
                const radios = Array.from(root.querySelectorAll("input[type='radio']")).filter(r => {
                    const row = getRowTarget(r);
                    return isElemVisible(r) || isElemVisible(row);
                });

                const byGroupKey = {};
                const groupOrder = [];
                radios.forEach((r) => {
                    let key = r.name;
                    if (!key) {
                        // Walk upward to the closest ancestor containing 2+ radio inputs
                        let p = r.parentElement;
                        while (p && p !== root && p.querySelectorAll("input[type='radio']").length < 2) {
                            p = p.parentElement;
                        }
                        key = p ? ('anon_' + Array.from(root.querySelectorAll('*')).indexOf(p)) : 'anon_default';
                    }
                    if (!byGroupKey[key]) {
                        byGroupKey[key] = [];
                        groupOrder.push(key);
                    }
                    byGroupKey[key].push(r);
                });

                groupOrder.forEach((grpKey, grpIdx) => {
                    const rList = byGroupKey[grpKey];
                    const isChecked = rList.some(r => r.checked || r.getAttribute('aria-checked') === 'true');
                    const qText = findPrecedingQuestion(rList[0]);

                    const options = rList.map((r, i) => {
                        const row = getRowTarget(r);
                        row.setAttribute('data-ai-radio-grp', String(grpIdx));
                        row.setAttribute('data-ai-radio-idx', String(i));
                        r.setAttribute('data-ai-input-grp', String(grpIdx));
                        r.setAttribute('data-ai-input-idx', String(i));
                        const lblText = (row.innerText || "").trim() || ('Option ' + (i + 1));
                        return {
                            type: 'standard',
                            grpIdx: grpIdx,
                            id: r.id || '',
                            name: grpKey,
                            index: i,
                            checked: r.checked,
                            label: lblText
                        };
                    });

                    results.push({
                        type: 'standard',
                        grpIdx: grpIdx,
                        name: grpKey,
                        isChecked: isChecked,
                        question: qText,
                        options: options
                    });
                });

                // 2. Custom radio / option containers inside drawer (when no standard radios exist)
                if (results.length === 0) {
                    const optionContainers = Array.from(root.querySelectorAll(
                        "div[class*='bot-options' i], div[class*='options-container' i], div[class*='radioGroup' i], " +
                        "div[class*='custom-radio' i], div[role='radiogroup'], ul[class*='options' i], div[class*='ssrc' i]"
                    )).filter(isElemVisible);

                    optionContainers.forEach((cont, contIdx) => {
                        const items = Array.from(cont.querySelectorAll(
                            "div[class*='option' i], div[class*='radio' i], label, li, div[role='radio']"
                        )).filter(el => {
                            if (!isElemVisible(el)) return false;
                            const t = (el.innerText || "").trim();
                            return t.length > 0 && !el.querySelector("div[class*='option' i]") && !["save", "skip this question", "skip"].includes(t.toLowerCase());
                        });

                        if (items.length >= 2) {
                            const isChecked = items.some(it =>
                                it.classList.contains('selected') ||
                                it.classList.contains('active') ||
                                it.classList.contains('checked') ||
                                it.getAttribute('aria-checked') === 'true'
                            );
                            const qText = findPrecedingQuestion(cont);
                            const grpIdx = results.length;

                            const options = items.map((it, i) => {
                                it.setAttribute('data-ai-radio-grp', String(grpIdx));
                                it.setAttribute('data-ai-radio-idx', String(i));
                                return {
                                    type: 'custom',
                                    grpIdx: grpIdx,
                                    contIndex: contIdx,
                                    index: i,
                                    checked: it.classList.contains('selected') || it.classList.contains('active'),
                                    label: (it.innerText || "").trim()
                                };
                            });

                            results.push({
                                type: 'custom',
                                grpIdx: grpIdx,
                                contIndex: contIdx,
                                isChecked: isChecked,
                                question: qText,
                                options: options
                            });
                        }
                    });
                }

                return results;
            }""", drawer)

            for grp in radio_data:
                if not grp["isChecked"] and grp["options"]:
                    q = grp["question"] or question_text or "Select option"
                    opts = [o["label"] for o in grp["options"]]
                    ans_idx_str = answer_hr_question(q, options=opts)
                    try:
                        ans_idx = int(ans_idx_str)
                        if not (0 <= ans_idx < len(opts)):
                            ans_idx = 0
                    except:
                        ans_idx = 0

                    target_opt = grp["options"][ans_idx]
                    grp_idx = grp["grpIdx"]
                    print(f"  [AI Radio]: {q[:60]} → '{target_opt['label']}'")

                    # 1. Native Playwright click on the tagged row/label element
                    row_sel = f"[data-ai-radio-grp='{grp_idx}'][data-ai-radio-idx='{ans_idx}']"
                    inp_sel = f"input[data-ai-input-grp='{grp_idx}'][data-ai-input-idx='{ans_idx}']"
                    row_el = drawer.query_selector(row_sel)
                    if row_el:
                        try:
                            row_el.scroll_into_view_if_needed()
                            row_el.click(timeout=3000)
                        except:
                            try:
                                row_el.click(force=True)
                            except:
                                pass
                    time.sleep(0.3)

                    # 2. Verify selection; if input still unchecked, click the <input> or label text directly
                    if grp["type"] == "standard":
                        inp_el = drawer.query_selector(inp_sel)
                        if inp_el and not inp_el.is_checked():
                            try:
                                inp_el.click(force=True)
                            except:
                                pass
                        if inp_el and not inp_el.is_checked():
                            drawer.evaluate("""(root, sel) => {
                                const r = root.querySelector(sel);
                                if (r) {
                                    r.click();
                                    r.checked = true;
                                    r.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
                                    r.dispatchEvent(new Event('input', {bubbles: true}));
                                    r.dispatchEvent(new Event('change', {bubbles: true}));
                                }
                            }""", inp_sel)

                    radio_groups_answered += 1
                    time.sleep(0.6)
        except Exception as e:
            pass

        # Step 3.2: Handle CHECKBOXES strictly inside `drawer` (multi-select skills/locations or consent)
        checkboxes_answered = 0
        try:
            cb_data = drawer.evaluate("""(root) => {
                root.querySelectorAll('[data-ai-cb-idx]').forEach(el => el.removeAttribute('data-ai-cb-idx'));
                const isVis = (el) => el && ((el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0) || el.offsetParent !== null);
                const msgNodes = Array.from(root.querySelectorAll(
                    ".botMsg, .bot-msg, .chatbot-msg, div[class*='bot-message' i], div[class*='botMsg' i], div[class*='msgText' i], div[class*='question' i], p"
                )).filter(el => isVis(el) && !el.querySelector("input, button") && !(el.innerText || "").toLowerCase().includes("thank you for showing"));
                const lastMsg = msgNodes.length > 0 ? msgNodes[msgNodes.length - 1] : null;
                const isCurrentTurn = (el) => !lastMsg || (lastMsg.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING);

                const cbs = Array.from(root.querySelectorAll("input[type='checkbox']")).filter(cb => {
                    const row = (cb.id ? root.querySelector('label[for="' + CSS.escape(cb.id) + '"]') : null) || cb.closest('label') || cb.parentElement;
                    return (isVis(cb) || isVis(row)) && isCurrentTurn(cb) && !cb.disabled;
                });
                const anyChecked = cbs.some(cb => cb.checked);
                const items = cbs.map((cb, idx) => {
                    const row = (cb.id ? root.querySelector('label[for="' + CSS.escape(cb.id) + '"]') : null) || cb.closest('label') || cb.parentElement;
                    (row || cb).setAttribute('data-ai-cb-idx', String(idx));
                    return {
                        idx: idx,
                        checked: cb.checked,
                        label: (row ? row.innerText : '').trim()
                    };
                });
                return { anyChecked: anyChecked, items: items };
            }""", drawer)

            if cb_data and cb_data.get("items") and not cb_data.get("anyChecked"):
                skill_kws = ["react", "node", "javascript", "python", "java", "html", "css", "sql", "mongo", "full stack", "mern", "next", "express", "agree", "consent", "confirm", "terms", "certify", "pune", "mumbai", "bengaluru", "bangalore", "remote", "hybrid", "yes"]
                picked = []
                for it in cb_data["items"]:
                    if any(kw in it["label"].lower() for kw in skill_kws):
                        picked.append(it)
                if not picked:
                    picked = [cb_data["items"][0]]
                for it in picked[:3]:
                    cb_el = drawer.query_selector(f"[data-ai-cb-idx='{it['idx']}']")
                    if cb_el:
                        try:
                            cb_el.click()
                        except:
                            cb_el.click(force=True)
                        print(f"  [AI Checkbox]: Selected '{it['label'][:50]}'")
                        checkboxes_answered += 1
                        time.sleep(0.3)
        except Exception:
            pass

        # Step 3.5: If NO radio/checkbox was answered and an active 'Skip this question' appears AFTER the latest question, skip it
        if radio_groups_answered == 0 and checkboxes_answered == 0:
            skip_el = None
            try:
                has_active_skip = drawer.evaluate("""(root) => {
                    root.querySelectorAll('[data-ai-skip-target]').forEach(el => el.removeAttribute('data-ai-skip-target'));
                    const isVis = (el) => el && ((el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0) || el.offsetParent !== null);
                    const msgNodes = Array.from(root.querySelectorAll(
                        ".botMsg, .bot-msg, .chatbot-msg, div[class*='bot-message' i], div[class*='botMsg' i], div[class*='msgText' i], div[class*='question' i], p"
                    )).filter(el => isVis(el) && !el.querySelector("input, button") && !(el.innerText || "").toLowerCase().includes("thank you for showing"));
                    const lastMsg = msgNodes.length > 0 ? msgNodes[msgNodes.length - 1] : null;

                    const cands = Array.from(root.querySelectorAll("button, .chip, div[class*='chip' i], div[class*='skip' i], span, a, li")).filter(el => {
                        if (!isVis(el)) return false;
                        const t = (el.innerText || "").trim().toLowerCase();
                        return ["skip this question", "skip question", "skip"].includes(t);
                    });
                    // Only pick the last visible skip button that appears AFTER the latest bot message (so old chat history skips are ignored)
                    for (let i = cands.length - 1; i >= 0; i--) {
                        const c = cands[i];
                        if (!lastMsg || (lastMsg.compareDocumentPosition(c) & Node.DOCUMENT_POSITION_FOLLOWING)) {
                            c.setAttribute('data-ai-skip-target', '1');
                            return true;
                        }
                    }
                    return false;
                }""", drawer)
                if has_active_skip:
                    skip_el = drawer.query_selector("[data-ai-skip-target='1']")
            except:
                pass

            if skip_el:
                skip_state = f"skip:{question_text}"
                if skip_state == last_answered_state:
                    stuck_rounds += 1
                    if stuck_rounds >= 3:
                        print("  [!] Clicking 'Skip this question' did not advance chatbot. Aborting.")
                        return False
                else:
                    stuck_rounds = 0
                last_answered_state = skip_state

                print(f"  [AI] Found 'Skip this question' for '{question_text[:60]}'. Skipping to next question...")
                try:
                    skip_el.click()
                except:
                    try:
                        skip_el.click(force=True)
                    except:
                        try:
                            skip_el.evaluate("el => el.click()")
                        except:
                            pass
                time.sleep(2.0)

                try:
                    final_body = page.inner_text("body").lower() if page else ""
                    if any(s in final_body for s in ["successfully applied", "applied successfully", "application submitted"]):
                        print("  [✓] Application completed successfully!")
                        return True
                    new_drawer, _ = find_active_drawer(page)
                    if not new_drawer:
                        print("  [✓] Drawer closed after skipping. Application submitted!")
                        return True
                    if stuck_rounds >= 1:
                        click_save_if_present(page, new_drawer)
                except:
                    pass
                continue

        # Step 4: Handle CHAT TEXT INPUT strictly inside `drawer`
        chat_input = None
        for sel in [
            "input[placeholder*='Type message' i]", "input[placeholder*='type message' i]",
            "input[placeholder*='message here' i]", "input[placeholder*='example' i]",
            "textarea[placeholder*='Type message' i]", "textarea[placeholder*='type message' i]",
            "input[class*='chat-input' i]", "textarea[class*='chat' i]",
            "input:not([type='hidden']):not([type='radio']):not([type='checkbox']):not([type='file']):not([type='submit']):not([type='button'])",
            "textarea",
            "[contenteditable='true']"
        ]:
            try:
                els = drawer.query_selector_all(sel)
                for el in reversed(els):
                    if el and el.is_visible() and not el.is_disabled():
                        # Ignore old inputs from earlier chat turns unless it's the persistent chat box
                        is_current = drawer.evaluate("""(root, inp) => {
                            const ph = (inp.getAttribute('placeholder') || '').toLowerCase();
                            if (ph.includes('type message') || ph.includes('message here')) return true;
                            const msgNodes = Array.from(root.querySelectorAll(".botMsg, .bot-msg, .chatbot-msg, div[class*='bot-message' i], div[class*='botMsg' i], div[class*='msgText' i], div[class*='question' i], p"))
                                .filter(e => e.offsetParent !== null && !e.querySelector("input, button") && !(e.innerText || "").toLowerCase().includes("thank you for showing"));
                            const lastMsg = msgNodes.length > 0 ? msgNodes[msgNodes.length - 1] : null;
                            return !lastMsg || Boolean(lastMsg.compareDocumentPosition(inp) & Node.DOCUMENT_POSITION_FOLLOWING);
                        }""", el)
                        if is_current:
                            chat_input = el
                            break
                if chat_input:
                    break
            except:
                pass

        if chat_input and radio_groups_answered == 0 and checkboxes_answered == 0:
            try:
                curr_val = chat_input.evaluate("e => (e.value !== undefined ? e.value : e.innerText || '').trim()")
            except:
                curr_val = ""
            if not curr_val:
                q_for_input = question_text or "Answer recruiter question"
                answer = answer_hr_question(q_for_input)
                if not answer:
                    answer = "I have 1 year of hands-on experience in full-stack development with React, Node.js, and Python."
                if len(answer) > 250:
                    answer = answer[:250]

                print(f"  [AI Chat Reply]: '{answer[:60]}' for '{q_for_input[:60]}'")
                try:
                    is_ce = chat_input.evaluate("e => e.isContentEditable === true")
                    chat_input.click()
                    if is_ce:
                        page.keyboard.press("Control+A")
                        page.keyboard.press("Backspace")
                        page.keyboard.type(answer, delay=20)
                    else:
                        chat_input.fill("")
                        time.sleep(0.2)
                        chat_input.fill(answer)
                    chat_input.evaluate("el => { el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); }")
                    time.sleep(0.5)

                    # 1. Try sending via Enter
                    chat_input.press("Enter")
                    time.sleep(1.0)

                    # 2. Look for explicit Send button inside drawer
                    send_btn = drawer.query_selector("button[class*='send' i], span[class*='send' i], div[class*='send' i], button[type='submit']")
                    if send_btn and send_btn.is_visible() and not send_btn.is_disabled():
                        send_btn.click()
                        time.sleep(1.5)

                    # 3. In Naukri Campus drawer, the bottom Save button submits the current step
                    click_save_if_present(page, drawer)

                    # Check post-submit state
                    final_body = page.inner_text("body").lower() if page else ""
                    if "saveapply" in page.url.lower() or ("oops" in final_body and "incomplete" in final_body):
                        print("  [!] Application rejected due to incomplete information.")
                        return False

                    new_drawer, _ = find_active_drawer(page)
                    if not new_drawer or any(s in final_body for s in ["successfully applied", "applied successfully", "application submitted"]):
                        print("  [✓] Application completed successfully!")
                        return True

                    print("  [AI] Answer submitted. Waiting for chatbot's next question...")
                    time.sleep(1.5)
                    continue
                except Exception as e:
                    print(f"  [!] Chat input error: {e}")

        # Step 5: Handle CHOICE CHIPS strictly inside `drawer` (never click 'Skip this question' when answering)
        visible_chips = []
        for sel in [
            ".chip", "button[class*='chip' i]", "div[class*='chip' i]",
            "button[class*='choice' i]", "li.list-item", "button.list-item",
            "div[class*='quick-reply' i]", "div[class*='bot-options' i] button",
            "button[class*='option' i]"
        ]:
            try:
                chips = drawer.query_selector_all(sel)
                for c in chips:
                    if c.is_visible():
                        ct = c.inner_text().strip()
                        ctl = ct.lower()
                        if ct and ctl not in ["save", "saved", "submit", "apply", "send", "close", "cancel", "x"] and not ctl.startswith("skip"):
                            visible_chips.append(c)
            except:
                pass

        if visible_chips and radio_groups_answered == 0:
            options_list = [c.inner_text().strip() for c in visible_chips]
            ans = answer_hr_question(question_text or "Select option", options=options_list)
            try:
                idx = int(ans)
                if not (0 <= idx < len(visible_chips)):
                    idx = 0
            except:
                idx = 0

            chosen_chip = visible_chips[idx]
            chip_state = f"chip:{question_text}:{options_list[idx]}"
            if chip_state == last_answered_state:
                stuck_rounds += 1
                if stuck_rounds >= 3:
                    print("  [!] Chip click did not advance chatbot. Aborting.")
                    return False
            else:
                stuck_rounds = 0
            last_answered_state = chip_state

            print(f"  [AI Reply]: Clicking chip '{options_list[idx]}' for '{question_text[:60]}'")
            try:
                chosen_chip.click()
                time.sleep(2.0)
            except Exception:
                try:
                    chosen_chip.click(force=True)
                    time.sleep(2.0)
                except:
                    pass
            continue

        # Step 6: Handle STANDARD FORM INPUTS inside `drawer`
        form_inputs_answered = 0
        try:
            inputs = drawer.query_selector_all("input[type='text'], input[type='number'], textarea")
            for inp in inputs:
                if inp.is_visible() and not inp.is_disabled():
                    ph = (inp.get_attribute("placeholder") or "").lower()
                    if "search" in ph or "type message" in ph:
                        continue
                    val = inp.input_value().strip()
                    if not val:
                        lbl = inp.get_attribute("aria-label") or ph or question_text or "Answer"
                        ans = answer_hr_question(lbl) or "0"
                        inp.fill(ans[:200])
                        inp.evaluate("el => { el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); }")
                        print(f"  [AI Form Fill]: {lbl[:40]} → {ans}")
                        form_inputs_answered += 1
                        time.sleep(0.3)
        except:
            pass

        # Step 7: Handle DROPDOWNS (<select>) inside `drawer`
        selects_answered = 0
        try:
            selects = drawer.query_selector_all("select")
            for s in selects:
                if s.is_visible() and not s.is_disabled():
                    cur = s.evaluate("el => el.options[el.selectedIndex]?.text || ''").strip()
                    if not cur or cur.lower() in ["select", "choose", "--", "select an option", ""]:
                        opts = s.evaluate("""el => Array.from(el.options)
                            .map(o => ({text: o.text.trim(), value: o.value}))
                            .filter(o => o.text && !['select','choose','--',''].includes(o.text.toLowerCase()))""")
                        if opts:
                            ans_idx_str = answer_hr_question(question_text or "Select option", options=[o["text"] for o in opts])
                            try:
                                ans_idx = int(ans_idx_str)
                                if not (0 <= ans_idx < len(opts)):
                                    ans_idx = 0
                            except:
                                ans_idx = 0
                            chosen = opts[ans_idx]
                            s.select_option(value=chosen["value"]) if chosen["value"] else s.select_option(label=chosen["text"])
                            print(f"  [AI Select]: → {chosen['text']}")
                            selects_answered += 1
                            time.sleep(0.3)
        except:
            pass

        # Step 8: Check if all visible fields in drawer are filled before clicking SAVE
        unanswered_fields = False
        try:
            unanswered_fields = drawer.evaluate("""(root) => {
                const isVis = (el) => el && ((el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0) || el.offsetParent !== null);
                const msgNodes = Array.from(root.querySelectorAll(
                    ".botMsg, .bot-msg, .chatbot-msg, div[class*='bot-message' i], div[class*='botMsg' i], div[class*='msgText' i], div[class*='question' i], p"
                )).filter(el => isVis(el) && !el.querySelector("input, button") && !(el.innerText || "").toLowerCase().includes("thank you for showing"));
                const lastMsg = msgNodes.length > 0 ? msgNodes[msgNodes.length - 1] : null;
                const isCurrentTurn = (el) => !lastMsg || (lastMsg.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING);

                const radios = Array.from(root.querySelectorAll("input[type='radio']")).filter(r => {
                    const row = (r.id ? root.querySelector('label[for="' + CSS.escape(r.id) + '"]') : null) || r.closest('label') || r.parentElement;
                    return (isVis(r) || isVis(row)) && isCurrentTurn(r);
                });
                if (radios.length > 0) {
                    const byName = {};
                    radios.forEach((r) => {
                        let key = r.name;
                        if (!key) {
                            let p = r.parentElement;
                            while (p && p !== root && p.querySelectorAll("input[type='radio']").length < 2) {
                                p = p.parentElement;
                            }
                            key = p ? ('anon_' + Array.from(root.querySelectorAll('*')).indexOf(p)) : 'anon_default';
                        }
                        if (!byName[key]) byName[key] = [];
                        byName[key].push(r);
                    });
                    for (const rList of Object.values(byName)) {
                        if (!rList.some(r => r.checked)) return true;
                    }
                }
                const inputs = Array.from(root.querySelectorAll("input:not([type='hidden']):not([type='radio']):not([type='checkbox']):not([type='file']):not([type='submit']):not([type='button']), textarea")).filter(e => {
                    return isVis(e) && !e.disabled && !e.readOnly && isCurrentTurn(e);
                });
                for (const inp of inputs) {
                    if (!inp.value.trim()) return true;
                }
                return false;
            }""", drawer)
        except:
            pass

        if unanswered_fields:
            print("  [!] Unanswered questions or empty inputs detected inside drawer. Re-evaluating...")
            stuck_rounds += 1
            if stuck_rounds >= 3:
                print("  [!] Stuck on unanswered mandatory fields. Aborting.")
                return False
            continue

        answered_anything = (radio_groups_answered > 0 or checkboxes_answered > 0 or form_inputs_answered > 0 or selects_answered > 0)
        current_state = f"q:{question_text}_r:{radio_groups_answered}_i:{form_inputs_answered}_s:{selects_answered}"
        if current_state == last_answered_state and not answered_anything:
            stuck_rounds += 1
        else:
            stuck_rounds = 0
        last_answered_state = current_state

        if answered_anything:
            print("  [AI] Step answered. Clicking Save to advance/submit...")
            if click_save_if_present(page, drawer):
                time.sleep(2.5)
                try:
                    final_url = page.url.lower()
                    final_body = page.inner_text("body").lower()
                    if is_naukri_quota_expired(final_body):
                        print("  [!] Naukri daily quota expired!")
                        return "QUOTA_EXPIRED"
                    if "saveapply" in final_url or ("oops" in final_body and "incomplete" in final_body):
                        print("  [!] Naukri returned incomplete information error page.")
                        return False
                    if any(s in final_body for s in [
                        "successfully applied", "applied successfully", "application has been sent",
                        "already applied", "thank you for applying", "your application is submitted",
                        "application submitted successfully"
                    ]):
                        print("  [✓] Confirmed application success banner!")
                        return True
                except:
                    pass

                # Check if drawer closed or moved to the NEXT question
                new_drawer, _ = find_active_drawer(page)
                if not new_drawer:
                    print("  [✓] Drawer closed after Save. Application submitted!")
                    return True
                print("  [AI] Chatbot still active with next question. Continuing loop...")
                continue
        elif stuck_rounds >= 1:
            # All visible fields answered on screen — try enabled Save if present
            if click_save_if_present(page, drawer):
                time.sleep(2.5)
                try:
                    final_url = page.url.lower()
                    final_body = page.inner_text("body").lower()
                    if is_naukri_quota_expired(final_body):
                        print("  [!] Naukri daily quota expired!")
                        return "QUOTA_EXPIRED"
                    if "saveapply" in final_url or ("oops" in final_body and "incomplete" in final_body):
                        print("  [!] Naukri returned incomplete information error page.")
                        return False
                    if any(s in final_body for s in [
                        "successfully applied", "applied successfully", "application has been sent",
                        "already applied", "thank you for applying", "your application is submitted",
                        "application submitted successfully"
                    ]):
                        print("  [✓] Confirmed application success banner!")
                        return True
                except:
                    pass
                new_drawer, _ = find_active_drawer(page)
                if not new_drawer:
                    print("  [✓] Drawer closed after Save. Application submitted!")
                    return True
                continue
            elif stuck_rounds >= 3:
                print("  [!] No actionable questions or enabled Save button found in drawer.")
                return False

    return False

# Setup directories and files
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CHROMIUM_DATA_DIR = os.path.join(BASE_DIR, "naukri_data")
APPLIED_JOBS_FILE = os.path.join(BASE_DIR, "naukri_applied.json")
SKIPPED_JOBS_FILE = os.path.join(BASE_DIR, "naukri_skipped.json")
FAILED_JOBS_FILE = os.path.join(BASE_DIR, "naukri_failed.json")
REPORT_FILE = os.path.join(BASE_DIR, "naukri_final_report.md")

# Dynamic Candidate Profile
MCANDIDATE_PROFILE = get_candidate_profile_prompt()
RESUME_PATH = os.path.join(BASE_DIR, "resume.pdf")

# Pre-filtered All-India 0-2 yrs / Last 7 Days Search Queries
NAUKRI_SEARCH_QUERIES = [
    "https://www.naukri.com/software-developer-jobs?experience=0&jobAge=7",
    "https://www.naukri.com/full-stack-developer-mern-stack-developer-jobs?experience=0&jobAge=7",
    "https://www.naukri.com/react-js-frontend-developer-jobs?experience=0&jobAge=7",
    "https://www.naukri.com/backend-developer-node-js-python-java-jobs?experience=0&jobAge=7",
]

# Helpers
def human_delay(min_sec=1.0, max_sec=3.0):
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

def extract_naukri_job_id(url: str) -> str:
    """Extract canonical Naukri job ID from URL (prevents duplicate applications across query strings)."""
    if not url:
        return ""
    clean = url.split("?")[0].rstrip("/")
    m = re.search(r'-(\d{8,15})$', clean)
    if m:
        return m.group(1)
    return clean

def ensure_naukri_logged_in(page):
    """Zero-wait if already logged in; only pauses if login button is visible and user needs to sign in."""
    try:
        login_btn = page.query_selector("a#login_Layer, a:has-text('Login'), button:has-text('Login')")
        profile_icon = page.query_selector(".nI-gNb-drawer, div[class*='user-name'], img[alt*='profile' i]")
        if login_btn and login_btn.is_visible() and not (profile_icon and profile_icon.is_visible()):
            print("\n[!] Naukri login required. Waiting up to 60s for sign-in (auto-resumes immediately once logged in)...")
            for sec in range(60, 0, -1):
                profile_icon = page.query_selector(".nI-gNb-drawer, div[class*='user-name'], img[alt*='profile' i]")
                login_btn = page.query_selector("a#login_Layer, a:has-text('Login')")
                if (profile_icon and profile_icon.is_visible()) or not (login_btn and login_btn.is_visible()):
                    print("\n[✓] Login detected! Continuing automatically...")
                    return
                print(f"Waiting for login... {sec}s remaining.", end="\r")
                time.sleep(1)
            print("\n[!] Login wait finished. Proceeding...")
    except Exception:
        pass

applied_jobs = load_json_list(APPLIED_JOBS_FILE)
skipped_jobs = load_json_list(SKIPPED_JOBS_FILE)
failed_jobs = load_json_list(FAILED_JOBS_FILE)

applied_ids = set()
for job in applied_jobs:
    if job.get("id"):
        applied_ids.add(str(job["id"]))
    if job.get("url"):
        applied_ids.add(job["url"].split("?")[0])
        jid = extract_naukri_job_id(job["url"])
        if jid:
            applied_ids.add(jid)

skipped_ids = set()
for job in skipped_jobs:
    if job.get("id"):
        skipped_ids.add(str(job["id"]))
    if job.get("url"):
        skipped_ids.add(job["url"].split("?")[0])
        jid = extract_naukri_job_id(job["url"])
        if jid:
            skipped_ids.add(jid)

def record_skipped(job_id: str, clean_url: str, title: str, reason: str):
    if job_id:
        skipped_ids.add(job_id)
    if clean_url:
        skipped_ids.add(clean_url)
    skipped_jobs.append({"id": job_id, "url": clean_url, "title": title, "reason": reason})
    save_json(SKIPPED_JOBS_FILE, skipped_jobs)

def run_naukri():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Run without actually clicking submit.")
    parser.add_argument("--target", type=int, default=999999, help="Target number of applications to submit.")
    parser.add_argument("--max-cycles", type=int, default=0, help="Number of full query cycles to run (0 = infinite).")
    args = parser.parse_args()

    with sync_playwright() as p:
        print("Launching Google Chrome (Naukri Zero-Interaction Mode)...")
        context = p.chromium.launch_persistent_context(
            CHROMIUM_DATA_DIR,
            channel="chrome",
            headless=False,
            viewport={"width": 1280, "height": 800},
            args=["--start-maximized", "--disable-blink-features=AutomationControlled"]
        )
        page = context.pages[0] if context.pages else context.new_page()

        target_applications = getattr(args, 'target', 999999)
        max_cycles = getattr(args, 'max_cycles', 0)
        applications_done = 0

        anti_keywords = [
            "senior", "lead", "principal", "manager", "architect",
            "sales", "marketing", "bpo", "support", "sr ", "sr.", "head", "director", "vp",
            "staff", "3+", "4+", "5+", "6+"
        ]

        visited_ids = set()
        cycle = 0
        first_nav = True
        quota_expired = False

        while applications_done < target_applications and not quota_expired:
            cycle += 1
            if max_cycles > 0 and cycle > max_cycles:
                print(f"\n[✓] Completed {max_cycles} full cycle(s) on Naukri.")
                break

            print(f"\n{'='*65}\n  🟢 NAUKRI CYCLE {cycle} (0-2 Yrs | Last 7 Days | All India)\n{'='*65}")

            for q_idx, search_url in enumerate(NAUKRI_SEARCH_QUERIES):
                if applications_done >= target_applications or quota_expired:
                    break

                print(f"\n[+] Query {q_idx+1}/{len(NAUKRI_SEARCH_QUERIES)}: {search_url}")
                try:
                    page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
                except Exception as e:
                    print(f"  [!] Navigation note: {e}")

                if first_nav:
                    page.wait_for_timeout(2000)
                    ensure_naukri_logged_in(page)
                    first_nav = False

                empty_scroll_count = 0
                for page_num in range(1, 11):  # Up to 10 pages per query
                    if applications_done >= target_applications:
                        break

                    print(f"\n--- Scanning Page {page_num} ({applications_done} applied this run) ---")
                    try:
                        page.wait_for_selector("a.title", timeout=6000)
                    except:
                        pass
                    page.wait_for_timeout(2000)

                    job_cards = page.query_selector_all("div.srp-jobtuple-wrapper, article.jobTuple, div.jobTuple")
                    job_links = []
                    for card in job_cards:
                        try:
                            title_link = card.query_selector("a.title")
                            if not title_link:
                                continue
                            href = title_link.get_attribute("href") or ""
                            if "naukri.com/job-listings" not in href:
                                continue

                            clean_url = href.split("?")[0]
                            job_id = extract_naukri_job_id(clean_url)
                            card_title = title_link.inner_text().strip()

                            # Strict deduplication check BEFORE opening any tab
                            if (job_id and (job_id in applied_ids or job_id in skipped_ids or job_id in visited_ids)) or \
                               (clean_url in applied_ids or clean_url in skipped_ids or clean_url in visited_ids):
                                continue

                            # Date / freshness check (<= 7 days)
                            date_el = card.query_selector("span.job-post-day, span.date, span.postedDate, span[class*='date']")
                            if date_el:
                                date_text = date_el.inner_text().strip().lower()
                                if "month" in date_text or "30+" in date_text:
                                    continue
                                match = re.search(r'(\d+)\s*day', date_text)
                                if match and int(match.group(1)) > 7:
                                    continue

                            card_text = card.inner_text().lower()
                            if "company website" in card_text or "company site" in card_text:
                                record_skipped(job_id, clean_url, card_title, "external_company_site")
                                continue

                            # Anti-keyword filter on title
                            if any(ak in card_title.lower() for ak in anti_keywords):
                                record_skipped(job_id, clean_url, card_title, "anti_keyword")
                                continue

                            # Experience range check (skip if min exp > 2 yrs)
                            exp_match = re.search(r'(\d+)\s*-\s*(\d+)\s*yr', card_text)
                            if exp_match and int(exp_match.group(1)) > 2:
                                record_skipped(job_id, clean_url, card_title, "experience_gt_2")
                                continue

                            job_links.append((href, clean_url, job_id))
                        except:
                            pass

                    if len(job_links) == 0:
                        empty_scroll_count += 1
                        if empty_scroll_count >= 2:
                            print("  No more unapplied jobs on this query. Moving to next query...")
                            break
                        page.mouse.wheel(0, 2500)
                        page.wait_for_timeout(1500)
                        next_btn = page.query_selector("a.fright, span:has-text('Next'), a[rel='next'], button[class*='next'], a[class*='next'], a:has-text('Next')")
                        if next_btn and next_btn.is_visible():
                            next_btn.click(force=True)
                            page.wait_for_timeout(3000)
                            continue
                        break

                    empty_scroll_count = 0

                    for job_url, clean_url, job_id in job_links:
                        if applications_done >= target_applications or quota_expired:
                            break

                        if job_id:
                            visited_ids.add(job_id)
                        visited_ids.add(clean_url)
                        print(f"\nNavigating to: {clean_url}")

                        orig_page = None
                        new_page = None
                        try:
                            orig_page = context.new_page()
                            new_page = orig_page
                            new_page.goto(job_url, wait_until="domcontentloaded", timeout=25000)
                            human_delay(1.5, 2.5)

                            title_el = new_page.query_selector("h1")
                            job_title = title_el.inner_text().strip() if title_el else "Unknown Role"
                            print(f"Title: {job_title}")

                            page_body_init = ""
                            try:
                                page_body_init = new_page.inner_text("body").lower()
                            except:
                                pass

                            if "already applied" in page_body_init:
                                print("  [Skipped] Already applied previously. Recording ID to avoid future duplicates.")
                                applied_jobs.append({"id": job_id, "url": clean_url, "title": job_title, "status": "Already Applied"})
                                if job_id:
                                    applied_ids.add(job_id)
                                applied_ids.add(clean_url)
                                save_json(APPLIED_JOBS_FILE, applied_jobs)
                                continue

                            apply_btn = new_page.query_selector("button.apply-button, button:has-text('Apply'), a:has-text('Apply'), button[id*='apply']")
                            if not apply_btn or not apply_btn.is_visible():
                                print("  [Skipped] No active Apply button found (already applied or closed).")
                                record_skipped(job_id, clean_url, job_title, "no_apply_button")
                                continue

                            btn_text = apply_btn.inner_text().strip().lower()
                            btn_href = (apply_btn.get_attribute("href") or "").lower()

                            if "applied" in btn_text:
                                print("  [Skipped] Button shows Applied. Recording to prevent duplicates.")
                                applied_jobs.append({"id": job_id, "url": clean_url, "title": job_title, "status": "Already Applied"})
                                if job_id:
                                    applied_ids.add(job_id)
                                applied_ids.add(clean_url)
                                save_json(APPLIED_JOBS_FILE, applied_jobs)
                                continue

                            if "company website" in btn_text or "company site" in btn_text or (btn_href and "naukri.com" not in btn_href and btn_href.startswith("http")):
                                print(f"  [Skipped] External company site link ('{btn_text}').")
                                if btn_href and "naukri.com" not in btn_href.lower() and btn_href.startswith("http"):
                                    try:
                                        from company_careers_assistant import enqueue_external_career_url
                                        enqueue_external_career_url(btn_href, job_title, "Naukri", job_id)
                                    except Exception:
                                        pass
                                record_skipped(job_id, clean_url, job_title, "external_company_site")
                                continue

                            if args.dry_run:
                                print("  [Dry Run] Skipping actual Apply click.")
                                continue

                            print("  Found internal Apply button. Clicking...")
                            pages_before = len(context.pages)
                            apply_btn.click(force=True)
                            human_delay(2.0, 3.0)

                            if len(context.pages) > pages_before:
                                new_tab = context.pages[-1]
                                try:
                                    new_tab.wait_for_load_state("domcontentloaded", timeout=4000)
                                except:
                                    pass
                                new_tab_url = new_tab.url.lower()
                                if "naukri.com" in new_tab_url:
                                    print(f"  [→] Application opened in new Naukri tab: {new_tab_url}")
                                    new_page = new_tab
                                else:
                                    print(f"  [Skipped] Redirected to external site ({new_tab_url}).")
                                    try:
                                        from company_careers_assistant import enqueue_external_career_url
                                        enqueue_external_career_url(new_tab.url, job_title, "Naukri", job_id)
                                    except Exception:
                                        pass
                                    record_skipped(job_id, clean_url, job_title, "external_redirect")
                                    if not new_tab.is_closed():
                                        new_tab.close()
                                    continue

                            current_url = new_page.url.lower()
                            if "naukri.com" not in current_url:
                                print(f"  [Skipped] Redirected to external site ({current_url}).")
                                try:
                                    from company_careers_assistant import enqueue_external_career_url
                                    enqueue_external_career_url(new_page.url, job_title, "Naukri", job_id)
                                except Exception:
                                    pass
                                record_skipped(job_id, clean_url, job_title, "external_redirect")
                                continue

                            # Internal Naukri apply
                            human_delay(1.5, 2.5)
                            try:
                                curr_u = new_page.url.lower()
                                body_text = new_page.inner_text("body").lower()
                            except:
                                curr_u = ""
                                body_text = ""

                            if is_naukri_quota_expired(body_text):
                                print("\n[!] Naukri daily quota has expired! Stopping Naukri and switching to another platform...")
                                quota_expired = True
                                break
                            elif "saveapply" in curr_u or ("oops" in body_text and "incomplete" in body_text):
                                print("  [!] Application failed: Naukri returned 'Oops! Incomplete information' error page.")
                                success = False
                            elif "successfully applied" in body_text or "applied successfully" in body_text:
                                print("  [✓] Success! (Instant Apply)")
                                success = True
                            else:
                                res_chat = solve_naukri_chatbot(new_page, MCANDIDATE_PROFILE)
                                if res_chat == "QUOTA_EXPIRED":
                                    print("\n[!] Naukri daily quota has expired! Stopping Naukri and switching to another platform...")
                                    quota_expired = True
                                    break
                                success = bool(res_chat)
                                if success:
                                    try:
                                        time.sleep(2)
                                        final_u = new_page.url.lower()
                                        final_body = new_page.inner_text("body").lower()
                                        if is_naukri_quota_expired(final_body):
                                            print("\n[!] Naukri daily quota has expired! Stopping Naukri and switching to another platform...")
                                            quota_expired = True
                                            break
                                        if "saveapply" in final_u or ("oops" in final_body and "incomplete" in final_body):
                                            print("  [!] Post-chatbot error: Naukri still says incomplete information.")
                                            success = False
                                    except:
                                        pass

                            if success:
                                print("  ✅ Success! Application submitted.")
                                applied_jobs.append({"id": job_id, "url": clean_url, "title": job_title, "status": "Applied via AI"})
                                if job_id:
                                    applied_ids.add(job_id)
                                applied_ids.add(clean_url)
                                save_json(APPLIED_JOBS_FILE, applied_jobs)
                                applications_done += 1
                            else:
                                print("  [!] Application incomplete or reached dead end.")
                                failed_jobs.append({"id": job_id, "url": clean_url, "title": job_title, "reason": "Chatbot/form did not confirm submission"})
                                save_json(FAILED_JOBS_FILE, failed_jobs)

                            human_delay(1.0, 2.0)

                        except Exception as e:
                            error_msg = str(e)
                            print(f"  Error processing job: {error_msg}")
                            if "Target page, context or browser has been closed" in error_msg:
                                print("\n[!] Browser was closed manually. Stopping the application loop.")
                                return
                            failed_jobs.append({"id": job_id, "url": clean_url, "reason": error_msg})
                            save_json(FAILED_JOBS_FILE, failed_jobs)
                        finally:
                            for p_close in {new_page, orig_page}:
                                if p_close and not p_close.is_closed():
                                    try:
                                        p_close.close()
                                    except:
                                        pass

                    # Advance to next page via UI pagination
                    next_btn = page.query_selector("a.fright, a.styles_btn-secondary__, span:has-text('Next'), a[rel='next'], button[class*='next'], a[class*='next'], a:has-text('Next'), a:has-text('>')")
                    if next_btn and next_btn.is_visible():
                        print("Advancing to Next Page on Naukri...")
                        try:
                            next_btn.scroll_into_view_if_needed()
                            next_btn.click(force=True)
                            page.wait_for_timeout(3500)
                        except:
                            page.evaluate("btn => btn.click()", next_btn)
                            page.wait_for_timeout(3500)
                    else:
                        break

            if max_cycles == 0 and applications_done < target_applications and not quota_expired:
                print("\n[♾️ Infinite Mode] Completed all Naukri queries. Waiting 60s before re-scanning for fresh jobs...")
                for sec in range(60, 0, -1):
                    print(f"  Resuming in {sec}s...", end="\r")
                    time.sleep(1)

        print(f"\n[+] Finished Naukri run. Applied to {applications_done} new jobs.")

        report_path = os.path.join(BASE_DIR, "naukri_final_report.md")
        with open(report_path, "w", encoding="utf-8") as f:
            f.write("# Naukri Automated Application Report\n\n")
            f.write(f"**Total Applications:** {applications_done}\n\n")
            f.write("### Successfully Applied:\n")
            recent = applied_jobs[-applications_done:] if applications_done > 0 else []
            if recent:
                for job in recent:
                    f.write(f"- {job['title']} ([Link]({job['url']}))\n")
            else:
                f.write("No new applications submitted during this run.\n")

        print(f"Report saved to: {report_path}")

    if quota_expired:
        quota_file = os.path.join(BASE_DIR, "quota_state.json")
        state = {}
        if os.path.exists(quota_file):
            try:
                with open(quota_file, "r", encoding="utf-8") as qf:
                    state = json.load(qf)
            except:
                state = {}
        state["naukri_exhausted_date"] = datetime.now().strftime("%Y-%m-%d")
        save_json(quota_file, state)

        if max_cycles > 0:
            # Managed by unstoppable_runner.py -> exit code 2 signals quota exhaustion & immediate switch
            sys.exit(2)
        else:
            # Launched standalone -> automatically switch to LinkedIn -> Indeed -> Internshala -> Company Careers!
            runner_path = os.path.join(BASE_DIR, "unstoppable_runner.py")
            if os.path.exists(runner_path):
                print("\n[🚀] Switching immediately to LinkedIn -> Indeed -> Internshala -> Company Careers...")
                subprocess.run([sys.executable, runner_path, "--start-from", "linkedin"], cwd=BASE_DIR)

if __name__ == "__main__":
    run_naukri()