import os
import json
import time
from playwright.sync_api import Page
from ai_provider import ask_ai, is_ai_available
from qa_engine import answer_hr_question

# Make sure this matches the path where the user stores their resume
RESUME_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "resume.pdf")

def solve_complex_form_with_ai(page: Page, profile: str, max_pages=5):
    """
    Attempts to autonomously fill out multi-page ATS/Naukri applications by scanning
    inputs, radios, checkboxes, and selects, using AI or QA Engine heuristics, and clicking Save/Next/Submit.
    """
    print("\n    [AI] Initiating Universal Form Filler...")
    ai_ready = is_ai_available()

    for page_num in range(max_pages):
        print(f"    [AI] Scanning page {page_num + 1}...")
        page.wait_for_timeout(2000)
        
        if page.is_closed():
            break
            
        # Upload resume if possible
        try:
            file_inputs = page.query_selector_all("input[type='file']")
            for file_in in file_inputs:
                if os.path.exists(RESUME_PATH):
                    print("    [AI] Found file upload, attaching resume.pdf...")
                    file_in.set_input_files(RESUME_PATH)
        except Exception as e:
            print(f"    [!] Error uploading file: {e}")
            
        # Collect all text/select inputs
        inputs = page.query_selector_all("input:not([type='hidden']):not([type='file']):not([type='submit']), textarea, select")
        
        if not inputs:
            print("    [AI] No input fields found on this page.")
        else:
            questions = []
            for idx, el in enumerate(inputs):
                tag_name = el.evaluate("el => el.tagName").lower()
                el_type = el.get_attribute("type") or "text"
                el_id = el.get_attribute("id") or ""
                el_name = el.get_attribute("name") or ""
                placeholder = el.get_attribute("placeholder") or ""
                
                # Try to find a label
                label_text = ""
                if el_id:
                    try:
                        label = page.query_selector(f"label[for='{el_id}']")
                        if label:
                            label_text = label.inner_text().strip()
                    except:
                        pass
                
                # Fallback to nearest text if no formal label exists
                if not label_text:
                    label_text = placeholder or el_name or el_id
                    
                questions.append({
                    "index": idx,
                    "tag": tag_name,
                    "type": el_type,
                    "label": label_text,
                    "id": el_id
                })
                
            if questions:
                answers = []
                if ai_ready:
                    print(f"    [AI] Found {len(questions)} inputs. Consulting AI...")
                    prompt = f"""
You are an AI assistant helping a candidate apply for a job.
Candidate Profile:
{profile}

The application form has the following input fields:
{json.dumps(questions, indent=2)}

INSTRUCTIONS:
- You MUST provide an answer for EVERY SINGLE field listed above.
- If a question asks about years of experience, notice period, location, salary expectations, or willingness to relocate, provide positive & realistic answers matching a fresh graduate (e.g. 0-1 years exp, Immediate joiner, willing to relocate, standard CTC).
- Respond ONLY with a valid JSON array of objects.

Each object must have:
- "index": the index of the field
- "value": the text to type, OR for checkboxes/radios, a boolean true/false, OR for select options, the option text.
"""
                    try:
                        res_text = ask_ai(prompt, system_prompt="You are an AI assistant helping a candidate fill job applications.")
                        if res_text and res_text.strip():
                            text = res_text.replace('```json', '').replace('```', '').strip()
                            answers = json.loads(text)
                    except Exception as e:
                        print(f"    [!] AI Generation Note: {e} (Using QA Engine heuristics)")

                for ans in answers:
                    idx = ans.get("index")
                    val = ans.get("value")
                    if idx is not None and idx < len(inputs):
                        el = inputs[idx]
                        q = questions[idx]
                        try:
                            if q["type"] in ["checkbox", "radio"]:
                                if val:
                                    label = page.query_selector(f"label[for='{q['id']}']") if q['id'] else None
                                    if label:
                                        label.click(force=True)
                                    else:
                                        parent_label = el.evaluate_handle("el => el.closest('label')")
                                        if parent_label:
                                            parent_label.as_element().click(force=True)
                                        else:
                                            el.click(force=True)
                            elif q["tag"] == "select":
                                el.select_option(label=str(val))
                            else:
                                el.fill(str(val))
                        except Exception as e:
                            print(f"    [!] Error filling field {q['label']}: {e}")

                # QA Engine deterministic fallback pass for any remaining empty inputs, selects, radios, or checkboxes
                for idx, el in enumerate(inputs):
                    try:
                        if not el.is_visible() or el.is_disabled():
                            continue
                        q = questions[idx]
                        lbl = q["label"] or "Answer"
                        if q["tag"] in ["input", "textarea"] and q["type"] not in ["checkbox", "radio", "hidden", "file", "submit", "button"]:
                            if not el.input_value().strip():
                                ans_val = answer_hr_question(lbl) or "0"
                                el.fill(str(ans_val)[:200])
                        elif q["tag"] == "select":
                            cur = el.evaluate("s => s.options[s.selectedIndex]?.text || ''").strip().lower()
                            if not cur or cur in ["select", "choose", "--", "select an option"]:
                                opts = el.evaluate("s => Array.from(s.options).map(o => ({t: o.text.trim(), v: o.value})).filter(o => o.t && !['select','choose','--',''].includes(o.t.toLowerCase()))")
                                if opts:
                                    idx_str = answer_hr_question(lbl, options=[o["t"] for o in opts])
                                    opt_i = int(idx_str) if idx_str.isdigit() and 0 <= int(idx_str) < len(opts) else 0
                                    el.select_option(value=opts[opt_i]["v"]) if opts[opt_i]["v"] else el.select_option(label=opts[opt_i]["t"])
                        elif q["type"] == "checkbox" and not el.is_checked():
                            if any(w in lbl.lower() for w in ["agree", "terms", "consent", "confirm", "certify", "yes"]):
                                el.click(force=True)
                    except:
                        pass
        
        # Look for a Save, Next, or Submit button
        submit_btn = None
        selectors = [
            "button:has-text('Save & Apply')", "button:has-text('Save and Apply')",
            "button:has-text('Submit')", "button:has-text('Save')",
            "button:has-text('Apply')", "button:has-text('Next')",
            "button:has-text('Continue')", "input[type='submit']",
            "a:has-text('Submit Application')"
        ]
        
        for sel in selectors:
            try:
                submit_btn = page.query_selector(sel)
                if submit_btn and submit_btn.is_visible():
                    break
            except:
                pass
                
        if submit_btn:
            btn_text = submit_btn.inner_text().strip() or submit_btn.get_attribute("value") or "Submit"
            print(f"    [AI] Clicking '{btn_text}'...")
            submit_btn.click(force=True)
            page.wait_for_timeout(4000) # Wait for page load or validation errors
            
            # Check for generic failure messages on the page
            try:
                if page.query_selector("text='Oops! Your application was not accepted', text='incomplete information'"):
                    print("    [!] 'Incomplete information' error detected! Form submission failed.")
                    return False
            except:
                pass
            
            # If the URL implies success or we closed the tab, we are done
            if page.is_closed():
                print("    [AI] Tab closed. Assuming success.")
                return True
                
            if "success" in page.url.lower() or "thank" in page.url.lower() or "applied" in page.url.lower():
                print("    [AI] Success URL detected!")
                return True
        else:
            print("    [AI] No obvious Next/Submit button found. Stopping form traversal.")
            break
            
    print("    [AI] Form traversal completed or max pages reached.")
    return True
