"""Desktop UI for Synthetic Typing Bot."""
import json
import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from types import SimpleNamespace

import bot
import licensing

EDITOR_LABELS = {"Visual Studio Code": "vscode", "Visual Studio": "vs"}
EDITOR_KEYS = {v: k for k, v in EDITOR_LABELS.items()}
VSCODE_MODES = {
    "Smart Assist (Extensions & Auto-complete)": "smart",
    "Raw Isolated (No Extensions)": "raw",
    "Existing VS Code": "existing",
}
VSCODE_MODE_KEYS = {v: k for k, v in VSCODE_MODES.items()}
CURSOR_GUARDS = {
    "Auto-return cursor to typing spot": "return",
    "Pause if cursor moved": "pause",
}
CURSOR_GUARD_KEYS = {v: k for k, v in CURSOR_GUARDS.items()}


class TkHooks(bot.UIHooks):
    """Thread-safe bridge from bot.run() worker thread to tkinter main thread."""

    def __init__(self, msg_queue, root):
        self.q = msg_queue
        self.root = root

    def log(self, msg=""):
        self.q.put(("log", str(msg)))

    def status(self, msg):
        self.q.put(("status", str(msg)))

    def progress(self, name, pct, done, total, abort_hotkey):
        self.q.put(("progress", (name, pct, done, total, abort_hotkey)))

    def _ask_main(self, fn):
        ev, box = threading.Event(), {}
        self.q.put(("ask", (fn, ev, box)))
        ev.wait()
        return box["result"]

    def confirm(self, title, prompt):
        return self._ask_main(lambda: messagebox.askyesno(title, prompt, parent=self.root))

    def ask_non_ascii(self, rel, lines):
        def prompt():
            ans = messagebox.askyesnocancel(
                "Non-ASCII characters",
                f"{rel} has non-ASCII/control characters on lines {lines}.\n\n"
                "Yes = Type as Unicode\nNo = Skip those characters\nCancel = Abort",
                parent=self.root,
            )
            return "t" if ans is True else "s" if ans is False else "a"
        return self._ask_main(prompt)

    def ask_existing(self, dest):
        def prompt():
            ans = messagebox.askyesnocancel(
                "Output file exists",
                f"{dest} already exists.\n\n"
                "Yes = Overwrite it\nNo = I moved/closed it (retry)\nCancel = Abort",
                parent=self.root,
            )
            return "overwrite" if ans is True else "retry" if ans is False else "quit"
        return self._ask_main(prompt)

    def confirm_checklist(self, text):
        return self._ask_main(
            lambda: messagebox.askokcancel("Confirm Editor Settings", text, parent=self.root)
        )


class ToolTip:
    """Floating hover explanation that appears over an option and disappears on leave/click."""

    def __init__(self, widget, text, delay_ms=300):
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self._after_id = None
        self._tip = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")
        widget.bind("<Destroy>", self._hide, add="+")

    def _schedule(self, _event=None):
        self._cancel()
        self._after_id = self.widget.after(self.delay_ms, self._show)

    def _cancel(self):
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _show(self):
        if self._tip is not None or not self.widget.winfo_exists():
            return
        x = self.widget.winfo_rootx() + 14
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        tip.wm_attributes("-topmost", True)
        lbl = tk.Label(
            tip,
            text=self.text,
            justify="left",
            background="#23272e",
            foreground="#f5f7fa",
            relief="solid",
            borderwidth=1,
            padx=8,
            pady=5,
            wraplength=320,
            font=("Segoe UI", 9),
        )
        lbl.pack()
        tip.update_idletasks()
        sw, sh = tip.winfo_screenwidth(), tip.winfo_screenheight()
        tw, th = tip.winfo_reqwidth(), tip.winfo_reqheight()
        if x + tw > sw - 8:
            x = max(8, sw - tw - 8)
        if y + th > sh - 8:
            y = max(8, self.widget.winfo_rooty() - th - 6)
        tip.wm_geometry(f"+{x}+{y}")
        self._tip = tip

    def _hide(self, _event=None):
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None


def attach_tooltip(widgets, text):
    for w in (widgets if isinstance(widgets, (list, tuple)) else (widgets,)):
        ToolTip(w, text)


class ActivationDialog(tk.Toplevel):
    """Modal dialog for M-Pesa (Tuma.co.ke) payment or entering a product key."""

    def __init__(self, parent, cfg, price_kes=500, reason_msg="", on_activated=None):
        super().__init__(parent)
        self.cfg = cfg
        self.on_activated = on_activated
        self.polling = False
        self.order_id = None
        self.order_secret = ""
        self.title("Activate TypingBot")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        pad = {"padx": 8, "pady": 4}
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)

        if reason_msg:
            ttk.Label(body, text=reason_msg, foreground="#b00020", wraplength=420).grid(
                row=0, column=0, columnspan=2, sticky="w", pady=(0, 8)
            )

        # M-Pesa / Tuma Checkout section
        pay_box = ttk.LabelFrame(body, text=f"Pay with M-Pesa (KES {price_kes:g}) — Key sent to Email & WhatsApp", padding=10)
        pay_box.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        pay_box.columnconfigure(1, weight=1)

        self.var_email = tk.StringVar()
        self.var_phone = tk.StringVar()
        ttk.Label(pay_box, text="Email:").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(pay_box, textvariable=self.var_email, width=34).grid(row=0, column=1, sticky="ew", **pad)
        ttk.Label(pay_box, text="WhatsApp / M-Pesa Phone:").grid(row=1, column=0, sticky="w", **pad)
        ttk.Entry(pay_box, textvariable=self.var_phone, width=34).grid(row=1, column=1, sticky="ew", **pad)

        self.btn_pay = ttk.Button(pay_box, text=f"Pay KES {price_kes:g} via M-Pesa", command=self._start_payment)
        self.btn_pay.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 4))

        self.var_pay_status = tk.StringVar(value="Enter your email & Safaricom/M-Pesa number (e.g. 0712345678).")
        ttk.Label(pay_box, textvariable=self.var_pay_status, wraplength=400).grid(
            row=3, column=0, columnspan=2, sticky="w", **pad
        )

        # Product Key activation section
        key_box = ttk.LabelFrame(body, text="Already have a Product Key?", padding=10)
        key_box.grid(row=2, column=0, columnspan=2, sticky="ew")
        key_box.columnconfigure(1, weight=1)

        self.var_key = tk.StringVar()
        ttk.Label(key_box, text="Product Key:").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(key_box, textvariable=self.var_key, width=34).grid(row=0, column=1, sticky="ew", **pad)
        self.btn_key = ttk.Button(key_box, text="Activate Key", command=self._activate_key)
        self.btn_key.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))

        self.protocol("WM_DELETE_WINDOW", self._close)

    def _close(self):
        self.polling = False
        self.destroy()

    def _start_payment(self):
        email = self.var_email.get().strip()
        phone = self.var_phone.get().strip()
        if not email or not phone:
            messagebox.showwarning("Missing details", "Enter both your email and WhatsApp/M-Pesa phone number.", parent=self)
            return
        self.btn_pay.config(state="disabled")
        self.var_pay_status.set("Sending M-Pesa STK Push prompt to your phone...")

        def worker():
            try:
                res = licensing.start_checkout(email, phone, self.cfg)
                self.order_id = res["order_id"]
                self.order_secret = res.get("order_secret", "")
                self.after(0, lambda: self._begin_poll(res.get("message", "Enter your M-Pesa PIN on your phone...")))
            except Exception as e:
                self.after(0, lambda err=str(e): self._pay_error(err))

        threading.Thread(target=worker, daemon=True).start()

    def _pay_error(self, msg):
        self.polling = False
        if self.winfo_exists():
            self.btn_pay.config(state="normal")
            self.var_pay_status.set(f"Error: {msg}")

    def _begin_poll(self, msg):
        if not self.winfo_exists():
            return
        self.polling = True
        self.var_pay_status.set(msg)
        self.after(3000, self._poll_step)

    def _poll_step(self):
        if not self.polling or not self.winfo_exists() or not self.order_id:
            return

        def worker():
            try:
                res = licensing.poll_order(self.order_id, self.order_secret, self.cfg)
                self.after(0, lambda r=res: self._handle_poll(r))
            except Exception:
                if self.polling and self.winfo_exists():
                    self.after(3000, self._poll_step)

        threading.Thread(target=worker, daemon=True).start()

    def _handle_poll(self, res):
        if not self.winfo_exists():
            return
        status = res.get("status")
        if status == "paid":
            self.polling = False
            key = res.get("license_key", "")
            messagebox.showinfo(
                "Activated",
                f"Payment received! TypingBot is now unlocked.\n\nProduct Key: {key}\n"
                "A copy has also been sent to your Email & WhatsApp.",
                parent=self,
            )
            if self.on_activated:
                self.on_activated()
            self.destroy()
        elif status == "failed":
            self._pay_error(res.get("result_desc") or "Payment was cancelled or failed.")
        else:
            self.after(3000, self._poll_step)

    def _activate_key(self):
        key = self.var_key.get().strip()
        if not key:
            messagebox.showwarning("Product Key", "Enter your product key first.", parent=self)
            return
        self.btn_key.config(state="disabled")

        def worker():
            try:
                payload = licensing.activate_key(key, self.cfg)
                self.after(0, lambda p=payload: self._key_ok(p))
            except Exception as e:
                self.after(0, lambda err=str(e): self._key_err(err))

        threading.Thread(target=worker, daemon=True).start()

    def _key_ok(self, payload):
        if not self.winfo_exists():
            return
        messagebox.showinfo("Activated", f"TypingBot activated ({licensing.mask_key(payload.get('license_key'))}).", parent=self)
        if self.on_activated:
            self.on_activated()
        self.destroy()

    def _key_err(self, msg):
        if not self.winfo_exists():
            return
        self.btn_key.config(state="normal")
        messagebox.showerror("Activation Failed", msg, parent=self)


class TypingBotApp:
    """Tkinter desktop application wrapping bot.py."""

    def __init__(self, root):
        self.root = root
        self.root.title("TypingBot")
        self.root.geometry("920x740")
        self.root.minsize(780, 620)

        self.cfg_path = bot.default_config_path()
        self.raw_cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.resolved_cfg = bot.resolve_cfg_paths(self.raw_cfg)

        self.q = queue.Queue()
        self.session = None
        self.worker = None
        self.file_root = None
        self.file_order = []
        self.access_state = {"status": "checking", "seconds_remaining": None, "price_kes": 500}
        self.trial_prompted = False
        self.activation_dlg = None

        self._build_ui()
        self._load_into_form()
        self._refresh_resume_state(announce=True)
        self._refresh_access(prompt_on_block=True)
        self.root.after(80, self._poll_queue)
        self.root.after(1000, self._tick_trial)

    def _build_ui(self):
        pad = {"padx": 6, "pady": 3}
        main = ttk.Frame(self.root, padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(4, weight=1)

        # 0. Trial / License Bar
        lic_bar = ttk.Frame(main)
        lic_bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        lic_bar.columnconfigure(0, weight=1)
        self.var_license_banner = tk.StringVar(value="Checking license / 7-minute trial...")
        self.lbl_license = ttk.Label(lic_bar, textvariable=self.var_license_banner, font=("Segoe UI", 9, "bold"))
        self.lbl_license.grid(row=0, column=0, sticky="w")
        self.btn_recheck = ttk.Button(lic_bar, text="Retry Check", command=lambda: self._refresh_access(prompt_on_block=False))
        self.btn_recheck.grid(row=0, column=1, padx=(0, 6))
        self.btn_activate = ttk.Button(lic_bar, text="Pay / Activate", command=lambda: self._open_activation())
        self.btn_activate.grid(row=0, column=2, sticky="e")
        attach_tooltip(self.lbl_license, "Shows whether TypingBot is licensed or how much of your 7-minute free trial remains.")
        attach_tooltip(self.btn_recheck, "Re-check your trial timer or license status with the licensing server.")
        attach_tooltip(self.btn_activate, "Pay via M-Pesa (Tuma) to receive your key by Email & WhatsApp, or enter an existing product key.")

        # 1. Project & File Selection
        proj = ttk.LabelFrame(main, text="Project & File Selection", padding=8)
        proj.grid(row=1, column=0, sticky="nsew", pady=(0, 6))
        proj.columnconfigure(1, weight=1)

        self.var_source = tk.StringVar()
        lbl_src = ttk.Label(proj, text="Project / File:")
        lbl_src.grid(row=0, column=0, sticky="w", **pad)
        ent_src = ttk.Entry(proj, textvariable=self.var_source)
        ent_src.grid(row=0, column=1, sticky="ew", **pad)
        attach_tooltip((lbl_src, ent_src), "Path to the original source project folder or single file you want TypingBot to duplicate.")

        btns_src = ttk.Frame(proj)
        btns_src.grid(row=0, column=2, sticky="e")
        b_fld = ttk.Button(btns_src, text="Folder...", command=self._browse_folder)
        b_fld.pack(side="left", padx=2)
        b_fil = ttk.Button(btns_src, text="File...", command=self._browse_file)
        b_fil.pack(side="left", padx=2)
        b_scn = ttk.Button(btns_src, text="Scan", command=self._scan_source)
        b_scn.pack(side="left", padx=2)
        attach_tooltip(b_fld, "Browse for a source project folder to duplicate with its subfolder structure.")
        attach_tooltip(b_fil, "Browse for a single source file to type.")
        attach_tooltip(b_scn, "Re-scan the chosen folder using the file extensions filter below.")

        self.var_exts = tk.StringVar()
        lbl_exts = ttk.Label(proj, text="Extensions:")
        lbl_exts.grid(row=1, column=0, sticky="w", **pad)
        ent_exts = ttk.Entry(proj, textvariable=self.var_exts)
        ent_exts.grid(row=1, column=1, sticky="ew", **pad)
        attach_tooltip((lbl_exts, ent_exts), "Comma-separated file extensions to include when scanning a project folder (e.g. .cs, .ts, .tsx, .php, .html, .css).")
        self.var_count = tk.StringVar(value="0 / 0 files selected")
        ttk.Label(proj, textvariable=self.var_count).grid(row=1, column=2, sticky="e", **pad)

        list_frame = ttk.Frame(proj)
        list_frame.grid(row=2, column=0, columnspan=3, sticky="nsew", pady=(4, 0))
        list_frame.columnconfigure(0, weight=1)
        self.listbox = tk.Listbox(list_frame, selectmode="extended", height=7, exportselection=False)
        sb = ttk.Scrollbar(list_frame, orient="vertical", command=self.listbox.yview)
        self.listbox.config(yscrollcommand=sb.set)
        self.listbox.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.listbox.bind("<<ListboxSelect>>", lambda _e: self._update_count())
        attach_tooltip(self.listbox, "Files are typed in order from top to bottom. Ctrl/Shift-click to choose which files to include.")

        order_btns = ttk.Frame(list_frame)
        order_btns.grid(row=0, column=2, sticky="ns", padx=(6, 0))
        for text, fn, tip in (
            ("Select All", lambda: self._select_all(True), "Select every scanned file for typing."),
            ("Clear", lambda: self._select_all(False), "Deselect all files."),
            ("Move Up", lambda: self._move_item(-1), "Move the active file earlier in the typing sequence."),
            ("Move Down", lambda: self._move_item(1), "Move the active file later in the typing sequence."),
        ):
            btn = ttk.Button(order_btns, text=text, width=11, command=fn)
            btn.pack(pady=2)
            attach_tooltip(btn, tip)

        # 2. IDE & Constraints
        mid = ttk.Frame(main)
        mid.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        mid.columnconfigure(0, weight=1)
        mid.columnconfigure(1, weight=1)

        ide = ttk.LabelFrame(mid, text="Open With (IDE) & Output", padding=8)
        ide.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        ide.columnconfigure(1, weight=1)

        self.var_editor = tk.StringVar()
        lbl_ed = ttk.Label(ide, text="Open With:")
        lbl_ed.grid(row=0, column=0, sticky="w", **pad)
        cb = ttk.Combobox(ide, textvariable=self.var_editor, values=list(EDITOR_LABELS.keys()), state="readonly")
        cb.grid(row=0, column=1, columnspan=2, sticky="ew", **pad)
        cb.bind("<<ComboboxSelected>>", lambda _e: self._on_editor_change())
        attach_tooltip((lbl_ed, cb), "Choose which editor launches and receives the typing: Visual Studio Code or Visual Studio IDE.")

        self.var_ide_path = tk.StringVar()
        lbl_ide = ttk.Label(ide, text="IDE Exe (opt):")
        lbl_ide.grid(row=1, column=0, sticky="w", **pad)
        ent_ide = ttk.Entry(ide, textvariable=self.var_ide_path)
        ent_ide.grid(row=1, column=1, sticky="ew", **pad)
        b_ide = ttk.Button(ide, text="...", width=3, command=self._browse_ide)
        b_ide.grid(row=1, column=2, **pad)
        attach_tooltip((lbl_ide, ent_ide, b_ide), "Optional custom path to Code.exe or devenv.exe. Leave blank to auto-detect.")

        self.var_output = tk.StringVar()
        lbl_out = ttk.Label(ide, text="Output Folder:")
        lbl_out.grid(row=2, column=0, sticky="w", **pad)
        ent_out = ttk.Entry(ide, textvariable=self.var_output)
        ent_out.grid(row=2, column=1, sticky="ew", **pad)
        b_out = ttk.Button(ide, text="...", width=3, command=self._browse_output)
        b_out.grid(row=2, column=2, **pad)
        attach_tooltip((lbl_out, ent_out, b_out), "Destination folder where the duplicated project files and subfolders are created. Must be outside the source folder.")

        self.var_vscode_mode = tk.StringVar()
        lbl_vsm = ttk.Label(ide, text="VS Code Mode:")
        lbl_vsm.grid(row=3, column=0, sticky="w", **pad)
        self.cb_vsmode = ttk.Combobox(ide, textvariable=self.var_vscode_mode, values=list(VSCODE_MODES.keys()), state="readonly")
        self.cb_vsmode.grid(row=3, column=1, columnspan=2, sticky="ew", **pad)
        attach_tooltip(
            (lbl_vsm, self.cb_vsmode),
            "Smart Assist keeps your extensions, auto-closing quotes/brackets, and IntelliSense active while ensuring an exact copy.\n"
            "Raw Isolated disables extensions for pure keystroke replay.\n"
            "Existing VS Code opens in your current window.",
        )

        self.var_cursor_guard = tk.StringVar()
        lbl_cg = ttk.Label(ide, text="Cursor Guard:")
        lbl_cg.grid(row=4, column=0, sticky="w", **pad)
        cb_cg = ttk.Combobox(ide, textvariable=self.var_cursor_guard, values=list(CURSOR_GUARDS.keys()), state="readonly")
        cb_cg.grid(row=4, column=1, columnspan=2, sticky="ew", **pad)
        attach_tooltip(
            (lbl_cg, cb_cg),
            "Protects against clicking inside already-written code:\n"
            "• Auto-return: snaps the cursor back to the active typing spot.\n"
            "• Pause if moved: pauses and saves progress immediately.",
        )

        self.var_elevated = tk.BooleanVar()
        self.var_secrets = tk.BooleanVar()
        flags = ttk.Frame(ide)
        flags.grid(row=5, column=0, columnspan=3, sticky="w", **pad)
        chk_adm = ttk.Checkbutton(flags, text="Require Admin", variable=self.var_elevated)
        chk_adm.pack(side="left", padx=(0, 12))
        chk_sec = ttk.Checkbutton(flags, text="Allow secrets", variable=self.var_secrets)
        chk_sec.pack(side="left")
        attach_tooltip(chk_adm, "Elevate TypingBot via UAC so it matches an Administrator Visual Studio window (leave unchecked for VS Code).")
        attach_tooltip(chk_sec, "Allow typing files that look like they contain API keys, tokens, or .env credentials (otherwise refused for safety).")

        spd = ttk.LabelFrame(mid, text="Typing Speed & Time Constraints", padding=8)
        spd.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        for col in (1, 3):
            spd.columnconfigure(col, weight=1)

        self.var_min_ms = tk.StringVar()
        self.var_max_ms = tk.StringVar()
        self.var_median_ms = tk.StringVar()
        self.var_max_minutes = tk.StringVar()
        self.var_tempo_min = tk.StringVar()
        self.var_tempo_max = tk.StringVar()
        self.var_think = tk.StringVar()
        self.var_char_err = tk.StringVar()
        self.var_word_err = tk.StringVar()
        self.var_seed = tk.StringVar()
        self.var_lines = tk.StringVar()
        self.var_countdown = tk.StringVar()

        fields = [
            (0, 0, "Min Delay (ms):", self.var_min_ms, "Fastest allowed pause between keystrokes in milliseconds (lower = faster bursts)."),
            (0, 2, "Max Delay (ms):", self.var_max_ms, "Longest regular pause between keystrokes in milliseconds before thinking/line pauses."),
            (1, 0, "Median (ms):", self.var_median_ms, "Typical base delay per keystroke in milliseconds (higher = slower overall typing)."),
            (1, 2, "Max Time (min, 0=unlim):", self.var_max_minutes, "Maximum running time in minutes before stopping & saving progress (0 = no time cap)."),
            (2, 0, "Tempo Min:", self.var_tempo_min, "Fastest burst speed multiplier (< 1.0 speeds up short fluent runs)."),
            (2, 2, "Tempo Max:", self.var_tempo_max, "Slowest burst speed multiplier (> 1.0 creates slower, thoughtful stretches)."),
            (3, 0, "Char Error Rate:", self.var_char_err, "Probability (0–1) of making a character typo and backspacing to fix it (e.g. 0.035 = 3.5%)."),
            (3, 2, "Word Error Rate:", self.var_word_err, "Probability (0–1) of mistyping a whole word and retyping it (used in Raw mode)."),
            (4, 0, "Think Prob:", self.var_think, "Probability (0–1) of pausing 1.4–4.5s mid-typing as if stopping to think."),
            (4, 2, "Start Delay (s):", self.var_countdown, "Seconds to wait after launching the editor before typing begins (default 7s)."),
            (5, 0, "Lines (e.g. 1-40):", self.var_lines, "Optional line range (e.g. 1-40) to type only part of a file. Leave blank for the whole file."),
            (5, 2, "Seed (opt):", self.var_seed, "Optional integer seed for reproducible error/timing plans. Leave blank for random."),
        ]
        for r, c, label, var, tip in fields:
            lbl = ttk.Label(spd, text=label)
            lbl.grid(row=r, column=c, sticky="w", **pad)
            ent = ttk.Entry(spd, textvariable=var, width=10)
            ent.grid(row=r, column=c + 1, sticky="ew", **pad)
            attach_tooltip((lbl, ent), tip)

        # 3. Controls & Progress
        ctrl = ttk.Frame(main)
        ctrl.grid(row=3, column=0, sticky="ew", pady=(0, 6))
        ctrl.columnconfigure(7, weight=1)

        self.btn_save = ttk.Button(ctrl, text="Save Config", command=self._save_config)
        self.btn_dry = ttk.Button(ctrl, text="Dry Run", command=lambda: self._start_run(dry_run=True))
        self.btn_start = ttk.Button(ctrl, text="Start Typing", command=lambda: self._start_run(dry_run=False))
        self.btn_resume = ttk.Button(ctrl, text="Resume", command=lambda: self._start_run(resume=True))
        self.btn_clear_prog = ttk.Button(ctrl, text="Clear Saved", command=self._clear_progress)
        self.btn_pause = ttk.Button(ctrl, text="Pause", command=self._toggle_pause, state="disabled")
        self.btn_abort = ttk.Button(ctrl, text="Abort", command=self._abort_run, state="disabled")

        btn_tips = [
            (self.btn_save, "Save your current settings into config.json as the default for future runs."),
            (self.btn_dry, "Preview matched files, character counts, planned errors, and estimated duration without typing."),
            (self.btn_start, "Launch the selected IDE, count down, and start typing (auto-resumes if paused progress matches)."),
            (self.btn_resume, "Pick up from the exact saved keystroke/file where you last paused or stopped."),
            (self.btn_clear_prog, "Delete saved pause progress so the next run starts fresh from the beginning."),
            (self.btn_pause, "Pause typing immediately, save progress to disk, and unlock the UI to resume later (Ctrl+Alt+P)."),
            (self.btn_abort, "Stop the active typing run immediately and save progress (Ctrl+Alt+Q)."),
        ]
        for i, (b, tip) in enumerate(btn_tips):
            b.grid(row=0, column=i, padx=(0, 5))
            attach_tooltip(b, tip)

        self.var_status = tk.StringVar(value="Idle")
        ttk.Label(ctrl, textvariable=self.var_status).grid(row=0, column=7, sticky="e")
        self.pbar = ttk.Progressbar(ctrl, mode="determinate", maximum=100)
        self.pbar.grid(row=1, column=0, columnspan=8, sticky="ew", pady=(6, 0))

        # 4. Log
        log_frame = ttk.LabelFrame(main, text="Output Log", padding=6)
        log_frame.grid(row=4, column=0, sticky="nsew")
        log_frame.rowconfigure(0, weight=1)
        log_frame.columnconfigure(0, weight=1)
        self.log_box = scrolledtext.ScrolledText(log_frame, height=10, state="disabled", wrap="word")
        self.log_box.grid(row=0, column=0, sticky="nsew")

    def _load_into_form(self):
        c = self.raw_cfg
        self.var_source.set(self.resolved_cfg["projects_folder"])
        self.var_exts.set(", ".join(c.get("extensions", [])))
        ed = c.get("editor", "vscode")
        self.var_editor.set(EDITOR_KEYS.get(ed, "Visual Studio Code"))
        self.var_ide_path.set(c.get("vscode_path", "") if ed == "vscode" else c.get("devenv_path", ""))
        self.var_output.set(c.get("output_folder", "~/typed_output"))
        vsm = bot.vscode_mode(c)
        self.var_vscode_mode.set(VSCODE_MODE_KEYS.get(vsm, "Smart Assist (Extensions & Auto-complete)"))
        self.var_cursor_guard.set(CURSOR_GUARD_KEYS.get(c.get("cursor_guard", "return"), "Auto-return cursor to typing spot"))
        self.var_elevated.set(bool(c.get("require_elevation", False)))
        self.var_min_ms.set(str(c.get("min_ms", 40)))
        self.var_max_ms.set(str(c.get("max_ms", 1600)))
        self.var_median_ms.set(str(c.get("median_ms", 115)))
        self.var_max_minutes.set(str(c.get("max_minutes", 0)))
        tr = c.get("tempo_range", [0.7, 2.1])
        self.var_tempo_min.set(str(tr[0]))
        self.var_tempo_max.set(str(tr[1]))
        self.var_char_err.set(str(c.get("char_error_rate", 0.0345)))
        self.var_word_err.set(str(c.get("word_error_rate", 0.0115)))
        self.var_think.set(str(c.get("think_probability", 0.015)))
        self.var_countdown.set(str(c.get("start_countdown_s", 7)))
        self._on_editor_change(init=True)
        if Path(self.var_source.get()).exists():
            self._scan_source(quiet=True)

    def _on_editor_change(self, init=False):
        ed = EDITOR_LABELS[self.var_editor.get()]
        self.cb_vsmode.config(state="readonly" if ed == "vscode" else "disabled")
        if not init:
            self.var_ide_path.set(self.raw_cfg.get("vscode_path", "") if ed == "vscode" else self.raw_cfg.get("devenv_path", ""))
            self.var_elevated.set(ed == "vs")

    def _browse_folder(self):
        p = filedialog.askdirectory(initialdir=self.var_source.get() or self.resolved_cfg["projects_folder"])
        if p:
            self.var_source.set(p)
            self._scan_source()

    def _browse_file(self):
        p = filedialog.askopenfilename(initialdir=self.var_source.get() or self.resolved_cfg["projects_folder"])
        if p:
            self.var_source.set(p)
            self._scan_source()

    def _browse_ide(self):
        p = filedialog.askopenfilename(title="Select IDE Executable", filetypes=[("Executable", "*.exe"), ("All files", "*.*")])
        if p:
            self.var_ide_path.set(p)

    def _browse_output(self):
        p = filedialog.askdirectory(initialdir=self.resolved_cfg["output_folder"])
        if p:
            self.var_output.set(p)

    def _parse_exts(self):
        exts = set()
        for tok in self.var_exts.get().replace(";", ",").split(","):
            t = tok.strip().lower()
            if t:
                exts.add(t if t.startswith(".") else f".{t}")
        return exts

    def _scan_source(self, quiet=False):
        target = self.var_source.get().strip()
        if not target:
            return
        p = Path(target).expanduser().resolve()
        if p.is_file():
            self.file_root = p.parent
            self.file_order = [p]
        elif p.is_dir():
            exts = self._parse_exts()
            if not exts:
                if not quiet:
                    messagebox.showwarning("Extensions", "Specify at least one file extension.")
                return
            self.file_root = p
            self.file_order = bot.scan_folder(p, exts)
        else:
            if not quiet:
                messagebox.showerror("Not found", f"Path not found:\n{p}")
            return
        self._fill_listbox(set(self.file_order))

    def _fill_listbox(self, selected):
        self.listbox.delete(0, "end")
        for i, f in enumerate(self.file_order):
            self.listbox.insert("end", str(f.relative_to(self.file_root)))
            if f in selected:
                self.listbox.selection_set(i)
        self._update_count()

    def _update_count(self):
        self.var_count.set(f"{len(self.listbox.curselection())} / {len(self.file_order)} files selected")

    def _select_all(self, state):
        if state:
            self.listbox.selection_set(0, "end")
        else:
            self.listbox.selection_clear(0, "end")
        self._update_count()

    def _move_item(self, step):
        cur = self.listbox.curselection()
        if not cur:
            return
        i = self.listbox.index("active")
        j = i + step
        if not 0 <= j < len(self.file_order):
            return
        selected = {self.file_order[idx] for idx in cur}
        self.file_order[i], self.file_order[j] = self.file_order[j], self.file_order[i]
        self._fill_listbox(selected)
        self.listbox.activate(j)
        self.listbox.see(j)

    def _collect_cfg(self):
        cfg = dict(self.raw_cfg)
        ed = EDITOR_LABELS[self.var_editor.get()]
        min_ms = float(self.var_min_ms.get())
        max_ms = float(self.var_max_ms.get())
        median_ms = float(self.var_median_ms.get())
        max_minutes = float(self.var_max_minutes.get())
        t_min = float(self.var_tempo_min.get())
        t_max = float(self.var_tempo_max.get())
        char_err = float(self.var_char_err.get())
        word_err = float(self.var_word_err.get())
        think = float(self.var_think.get())
        countdown = float(self.var_countdown.get())

        if min_ms <= 0 or max_ms < min_ms or median_ms <= 0:
            raise ValueError("Require 0 < min_ms <= max_ms and median_ms > 0.")
        if t_min <= 0 or t_max < t_min:
            raise ValueError("Require 0 < tempo_min <= tempo_max.")
        if max_minutes < 0 or countdown < 0:
            raise ValueError("Max running time and start delay must be >= 0.")
        if not (0 <= char_err <= 1 and 0 <= word_err <= 1 and 0 <= think <= 1):
            raise ValueError("Rates and think probability must be between 0 and 1.")

        exts = sorted(self._parse_exts())
        if not exts:
            raise ValueError("Specify at least one file extension.")

        cfg["extensions"] = exts
        cfg["editor"] = ed
        cfg["window_title"] = "Visual Studio Code" if ed == "vscode" else "Visual Studio"
        ide_path = self.var_ide_path.get().strip()
        cfg["vscode_path" if ed == "vscode" else "devenv_path"] = ide_path
        vsm = VSCODE_MODES[self.var_vscode_mode.get()]
        cfg["vscode_mode"] = vsm
        cfg["vscode_isolated_profile"] = vsm in ("smart", "raw")
        cfg["cursor_guard"] = CURSOR_GUARDS[self.var_cursor_guard.get()]
        cfg["require_elevation"] = bool(self.var_elevated.get())
        cfg["output_folder"] = self.var_output.get().strip() or "~/typed_output"
        cfg["min_ms"] = min_ms
        cfg["max_ms"] = max_ms
        cfg["median_ms"] = median_ms
        cfg["max_minutes"] = max_minutes
        cfg["tempo_range"] = [t_min, t_max]
        cfg["char_error_rate"] = char_err
        cfg["word_error_rate"] = word_err
        cfg["think_probability"] = think
        cfg["start_countdown_s"] = countdown
        return cfg

    def _save_config(self):
        try:
            cfg = self._collect_cfg()
        except ValueError as e:
            messagebox.showerror("Invalid settings", str(e), parent=self.root)
            return
        self.raw_cfg = cfg
        self.resolved_cfg = bot.resolve_cfg_paths(cfg)
        self.cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        self._append_log(f"Saved config to {self.cfg_path}")
        self._refresh_resume_state()

    def _progress_path(self):
        return Path(self.resolved_cfg["log_folder"]) / "progress.json"

    def _clear_progress(self):
        prog = self._progress_path()
        if prog.exists():
            prog.unlink()
            self._append_log("Cleared saved progress.")
        self._refresh_resume_state()

    def _access_allowed(self):
        st = self.access_state.get("status")
        if st == "licensed":
            return True
        if st == "trial":
            return (self.access_state.get("seconds_remaining") or 0) > 0
        return False

    def _refresh_access(self, prompt_on_block=False):
        def worker():
            res = licensing.check_access(self.resolved_cfg)
            self.q.put(("access", (res, prompt_on_block)))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_access_state(self, res, prompt_on_block=False):
        self.access_state = res
        st = res.get("status")
        if st == "licensed":
            masked = licensing.mask_key(res.get("license_key"))
            self.var_license_banner.set(f"Licensed ({masked})")
            self.lbl_license.config(foreground="#1b7f3b")
            self.btn_activate.config(state="disabled")
            self.btn_recheck.grid_remove()
        elif st == "trial":
            rem = int(res.get("seconds_remaining") or 0)
            mins, secs = divmod(rem, 60)
            self.var_license_banner.set(f"Free Trial: {mins:02d}:{secs:02d} remaining (pay or activate anytime)")
            self.lbl_license.config(foreground="#9a6700")
            self.btn_activate.config(state="normal")
            self.btn_recheck.grid_remove()
        elif st == "expired":
            self.var_license_banner.set("7-minute free trial expired — Pay via M-Pesa or enter a Product Key to continue")
            self.lbl_license.config(foreground="#b00020")
            self.btn_activate.config(state="normal")
            self.btn_recheck.grid()
            if prompt_on_block and not self.trial_prompted:
                self.trial_prompted = True
                self._open_activation("Your 7-minute free trial has expired. Pay via M-Pesa or enter your product key to continue.")
        else:
            self.var_license_banner.set("Offline: connect to internet to verify 7-minute trial or activate")
            self.lbl_license.config(foreground="#b00020")
            self.btn_activate.config(state="normal")
            self.btn_recheck.grid()
            if prompt_on_block and not self.trial_prompted:
                self.trial_prompted = True
                self._open_activation(res.get("error") or "Internet connection is required to verify your trial or activate.")
        self._set_running_ui(self.worker is not None and self.worker.is_alive())

    def _tick_trial(self):
        if self.access_state.get("status") == "trial":
            rem = int(self.access_state.get("seconds_remaining") or 0)
            if rem > 0:
                rem -= 1
                self.access_state["seconds_remaining"] = rem
                mins, secs = divmod(rem, 60)
                self.var_license_banner.set(f"Free Trial: {mins:02d}:{secs:02d} remaining (pay or activate anytime)")
            if rem <= 0:
                self._apply_access_state({"status": "expired", "seconds_remaining": 0, "price_kes": self.access_state.get("price_kes", 500)}, prompt_on_block=True)
        self.root.after(1000, self._tick_trial)

    def _open_activation(self, reason_msg=""):
        if self.activation_dlg and self.activation_dlg.winfo_exists():
            self.activation_dlg.lift()
            return
        self.activation_dlg = ActivationDialog(
            self.root,
            self.resolved_cfg,
            price_kes=self.access_state.get("price_kes", 500),
            reason_msg=reason_msg,
            on_activated=lambda: self._refresh_access(prompt_on_block=False),
        )

    def _refresh_resume_state(self, announce=False, running=None):
        prog = self._progress_path()
        if running is None:
            running = self.worker is not None and self.worker.is_alive()
        exists = prog.exists()
        can_run = self._access_allowed() and not running
        self.btn_resume.config(state="normal" if (exists and can_run) else "disabled")
        self.btn_clear_prog.config(state="normal" if (exists and not running) else "disabled")
        if announce and exists:
            try:
                st = json.loads(prog.read_text(encoding="utf-8"))
                cur = Path(st["files"][st["next"]]).name if st.get("files") else "file"
                rf = st.get("resume_file")
                where = f"keystroke {rf['idx']}/{rf['total']}" if rf else "start of file"
                self._append_log(f"Saved progress found: {cur} ({where}). Next Start or Resume will continue from where you left off.")
            except Exception:
                pass

    def _set_running_ui(self, running):
        can_start = (not running) and self._access_allowed()
        self.btn_save.config(state="disabled" if running else "normal")
        self.btn_dry.config(state="disabled" if running else "normal")
        self.btn_start.config(state="normal" if can_start else "disabled")
        self.btn_pause.config(state="normal" if running else "disabled", text="Pause")
        self.btn_abort.config(state="normal" if running else "disabled")
        self._refresh_resume_state(running=running)

    def _append_log(self, text):
        self.log_box.config(state="normal")
        self.log_box.insert("end", text + "\n")
        self.log_box.see("end")
        self.log_box.config(state="disabled")

    def _start_run(self, dry_run=False, resume=False):
        if self.worker and self.worker.is_alive():
            return
        try:
            cfg = self._collect_cfg()
            seed_txt = self.var_seed.get().strip()
            seed = int(seed_txt) if seed_txt else None
        except ValueError as e:
            messagebox.showerror("Invalid input", str(e), parent=self.root)
            return

        self.raw_cfg = cfg
        self.resolved_cfg = bot.resolve_cfg_paths(cfg)
        prog = self._progress_path()
        files_override = None

        if not dry_run and not self._access_allowed():
            self._open_activation("Activate TypingBot (or verify your trial) before starting a live typing session.")
            return
        if not dry_run and not resume and prog.exists():
            try:
                st = json.loads(prog.read_text(encoding="utf-8"))
                sel = [self.file_order[i] for i in self.listbox.curselection()]
                same_job = bool(sel) and list(map(str, sel)) == st.get("files")
                if same_job:
                    resume = True
                else:
                    cur = Path(st["files"][st["next"]]).name if st.get("files") else "previous job"
                    ans = messagebox.askyesnocancel(
                        "Paused progress exists",
                        f"Saved progress exists for {cur}.\n\n"
                        "Yes = Resume from where you left off\n"
                        "No = Discard saved progress and start new selection\n"
                        "Cancel = Cancel",
                        parent=self.root,
                    )
                    if ans is None:
                        return
                    if ans:
                        resume = True
                    else:
                        prog.unlink(missing_ok=True)
            except Exception:
                pass

        if not resume:
            sel = [self.file_order[i] for i in self.listbox.curselection()]
            if not sel or self.file_root is None:
                messagebox.showwarning("No files", "Select at least one file to run.", parent=self.root)
                return
            files_override = (sel, self.file_root)

        self.pbar["value"] = 0
        countdown = cfg["start_countdown_s"]
        self.var_status.set("Dry run..." if dry_run else f"Launching editor (job will start after {countdown:g}s)...")
        self._set_running_ui(True)
        self._append_log("-" * 50)
        if not dry_run:
            self._append_log(f"Starting: launching editor; job will start after {countdown:g} seconds once opened.")

        args = SimpleNamespace(
            path=None,
            config=str(self.cfg_path),
            seed=seed,
            lines=self.var_lines.get().strip() or None,
            editor=cfg["editor"],
            vscode_mode=cfg["vscode_mode"],
            cursor_guard=cfg["cursor_guard"],
            max_minutes=cfg["max_minutes"],
            dry_run=dry_run,
            resume=resume,
            allow_secrets=self.var_secrets.get(),
            all=True,
            yes=True,
            elevated=False,
        )
        hooks = TkHooks(self.q, self.root)

        def target():
            try:
                outcome = bot.run(
                    args,
                    cfg_override=cfg,
                    files_override=files_override,
                    hooks=hooks,
                    on_session=lambda s: setattr(self, "session", s),
                    pause_exits=True,
                )
                if outcome == "paused":
                    self.q.put(("paused", None))
                else:
                    self.q.put(("done", "Completed"))
            except (bot.Abort, OSError, UnicodeError, ValueError) as e:
                self.q.put(("error", f"STOPPED: {e}"))
            except Exception as e:
                self.q.put(("error", f"ERROR: {e}"))
            finally:
                self.session = None

        self.worker = threading.Thread(target=target, daemon=True)
        self.worker.start()

    def _toggle_pause(self):
        s = self.session
        if s:
            s.paused.set()
            self.btn_pause.config(state="disabled")
            self.var_status.set("Pausing & saving progress...")

    def _abort_run(self):
        s = self.session
        if s:
            s.stop.set()
            self.var_status.set("Aborting...")

    def _poll_queue(self):
        while True:
            try:
                kind, payload = self.q.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self._append_log(payload)
            elif kind == "status":
                self.var_status.set(payload)
            elif kind == "progress":
                name, pct, done, total, _ = payload
                self.pbar["value"] = pct
                self.var_status.set(f"{name}: {pct}% ({done}/{total})")
            elif kind == "ask":
                fn, ev, box = payload
                try:
                    box["result"] = fn()
                finally:
                    ev.set()
            elif kind == "access":
                res, prompt_on_block = payload
                self._apply_access_state(res, prompt_on_block=prompt_on_block)
            elif kind in ("done", "error", "paused"):
                if kind == "error":
                    self._append_log(payload)
                    self.var_status.set("Stopped")
                elif kind == "done":
                    self.var_status.set(payload)
                self._set_running_ui(False)
        self.root.after(80, self._poll_queue)


def enable_dpi_awareness():
    """Enable crisp DPI scaling on Windows 10 and Windows 11 displays."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def main():
    enable_dpi_awareness()
    root = tk.Tk()
    TypingBotApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
