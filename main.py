import os
import sys
import subprocess
import argparse
from ai_provider import is_ai_available
from profile_manager import load_profile_data, get_candidate_profile_prompt
from qa_engine import load_qa_memory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

ALL_SCRIPTS = [
    ("Naukri", "naukri_assistant.py"),
    ("LinkedIn", "linkedin_assistant.py"),
    ("Indeed", "indeed_assistant.py"),
    ("Internshala", "internshala_assistant.py"),
    ("Company Careers", "company_careers_assistant.py"),
]

def clear_screen():
    os.system('cls' if os.name == 'nt' else 'clear')

def print_banner():
    print("=" * 65)
    print("      🚀 AUTONOMOUS 5-PLATFORM ZERO-INTERACTION JOB SUITE 🚀")
    print("=" * 65)

    ai_status = "✅ AI + QA Engine Active" if is_ai_available() else "🧠 QA Engine Memory & Heuristics Active"
    profile = load_profile_data()
    name = profile.get("personal_info", {}).get("full_name", "Yuvraj Bhatkar")
    qa_count = len(load_qa_memory())

    print(f" Candidate: {name}")
    print(f" Engine:    {ai_status}")
    print(f" QA Memory: {qa_count} Cached Recruiter Answers")
    print("=" * 65)

def run_script(script_name: str, extra_args=None):
    script_path = os.path.join(BASE_DIR, script_name)
    if not os.path.exists(script_path):
        print(f"[!] Script not found: {script_name}")
        return
    print(f"\n[+] Launching {script_name}...\n")
    cmd = [sys.executable, script_path] + (extra_args or [])
    try:
        subprocess.run(cmd, cwd=BASE_DIR)
    except KeyboardInterrupt:
        print(f"\n[!] Stopped {script_name}.")
    except Exception as e:
        print(f"\n[!] Error running {script_name}: {e}")

def view_profile_summary():
    clear_screen()
    print("=" * 65)
    print("                📄 CANDIDATE PROFILE SUMMARY")
    print("=" * 65)
    print(get_candidate_profile_prompt())
    print("=" * 65)
    input("\nPress ENTER to return to main menu...")

def view_qa_memory_summary():
    clear_screen()
    print("=" * 65)
    print("             🧠 QA MEMORY KNOWLEDGE BASE")
    print("=" * 65)
    memory = load_qa_memory()
    if not memory:
        print(" No cached recruiter answers yet.")
    else:
        print(f" Total Cached Q&A Pairs: {len(memory)}\n")
        for idx, (q, a) in enumerate(memory.items(), 1):
            print(f" [{idx}] Q: {q}")
            print(f"     A: {a}\n")
    print("=" * 65)
    input("\nPress ENTER to return to main menu...")

def main_menu():
    parser = argparse.ArgumentParser()
    parser.add_argument("--auto", action="store_true", help="Start infinite multi-platform rotation immediately with zero interaction.")
    args, _ = parser.parse_known_args()

    if args.auto:
        run_script("unstoppable_runner.py")
        return

    while True:
        clear_screen()
        print_banner()
        print("""
 Select an option:

  [1] 🟢 Naukri
  [2] 💼 LinkedIn
  [3] 🔍 Indeed
  [4] 🎓 Internshala
  [5] 🏢 Company Career Pages (Dynamic ATS + Direct Sites)

  [6] 🔄 Run All 5 Platforms Once Sequentially (1 Cycle Each)
  [7] ♾️ Run Infinite Rotation (Naukri -> LinkedIn -> Indeed -> Internshala -> Company Careers)
  [8] 📄 View Candidate Profile
  [9] 🧠 View Cached QA Memory
  [0] ❌ Exit
""")
        choice = input("Enter choice [0-9]: ").strip()

        if choice.isdigit() and 1 <= int(choice) <= 5:
            _, script = ALL_SCRIPTS[int(choice) - 1]
            run_script(script)
            input("\nApplication run finished. Press ENTER to return to menu...")
        elif choice == "6":
            print("\n[+] Running 1 cycle across Naukri, LinkedIn, Indeed, Internshala, and Company Career Pages...")
            for _, script in ALL_SCRIPTS:
                run_script(script, ["--max-cycles", "1"])
            input("\nFull Suite cycle finished. Press ENTER to return to menu...")
        elif choice == "7":
            run_script("unstoppable_runner.py")
            input("\nInfinite runner stopped. Press ENTER to return to menu...")
        elif choice == "8":
            view_profile_summary()
        elif choice == "9":
            view_qa_memory_summary()
        elif choice == "0":
            print("\nExiting. Good luck with your job search! 🚀")
            break
        else:
            print("[!] Invalid choice. Try again.")

if __name__ == "__main__":
    main_menu()
