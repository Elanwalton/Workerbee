"""Openly automated typist: types source files into Visual Studio and logs a SYNTHETIC dataset."""
import argparse, ctypes, fnmatch, json, math, os, random, re, shutil, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request
from ctypes import wintypes
from pathlib import Path
import licensing

IS_COMPILED = getattr(sys, "frozen", False) or ("__compiled__" in globals())
HERE = Path(sys.executable).resolve().parent if IS_COMPILED else Path(__file__).resolve().parent
BUNDLED_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))

def default_config_path():
    local = HERE / "config.json"
    if local.exists():
        return local
    bundled = BUNDLED_DIR / "config.json"
    if bundled.exists():
        try:
            shutil.copy2(bundled, local)
            return local
        except OSError:
            return bundled
    return local

class UIHooks:
    """Default terminal hooks; overridden by gui.py for windowed mode."""
    def log(self, msg=""):
        print(msg)

    def status(self, msg):
        pass

    def progress(self, name, pct, done, total, abort_hotkey):
        print(f"\r{name}: {pct:3d}%  (abort: {abort_hotkey})", end="", flush=True)
        if done == total:
            print()

    def confirm(self, title, prompt):
        return input(prompt).lower() == "y"

    def ask_non_ascii(self, rel, lines):
        return input("  [t]ype as Unicode, [s]kip those characters, [a]bort? ").strip().lower()

    def ask_existing(self, dest):
        return "quit" if input(f"{dest} exists. Move it away (close it in editor), then Enter; q to quit: ") == "q" else "retry"

    def confirm_checklist(self, text):
        print(text)
        input("Press Enter when the settings are confirmed...")
        return True
SKIP_DIRS = {"node_modules", ".git", "bin", "obj", "dist", "build", "vendor", ".vs", "__pycache__"}
SECRET_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{30,}|sk-[A-Za-z0-9_-]{20,}|"
                       r"(?i:(api[_-]?key|secret|token|passw(or)?d)\w*[\"']?\s*(=>|[:=])\s*[\"'][^\"'\s]{8,}[\"'])")
ROWS = ["qwertyuiop", "asdfghjkl", "zxcvbnm"]

class Abort(Exception):
    """Stops the whole batch."""

class Paused(Exception):
    """Pauses the batch and preserves progress for resuming later."""

# ---------------- source selection ----------------
def read_source(path, lines=None):
    """Read-only load: UTF-8, BOM stripped, newlines normalised, optional 'A-B' line range."""
    text = path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    if lines:
        a, b = map(int, lines.split("-"))
        if not 1 <= a <= b:
            raise Abort("--lines must look like 40-120")
        text = "".join(text.splitlines(True)[a - 1:b])
    return text

def scan_folder(root, exts):
    found = []
    for d, dirs, names in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x.lower() not in SKIP_DIRS)
        found += [Path(d) / n for n in sorted(names) if Path(n).suffix.lower() in exts]
    return found

def checklist(files, root):
    """Tick files and reorder them. Returns the chosen list."""
    import tkinter as tk
    win, chosen = tk.Tk(), []
    win.title("Choose files (selected = typed, top to bottom)")
    box = tk.Listbox(win, selectmode="multiple", width=90, height=25)
    box.pack(fill="both", expand=True)
    order = list(files)
    def fill(selected):
        box.delete(0, "end")
        for i, f in enumerate(order):
            box.insert("end", str(f.relative_to(root)))
            if f in selected: box.selection_set(i)
    def move(step):
        selected = {order[i] for i in box.curselection()}
        i = box.index("active"); j = i + step
        if 0 <= j < len(order):
            order[i], order[j] = order[j], order[i]
            fill(selected); box.activate(j)
    def ok():
        chosen.extend(order[i] for i in box.curselection()); win.destroy()
    fill(set(order))
    for label, fn in (("Move up", lambda: move(-1)), ("Move down", lambda: move(1)), ("OK", ok)):
        tk.Button(win, text=label, command=fn).pack(side="left", padx=4, pady=4)
    win.mainloop()
    return chosen

def select_files(args, cfg):
    target = args.path
    if not target:
        import tkinter as tk
        from tkinter import filedialog, messagebox
        r = tk.Tk(); r.withdraw()
        start = cfg["projects_folder"]
        if messagebox.askyesno("Source", "Pick a whole folder? (No = single file)"):
            target = filedialog.askdirectory(initialdir=start)
        else:
            target = filedialog.askopenfilename(initialdir=start)
        r.destroy()
    if not target: raise Abort("Nothing selected.")
    p = Path(target).resolve()
    if p.is_file(): return [p], p.parent
    if not p.is_dir(): raise Abort(f"Not found: {p}")
    files = scan_folder(p, {e.lower() for e in cfg["extensions"]})
    if files and not args.all: files = checklist(files, p)
    if not files: raise Abort("No matching files chosen.")
    return files, p

def secret_reason(path, text, cfg):
    if any(fnmatch.fnmatch(path.name.lower(), g.lower()) for g in cfg["blocked_patterns"]):
        return "blocked file name"
    return "content looks like a secret" if SECRET_RE.search(text) else None

# ---------------- error planning ----------------
def neighbour(c, rng):
    for r, row in enumerate(ROWS):
        i = row.find(c.lower())
        if i >= 0:
            near = [ROWS[y][x] for y in (r - 1, r, r + 1) if 0 <= y < 3
                    for x in (i - 1, i, i + 1) if 0 <= x < len(ROWS[y]) and (y, x) != (r, i)]
            n = rng.choice(near)
            return n.upper() if c.isupper() else n
    return c

def corrupt(word, rng):
    """Swap or drop one interior letter."""
    i = rng.randrange(1, len(word) - 2)
    if rng.random() < .5 and word[i] != word[i + 1]:
        return word[:i] + word[i + 1] + word[i] + word[i + 2:]
    return word[:i] + word[i + 1:]

def plan(text, cfg, rng):
    """Return the full action list: (op, ch, phase, err_id, kind). Replaying it yields `text`."""
    acts, err, i, n = [], 0, 0, len(text)
    def typ(s, phase="normal", eid=None, kind=None):
        for c in s:
            op = "enter" if c == "\n" else "tab" if c == "\t" else "type"
            acts.append((op, c, phase, eid, kind))
    def fix(count, good, kind):
        acts.extend([("backspace", "", "delete", err, kind)] * count)
        typ(good, "correction", err, kind)
    words = {m.start(): m.group() for m in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*", text)}
    while i < n:
        w = words.get(i)
        escaped = i > 0 and text[i - 1] == "\\"
        if w and len(w) >= 4 and w.isascii() and not escaped and rng.random() < cfg["word_error_rate"]:
            bad = corrupt(w, rng)
            if bad != w:
                err += 1
                typ(bad, "error", err, "word"); fix(len(bad), w, "word")
                i += len(w); continue
        c = text[i]
        if not (c.isascii() and c.isalpha()) or escaped or rng.random() >= cfg["char_error_rate"]:
            typ(c); i += 1; continue
        kind = rng.choice(["adjacent", "transposition", "doubled", "skipped"])
        nxt = text[i + 1] if i + 1 < n else ""
        if kind == "transposition" and not (nxt.isascii() and nxt.isalpha() and nxt != c): kind = "adjacent"
        if kind == "skipped" and nxt in ("", "\n", "\t"): kind = "adjacent"
        lag = rng.choices(range(4), cfg["lag_weights"])[0]
        if kind == "adjacent": bad, used = neighbour(c, rng), 1
        elif kind == "transposition": bad, used = nxt + c, 2
        elif kind == "doubled": bad, used = c + c, 1
        else: bad, used, lag = "", 1, max(1, lag)
        tail = re.match(r"[^\n\t]*", text[i + used:i + used + lag]).group()
        err += 1
        typ(bad, "error", err, kind); typ(tail, "error_tail", err, kind)
        fix(len(bad + tail), text[i:i + used + len(tail)], kind)
        i += used + len(tail)
    return acts

def replay(acts):
    out = []
    for a in acts:
        if a[0] == "backspace": out.pop()
        else: out.append(a[1])
    return "".join(out)

# ---------------- timing ----------------
def next_delay(op, ch, phase, prev, tempo_state, cfg, rng):
    """Compute one human-like inter-key interval (ms) with burst tempo drift."""
    lo, hi = cfg.get("tempo_range", [1.0, 1.0])
    if tempo_state["left"] <= 0 or (prev and prev[0] == "enter"):
        tempo_state["tempo"] = rng.uniform(lo, hi)
        tempo_state["left"] = rng.randint(8, 22)
    tempo_state["left"] -= 1
    d = cfg["median_ms"] * tempo_state["tempo"] * math.exp(cfg["sigma"] * rng.gauss(0, 1))
    d = min(max(d, cfg["min_ms"]), cfg["max_ms"])
    if op == "backspace": d *= cfg["backspace_factor"]
    def pause(key): return rng.uniform(*cfg["pauses_ms"][key])
    if prev:
        if prev[0] == "enter": d += pause("line")
        elif prev[1] and prev[1] in "{(;,": d += pause("punct")
        if op == "backspace" and prev[0] != "backspace": d += pause("notice")
        if phase == "correction" and prev[0] == "backspace": d += pause("retype")
    if rng.random() < cfg["think_probability"]: d += pause("think")
    return d

def delays(acts, cfg, rng):
    """Lognormal inter-key interval (ms) with burst tempo drift and contextual pauses."""
    out, prev = [], None
    lo, hi = cfg.get("tempo_range", [1.0, 1.0])
    tstate = {"tempo": rng.uniform(lo, hi), "left": rng.randint(8, 22)}
    for op, ch, phase, _, _ in acts:
        out.append(next_delay(op, ch, phase, prev, tstate, cfg, rng))
        prev = (op, ch)
    return out

# ---------------- Windows helpers ----------------
def is_admin():
    return bool(ctypes.windll.shell32.IsUserAnAdmin())

def relaunch_elevated():
    if IS_COMPILED:
        params = subprocess.list2cmdline(sys.argv[1:])
    else:
        params = subprocess.list2cmdline([str(Path(__file__).resolve()), *sys.argv[1:], "--elevated"])
    if ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, os.getcwd(), 1) <= 32:
        raise Abort("UAC prompt was refused.")

def foreground():
    """(window title, process id) of the active window."""
    u = ctypes.windll.user32
    u.GetForegroundWindow.restype = wintypes.HWND
    h = u.GetForegroundWindow()
    buf, pid = ctypes.create_unicode_buffer(1024), wintypes.DWORD()
    u.GetWindowTextW(wintypes.HWND(h), buf, 1024)
    u.GetWindowThreadProcessId(wintypes.HWND(h), ctypes.byref(pid))
    return buf.value, pid.value

def find_and_focus_window(window_title, file_name, pids):
    """Find a visible editor window matching file_name and bring it to foreground."""
    if os.name != "nt" or not pids:
        return None
    u = ctypes.windll.user32
    matches = []
    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        if u.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(1024)
            u.GetWindowTextW(hwnd, buf, 1024)
            title = buf.value
            if title and window_title in title and file_name.lower() in title.lower():
                pid = wintypes.DWORD()
                u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value in pids:
                    matches.append((hwnd, title, pid.value))
        return True
    u.EnumWindows(cb, 0)
    if not matches:
        return None
    hwnd, title, pid = matches[0]
    try:
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 9)  # SW_RESTORE
        u.SetForegroundWindow(hwnd)
    except Exception:
        pass
    return title, pid

def is_elevated_pid(pid):
    k, a = ctypes.windll.kernel32, ctypes.windll.advapi32
    k.OpenProcess.restype = wintypes.HANDLE
    proc, tok = k.OpenProcess(0x1000, False, pid), wintypes.HANDLE()
    if not proc: return None
    try:
        if not a.OpenProcessToken(wintypes.HANDLE(proc), 0x0008, ctypes.byref(tok)): return None
        val, size = wintypes.DWORD(), wintypes.DWORD()
        a.GetTokenInformation(tok, 20, ctypes.byref(val), 4, ctypes.byref(size))
        k.CloseHandle(tok)
        return bool(val.value)
    finally:
        k.CloseHandle(wintypes.HANDLE(proc))

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

def process_pids(exe_name):
    out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW).stdout
    prefix = f'"{exe_name.lower()}'
    return [int(l.split('","')[1]) for l in out.splitlines() if l.lower().startswith(prefix)]

def editor_exe_name(cfg):
    return "Code.exe" if cfg.get("editor", "vs") == "vscode" else "devenv.exe"

def find_editor(cfg):
    if cfg.get("editor", "vs") == "vscode":
        if cfg.get("vscode_path"): return cfg["vscode_path"]
        candidates = [
            shutil.which("Code.exe"),
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Microsoft VS Code/Code.exe",
            Path(os.environ.get("ProgramFiles", "")) / "Microsoft VS Code/Code.exe",
            Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft VS Code/Code.exe",
        ]
        for c in candidates:
            if c and Path(c).exists(): return str(c)
        raise Abort("Code.exe not found; set vscode_path in config.json.")
    if cfg.get("devenv_path"): return cfg["devenv_path"]
    vswhere = Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft Visual Studio/Installer/vswhere.exe"
    if vswhere.exists():
        r = subprocess.run([str(vswhere), "-latest", "-property", "productPath"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        if r.stdout.strip(): return r.stdout.strip()
    raise Abort("devenv.exe not found; set devenv_path in config.json.")

VSCODE_RAW_SETTINGS = {
    "workbench.startupEditor": "none",
    "workbench.welcomePage.walkthroughs.openOnInstall": False,
    "telemetry.telemetryLevel": "off",
    "update.showReleaseNotes": False,
    "security.workspace.trust.enabled": False,
    "files.autoSave": "off",
    "files.insertFinalNewline": False,
    "files.trimFinalNewlines": False,
    "files.trimTrailingWhitespace": False,
    "editor.autoClosingBrackets": "never",
    "editor.autoClosingQuotes": "never",
    "editor.autoClosingComments": "never",
    "editor.autoClosingDelete": "never",
    "editor.autoClosingOvertype": "never",
    "editor.autoSurround": "never",
    "editor.autoIndent": "none",
    "editor.detectIndentation": False,
    "editor.insertSpaces": False,
    "editor.tabSize": 4,
    "editor.trimAutoWhitespace": False,
    "editor.formatOnType": False,
    "editor.formatOnSave": False,
    "editor.formatOnPaste": False,
    "editor.quickSuggestions": False,
    "editor.suggestOnTriggerCharacters": False,
    "editor.acceptSuggestionOnEnter": "off",
    "editor.acceptSuggestionOnCommitCharacter": False,
    "editor.parameterHints.enabled": False,
    "editor.inlineSuggest.enabled": False,
    "editor.snippetSuggestions": "none",
    "editor.tabCompletion": "off",
    "editor.wordBasedSuggestions": "off",
    "editor.linkedEditing": False,
    "editor.wordWrap": "on",
    "editor.wrappingIndent": "same",
    "html.autoClosingTags": False,
    "javascript.autoClosingTags": False,
    "typescript.autoClosingTags": False,
}

VSCODE_SMART_OVERRIDES = {
    "workbench.startupEditor": "none",
    "workbench.welcomePage.walkthroughs.openOnInstall": False,
    "telemetry.telemetryLevel": "off",
    "update.showReleaseNotes": False,
    "security.workspace.trust.enabled": False,
    "files.autoSave": "off",
    "files.insertFinalNewline": False,
    "files.trimFinalNewlines": False,
    "files.trimTrailingWhitespace": False,
    "editor.formatOnSave": False,
    "editor.formatOnType": False,
    "editor.formatOnPaste": False,
    "editor.detectIndentation": False,
    "editor.autoClosingBrackets": "always",
    "editor.autoClosingQuotes": "always",
    "editor.autoClosingOvertype": "always",
    "editor.autoIndent": "full",
    "editor.quickSuggestions": {"other": True, "comments": False, "strings": True},
    "editor.suggestOnTriggerCharacters": True,
    "editor.wordWrap": "on",
    "editor.wrappingIndent": "same",
}

def vscode_mode(cfg):
    if "vscode_mode" in cfg:
        return cfg["vscode_mode"]
    if not cfg.get("vscode_isolated_profile", True):
        return "existing"
    return "smart" if cfg.get("vscode_smart_assist", True) else "raw"

def _load_user_vscode_settings():
    p = Path(os.environ.get("APPDATA", "")) / "Code/User/settings.json"
    if not p.exists():
        return {}
    raw = p.read_text(encoding="utf-8", errors="ignore")
    # Strip // line comments and /* */ block comments outside strings, plus trailing commas
    stripped = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", raw, flags=re.S)
    stripped = re.sub(r",(\s*[}\]])", r"\1", stripped)
    try:
        data = json.loads(stripped)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}

def _bridge_src_dir():
    for cand in (HERE / "vscode_bridge", BUNDLED_DIR / "vscode_bridge"):
        if cand.exists():
            return cand
    raise Abort("vscode_bridge folder not found.")

def install_user_bridge():
    src = _bridge_src_dir()
    user_ext = Path.home() / ".vscode/extensions"
    user_ext.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(user_ext / "local.typingbot-bridge-0.1.0", ignore_errors=True)
    dst = user_ext / "local.workerbee-bridge-0.1.0"
    if not (dst / "extension.js").exists() or (src / "extension.js").read_bytes() != (dst / "extension.js").read_bytes():
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst)
    return dst

def ensure_vscode_named_profile(mode="smart"):
    """Update the built-in 'WorkerBee' (or legacy 'TypingBot') VS Code profile settings if it exists in storage.json."""
    storage = Path(os.environ.get("APPDATA", "")) / "Code/User/globalStorage/storage.json"
    if not storage.exists():
        return "WorkerBee"
    try:
        data = json.loads(storage.read_text(encoding="utf-8"))
        profiles = data.get("userDataProfiles") or []
        for target_name in ("WorkerBee", "TypingBot"):
            for prof in profiles:
                if prof.get("name") == target_name and prof.get("location"):
                    p_dir = Path(os.environ.get("APPDATA", "")) / "Code/User/profiles" / prof["location"]
                    p_dir.mkdir(parents=True, exist_ok=True)
                    settings = dict(_load_user_vscode_settings(), **VSCODE_SMART_OVERRIDES) if mode == "smart" else dict(VSCODE_RAW_SETTINGS)
                    (p_dir / "settings.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")
                    return target_name
    except Exception:
        pass
    return "WorkerBee"

def ensure_vscode_extensions(cfg):
    ext_dir = Path(cfg["log_folder"]) / "vscode_extensions"
    ext_dir.mkdir(parents=True, exist_ok=True)
    user_ext = Path.home() / ".vscode/extensions"
    if user_ext.exists():
        for src in user_ext.iterdir():
            if not src.is_dir() or src.name in ("local.workerbee-bridge-0.1.0", "local.typingbot-bridge-0.1.0"):
                continue
            dst = ext_dir / src.name
            if not dst.exists():
                subprocess.run(["cmd", "/c", "mklink", "/J", str(dst), str(src)],
                               capture_output=True, creationflags=NO_WINDOW)
    bridge_src = _bridge_src_dir()
    bridge_dst = ext_dir / "local.workerbee-bridge-0.1.0"
    if bridge_dst.exists():
        shutil.rmtree(bridge_dst, ignore_errors=True)
    shutil.copytree(bridge_src, bridge_dst)
    return str(ext_dir)

def ensure_vscode_profile(cfg, mode="raw"):
    if mode == "smart":
        profile = Path(cfg["log_folder"]) / "vscode_smart_profile"
        settings = _load_user_vscode_settings()
        settings.update(VSCODE_SMART_OVERRIDES)
    else:
        profile = Path(cfg["log_folder"]) / "vscode_profile"
        settings = VSCODE_RAW_SETTINGS
    user_dir = profile / "User"
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / "settings.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")
    return str(profile)

class BridgeClient:
    """HTTP client talking to the local WorkerBee VS Code bridge extension."""
    def __init__(self, bridge_file):
        self.bridge_files = [Path(bridge_file), Path.home() / ".workerbee" / "bridge.json", Path.home() / ".typingbot" / "bridge.json"]
        self.port = None
        self.token = None

    def load(self):
        for bf in self.bridge_files:
            if not bf.exists():
                continue
            try:
                data = json.loads(bf.read_text(encoding="utf-8"))
                self.port = int(data["port"])
                self.token = str(data["token"])
                return True
            except Exception:
                continue
        return False

    def _req(self, method, path, body=None, timeout=1.5):
        if self.port is None and not self.load():
            raise Abort("VS Code bridge is not ready.")
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"x-token": self.token}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def is_alive(self):
        try:
            self._req("GET", "/state", timeout=0.5)
            return True
        except Exception:
            return False

    def state(self):
        return self._req("GET", "/state")

    def set_cursor(self, offset):
        return self._req("POST", "/cursor", {"offset": int(offset)})

    def completions(self):
        return self._req("GET", "/completions", timeout=1.0).get("items", [])

    def sync(self, text, offset):
        return self._req("POST", "/sync", {"text": text, "offset": int(offset)})

    def save_exact(self, text):
        return self._req("POST", "/save", {"text": text}, timeout=3.0)

    def open_doc(self, file_path):
        return self._req("POST", "/open", {"file": str(file_path)}, timeout=5.0)

# ---------------- live session ----------------
class Session:
    """Owns the keyboard, mouse-click guard, global hotkeys and the focus guard."""
    def __init__(self, cfg, hooks=None, pause_exits=False, trial_seconds=None):
        from pynput import keyboard, mouse
        self.cfg, self.hooks, self.pause_exits = cfg, hooks or UIHooks(), pause_exits
        self.K, self.kb = keyboard.Key, keyboard.Controller()
        self.stop, self.paused = threading.Event(), threading.Event()
        self.typing_active, self.user_clicked = threading.Event(), threading.Event()
        now = time.monotonic()
        max_m = float(cfg.get("max_minutes") or 0)
        self.deadline = (now + max_m * 60) if max_m > 0 else None
        self.deadline_reason = f"Maximum running time ({cfg.get('max_minutes')} min) reached."
        if trial_seconds is not None:
            t_dl = now + max(0.0, float(trial_seconds))
            if self.deadline is None or t_dl < self.deadline:
                self.deadline = t_dl
                self.deadline_reason = "7-minute free trial expired. Please pay or enter a product key to continue."
        self.bridge = BridgeClient(Path(cfg["log_folder"]) / "bridge.json") if (
            cfg.get("editor", "vs") == "vscode" and vscode_mode(cfg) == "smart"
        ) else None
        toggle = lambda: self.paused.clear() if self.paused.is_set() else self.paused.set()
        self.hot = keyboard.GlobalHotKeys({cfg["hotkeys"]["abort"]: self.stop.set, cfg["hotkeys"]["pause"]: toggle})
        self.hot.start(); self.hot.wait()
        self.mouse_hot = mouse.Listener(on_click=self._on_click)
        self.mouse_hot.start()

    def _on_click(self, _x, _y, _button, pressed):
        if pressed and self.typing_active.is_set() and not self.paused.is_set():
            self.user_clicked.set()

    def close(self):
        for listener in (self.hot, self.mouse_hot):
            try:
                listener.stop()
            except Exception:
                pass

    def check_deadline(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise Abort(self.deadline_reason)

    def sleep(self, seconds, stop_on_pause=False):
        end = time.monotonic() + max(0.0, seconds)
        while True:
            self.check_deadline()
            if self.paused.is_set():
                if self.pause_exits:
                    raise Paused("Paused by user.")
                if stop_on_pause:
                    return
            rem = end - time.monotonic()
            if rem <= 0:
                return
            if self.deadline is not None:
                rem = min(rem, max(0.0, self.deadline - time.monotonic()))
            if self.stop.wait(min(0.2, rem)):
                raise Abort("Abort hotkey pressed.")

    def guard(self, name):
        if self.stop.is_set(): raise Abort("Abort hotkey pressed.")
        self.check_deadline()
        title, pid = foreground()
        if self.cfg["window_title"] not in title or name.lower() not in title.lower() or pid not in self.pids:
            raise Abort(f"Focus lost (active window: {title!r}).")

    def countdown(self, seconds, label="Job will start after"):
        secs = max(0.0, float(seconds))
        if secs <= 0:
            return
        msg = f"{label} {secs:g} seconds..."
        self.hooks.log(msg)
        self.hooks.status(msg)
        end = time.monotonic() + secs
        while True:
            rem = end - time.monotonic()
            if rem <= 0:
                break
            self.hooks.status(f"{label} {math.ceil(rem)}s...")
            self.sleep(min(1.0, rem))

    def wait_resume(self, name, dest=None, target_offset=None):
        if not self.paused.is_set(): return
        if self.pause_exits:
            raise Paused("Paused by user.")
        self.hooks.log("\nPaused. Progress saved. Press the pause hotkey again to resume now, or Ctrl+Alt+Q to stop for later.")
        self.hooks.status("Paused (saved)")
        while self.paused.is_set(): self.sleep(.1)
        try:
            self.guard(name)
            self.countdown(self.cfg["start_countdown_s"], "Job will resume after")
            self.guard(name)
            if target_offset is not None and self.bridge:
                self.bridge.set_cursor(target_offset)
            else:
                self.goto_end(name)
        except Abort:
            if dest is None:
                raise
            self.open_file(dest, target_offset=target_offset)

    def key(self, op, ch=""):
        k = {"enter": self.K.enter, "tab": self.K.tab, "backspace": self.K.backspace}.get(op, ch)
        self.kb.press(k); self.kb.release(k)

    def chord(self, letter, name):
        self.guard(name)
        with self.kb.pressed(self.K.ctrl): self.key("type", letter)
        self.sleep(.4)

    def goto_end(self, name):
        self.guard(name)
        with self.kb.pressed(self.K.ctrl): self.key("type", self.K.end)
        self.sleep(.2)

    def open_file(self, path, target_offset=None):
        exe = find_editor(self.cfg)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("VSCODE_", "ELECTRON_", "ANTIGRAVITY_"))}
        mode = vscode_mode(self.cfg) if self.cfg.get("editor", "vs") == "vscode" else "vs"
        def launch_editor(use_named_profile=True, force_new=False):
            if os.name == "nt":
                try:
                    ctypes.windll.user32.AllowSetForegroundWindow(-1)
                except Exception:
                    pass
            if mode in ("smart", "raw") and use_named_profile:
                if mode == "smart":
                    install_user_bridge()
                    if self.bridge and (self.bridge.is_alive() or (self.bridge.load() and self.bridge.is_alive())):
                        try:
                            self.bridge.open_doc(path)
                            self._opened_vscode = True
                            return
                        except Exception:
                            pass
                prof_name = ensure_vscode_named_profile(mode)
                cmd = [exe, "--profile", prof_name]
                if mode == "raw":
                    cmd.append("--disable-extensions")
                has_existing = bool(getattr(self, "_opened_vscode", False)) or bool(
                    find_and_focus_window(self.cfg["window_title"], "", process_pids("Code.exe"))
                )
                cmd += ["--reuse-window" if (has_existing and not force_new) else "--new-window", str(path)]
                subprocess.Popen(cmd, env=env)
                self._opened_vscode = True
            elif mode == "smart":
                bridge_file = Path(self.cfg["log_folder"]) / "bridge.json"
                if not (self.bridge and self.bridge.is_alive()):
                    bridge_file.unlink(missing_ok=True)
                    self.bridge.port = None
                prof = Path(self.cfg["log_folder"]) / "vscode_smart_profile"
                (prof / "code.lock").unlink(missing_ok=True)
                env["WORKERBEE_BRIDGE_FILE"] = str(bridge_file)
                cmd = [
                    exe,
                    "--user-data-dir", ensure_vscode_profile(self.cfg, "smart"),
                    "--extensions-dir", ensure_vscode_extensions(self.cfg),
                    "--new-window" if force_new else "--reuse-window", str(path),
                ]
                subprocess.Popen(cmd, env=env)
            elif mode == "raw":
                prof = Path(self.cfg["log_folder"]) / "vscode_profile"
                (prof / "code.lock").unlink(missing_ok=True)
                cmd = [
                    exe,
                    "--user-data-dir", ensure_vscode_profile(self.cfg, "raw"),
                    "--disable-extensions",
                    "--new-window" if force_new else "--reuse-window", str(path),
                ]
                subprocess.Popen(cmd, env=env)
            elif mode == "existing":
                subprocess.Popen([exe, "--reuse-window", str(path)], env=env)
            else:
                subprocess.Popen([exe, "/Edit", str(path)], env=env)

        launch_editor(use_named_profile=True)
        exe_name = editor_exe_name(self.cfg)
        start_t = time.time()
        end = start_t + self.cfg["open_timeout_s"]
        retried = False
        while time.time() < end:
            self.sleep(.25)
            title, pid = foreground()
            self.pids = process_pids(exe_name)
            if not (path.name.lower() in title.lower() and self.cfg["window_title"] in title and pid in self.pids):
                found = find_and_focus_window(self.cfg["window_title"], path.name, self.pids)
                if found:
                    self.sleep(.15)
                    title, pid = foreground()
            if path.name.lower() in title.lower() and self.cfg["window_title"] in title and pid in self.pids:
                ensure_vscode_named_profile(mode)
                if self.bridge:
                    self.hooks.status("Waiting for VS Code bridge...")
                    bend = time.time() + 6
                    bridge_ok = False
                    while time.time() < bend:
                        self.sleep(.25)
                        if self.bridge.load():
                            try:
                                st = self.bridge.state()
                                if st.get("active") and Path(st.get("file", "")).name.lower() == path.name.lower():
                                    bridge_ok = True
                                    break
                            except Exception:
                                pass
                    if not bridge_ok:
                        self.hooks.log("VS Code bridge not active yet — using standard typing mode.")
                        self.bridge = None
                self.countdown(self.cfg["start_countdown_s"], "Job will start after")
                self.guard(path.name)
                if self.bridge:
                    st = self.bridge.state()
                    off = target_offset if target_offset is not None else len(st.get("text", ""))
                    self.bridge.set_cursor(off)
                else:
                    self.goto_end(path.name)
                return
            if not retried and mode in ("smart", "raw") and (time.time() - start_t) >= 12:
                retried = True
                self.hooks.log("VS Code did not appear — retrying with new window...")
                launch_editor(use_named_profile=True, force_new=True)
        raise Abort(f"Timed out waiting for {path.name} in the window title.")

    def read_editor(self, name):
        """Clipboard is used here only, to READ BACK; the old text clipboard is restored."""
        if self.bridge:
            try:
                st = self.bridge.state()
                if st.get("active"):
                    return st["text"]
            except Exception:
                pass
        import pyperclip
        old, mark = pyperclip.paste(), f"__sentinel_{time.time()}__"
        try:
            pyperclip.copy(mark)
            self.chord("a", name); self.chord("c", name)
            got = pyperclip.paste()
            self.guard(name); self.key("type", self.K.end)
            if got == mark: raise Abort("Could not copy the editor contents.")
            return got.replace("\r\n", "\n").replace("\r", "\n")
        finally:
            pyperclip.copy(old)

def preflight(session, cfg, sources, hooks=None):
    hooks = hooks or UIHooks()
    checks = {}
    is_vscode = cfg.get("editor", "vs") == "vscode"
    isolated = is_vscode and vscode_mode(cfg) in ("smart", "raw")
    exe_name = editor_exe_name(cfg)
    pids = process_pids(exe_name)
    try:
        find_editor(cfg)
        checks["Editor executable found"] = True
    except Abort:
        checks["Editor executable found"] = False
    if isolated:
        checks["VS Code elevation matches bot (if running)"] = (not pids) or all(is_elevated_pid(p) == is_admin() for p in pids)
    else:
        checks[f"Editor running ({exe_name})"] = bool(pids)
        checks[f"Editor elevation matches bot (bot elevated: {is_admin()})"] = bool(pids) and all(is_elevated_pid(p) == is_admin() for p in pids)
    checks["Sources readable"] = all(os.access(s, os.R_OK) for s in sources)
    for key in ("output_folder", "dataset_folder", "log_folder"):
        try:
            Path(cfg[key]).mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=cfg[key]): pass
            checks[f"{key} writable"] = True
        except OSError: checks[f"{key} writable"] = False
    checks["Global hotkeys registered"] = session.hot.running
    try: session.key("type", session.K.shift); checks["Keyboard input permitted"] = True
    except Exception: checks["Keyboard input permitted"] = False
    for k, v in checks.items(): hooks.log(f"  [{'OK' if v else 'FAIL'}] {k}")
    if not all(checks.values()): raise Abort("Prerequisite check failed (see FAIL lines; README > Troubleshooting).")

VS_CHECKLIST = """Visual Studio settings (Tools > Options > Text Editor):
  [ ] General: automatic brace completion OFF
  [ ] <Language> > Tabs: Indenting None; tab/indent size and spaces/tabs match the source
  [ ] <Language> > IntelliSense: auto list members, parameter info, commit characters OFF; Enter never adds a line
  [ ] <Language> > Formatting: auto-format on ; } and paste OFF
  [ ] IntelliCode and Copilot: inline and whole-line suggestions OFF
  [ ] Extension formatters / auto-close (PHP, Java...) OFF
  [ ] No solution open; no .editorconfig affecting the output folder"""

def hint(want, got):
    w, g = want[:1], got[:1]
    if g in ")]}\"'": return "automatic brace/quote completion"
    if g in (" ", "\t") or w in (" ", "\t"): return "indenting, tabs/spaces, formatting or trailing-whitespace trimming"
    if g == "\n" or w == "\n": return "IntelliSense Enter behaviour or formatting"
    return "IntelliSense commit characters, AutoCorrect, or Copilot/IntelliCode suggestions"

def verify(want, got, hooks=None):
    hooks = hooks or UIHooks()
    a, b = want.rstrip("\n"), got.rstrip("\n")
    if a == b: return True
    i = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    hooks.log(f"\nMISMATCH at position {i}, source line {a.count(chr(10), 0, i) + 1}")
    hooks.log(f"  source: {a[max(0, i - 30):i + 30]!r}")
    hooks.log(f"  editor: {b[max(0, i - 30):i + 30]!r}")
    hooks.log(f"  Likely cause: {hint(a[i:], b[i:])}")
    return False

def type_file(s, src, dest, text, acts, waits, seed, run_dir, tag, hooks=None, resume_state=None, on_checkpoint=None):
    """Type one planned file, streaming events.jsonl and pairs.jsonl."""
    hooks = hooks or UIHooks()
    rs = resume_state or {}
    start_idx = int(rs.get("idx", 0))
    buf = list(rs.get("buf", ""))
    stamps = list(rs.get("stamps", []))
    stats = dict(rs.get("stats", {"backspace": 0}))
    errors = dict(rs.get("errors", {}))
    pending = tuple(rs["pending"]) if rs.get("pending") else None
    t0 = time.perf_counter() - ((stamps[-1] / 1000.0) if stamps else 0.0)
    pct = -1
    base = {"file": str(src), "seed": seed, "synthetic": True}

    def snapshot(at_idx):
        return {
            "idx": at_idx,
            "total": len(acts),
            "buf": "".join(buf),
            "pending": list(pending) if pending else None,
            "stats": dict(stats),
            "errors": dict(errors),
            "stamps": list(stamps),
        }

    s.user_clicked.clear()
    s.typing_active.set()
    try:
        with open(run_dir / "events.jsonl", "a", encoding="utf-8") as ev, open(run_dir / "pairs.jsonl", "a", encoding="utf-8") as pairs:
            for idx in range(start_idx, len(acts)):
                op, ch, phase, eid, kind = acts[idx]
                ms = waits[idx]
                try:
                    s.sleep(ms / 1000, stop_on_pause=True)
                    if s.paused.is_set() and on_checkpoint:
                        on_checkpoint(snapshot(idx))
                    s.wait_resume(dest.name, dest=dest)
                    try: s.guard(dest.name)
                    except Abort as e:
                        line = buf.count("\n") + 1
                        raise Abort(f"{e} Stopped at {dest.name} line {line}, keystroke {idx}/{len(acts)}.")
                    if s.user_clicked.is_set():
                        s.user_clicked.clear()
                        if s.cfg.get("cursor_guard", "return") == "pause":
                            hooks.log("Cursor clicked by user — pausing and saving progress.")
                            s.paused.set()
                            if on_checkpoint:
                                on_checkpoint(snapshot(idx))
                            s.wait_resume(dest.name, dest=dest)
                        else:
                            hooks.log("Cursor moved by click — returning cursor to end of file.")
                            s.key("type", s.K.esc)
                            s.goto_end(dest.name)
                            if s.read_editor(dest.name).rstrip("\n") != "".join(buf).rstrip("\n"):
                                raise Abort("Editor content changed during click.")
                except (Abort, Paused):
                    if on_checkpoint:
                        on_checkpoint(snapshot(idx))
                    raise
                tail = "".join(buf).rsplit("\n", 1)[-1]
                line, col = buf.count("\n") + 1, len(tail) + 1
                if op == "backspace" and pending is None: pending = (eid, kind, tail)
                s.key(op, ch)
                now = round((time.perf_counter() - t0) * 1000, 1); stamps.append(now)
                ev.write(json.dumps({**base, "t_ms": now, "line": line, "col": col, "op": op, "ch": ch,
                                     "err_id": eid, "phase": phase, "error_kind": kind}) + "\n")
                if op == "backspace":
                    buf.pop(); stats["backspace"] += 1
                else: buf.append(ch)
                following = acts[idx + 1] if idx + 1 < len(acts) else None
                if pending and phase == "correction" and (not following or following[2] != "correction" or following[3] != eid):
                    errors[kind] = errors.get(kind, 0) + 1
                    pairs.write(json.dumps({**base, "err_id": eid, "error_kind": kind, "error_state_text": pending[2],
                                            "corrected_text": "".join(buf).rsplit("\n", 1)[-1]}) + "\n")
                    pending = None
                done = (idx + 1) * 100 // len(acts)
                if done != pct or idx + 1 == len(acts):
                    pct = done
                    hooks.progress(dest.name, pct, idx + 1, len(acts), s.cfg["hotkeys"]["abort"])
    finally:
        s.typing_active.clear()
    gaps = sorted(b - a for a, b in zip(stamps, stamps[1:])) or [0]
    summary = {**base, "keystrokes": len(acts), "errors_by_kind": errors, "corrections": sum(errors.values()),
               "backspaces": stats["backspace"], "mean_iki_ms": sum(gaps) / len(gaps),
               "median_iki_ms": gaps[len(gaps) // 2], "duration_s": time.perf_counter() - t0}
    (run_dir / f"{tag}.summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

def find_clean_action_idx(acts, target_len):
    """Find the action index where replaying acts[:idx] cleanly equals expected[:target_len]."""
    out = []
    for idx, a in enumerate(acts):
        if len(out) == target_len and a[2] == "normal":
            return idx
        if a[0] == "backspace":
            out.pop()
        else:
            out.append(a[1])
    return len(acts) if len(out) == target_len else 0

def verify_resume_anchor(actual, expected, context_lines=3):
    """Verify up to `context_lines` prior lines and return (verified_pos, anchor_preview)."""
    norm_actual = actual.replace("\r\n", "\n").replace("\r", "\n")
    pos = _lcp(norm_actual, expected)
    # Walk back up to `context_lines` newlines to confirm the prior 3 lines match 100%
    lines_before = expected[:pos].splitlines()
    anchor_lines = lines_before[-context_lines:] if lines_before else []
    actual_lines = norm_actual[:pos].splitlines()
    actual_anchor = actual_lines[-context_lines:] if actual_lines else []
    if anchor_lines != actual_anchor:
        # Step back to the last complete line boundary that matches
        last_nl = expected[:pos].rfind("\n")
        pos = last_nl + 1 if last_nl >= 0 else 0
        anchor_lines = expected[:pos].splitlines()[-context_lines:]
    return pos, anchor_lines

def reconcile_resume_state(dest, expected, acts, resume_file, hooks):
    """Verify the last 3 lines of existing/saved content against expected and align resume position."""
    disk_text = ""
    if dest.exists():
        try:
            disk_text = dest.read_bytes().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        except Exception:
            disk_text = ""
    buf_text = (resume_file.get("buf", "") if resume_file else "").replace("\r\n", "\n").replace("\r", "\n")

    disk_pos, disk_anchor = verify_resume_anchor(disk_text, expected, context_lines=3)
    buf_pos, buf_anchor = verify_resume_anchor(buf_text, expected, context_lines=3)

    if disk_pos >= buf_pos and disk_pos > 0:
        pos, anchor = disk_pos, disk_anchor
        source_label = "disk file"
    else:
        pos, anchor = buf_pos, buf_anchor
        source_label = "saved checkpoint"

    clean_buf = expected[:pos]
    clean_idx = find_clean_action_idx(acts, pos)
    if clean_idx == 0 and pos > 0:
        # Fall back to nearest line boundary if mid-error
        last_nl = clean_buf.rfind("\n")
        pos = last_nl + 1 if last_nl >= 0 else 0
        clean_buf = expected[:pos]
        clean_idx = find_clean_action_idx(acts, pos)

    line_no = clean_buf.count("\n") + 1
    hooks.log(f"Verified {len(anchor)} prior line(s) from {source_label} — resuming at line {line_no}, char {pos}/{len(expected)}.")
    rs = dict(resume_file or {})
    rs["buf"] = clean_buf
    rs["pos"] = pos
    rs["idx"] = clean_idx
    rs["pending"] = None
    rs["total"] = len(acts)
    return rs
def _lcp(a, b):
    n = min(len(a), len(b))
    for i in range(n):
        if a[i] != b[i]:
            return i
    return n

def type_file_smart(s, bridge, src, dest, expected, cfg, rng, seed, run_dir, tag, hooks=None, resume_state=None, on_checkpoint=None):
    """Smart Assist typer: keeps extensions, auto-closing pairs, auto-indent & IntelliSense active while ensuring exact output."""
    hooks = hooks or UIHooks()
    rs = resume_state or {}
    pos = int(rs.get("pos", 0))
    stamps = list(rs.get("stamps", []))
    stats = dict(rs.get("stats", {"backspace": 0, "autofill": 0}))
    errors = dict(rs.get("errors", {}))
    t0 = time.perf_counter() - ((stamps[-1] / 1000.0) if stamps else 0.0)
    pct, base = -1, {"file": str(src), "seed": seed, "synthetic": True}
    lo, hi = cfg.get("tempo_range", [1.0, 1.0])
    tstate = {"tempo": rng.uniform(lo, hi), "left": rng.randint(8, 22)}
    prev, undo_tries, key_count = None, 0, int(rs.get("keystrokes", 0))
    err_id = int(rs.get("err_id", 0))
    total = max(1, len(expected))

    def snapshot(at_pos):
        return {
            "idx": at_pos,
            "pos": at_pos,
            "total": total,
            "buf": expected[:at_pos],
            "stats": dict(stats),
            "errors": dict(errors),
            "stamps": list(stamps),
            "keystrokes": key_count,
            "err_id": err_id,
        }

    def read_state():
        for _ in range(8):
            st = bridge.state()
            if st.get("active") and Path(st.get("file", "")).name.lower() == dest.name.lower():
                return st
            s.sleep(0.05)
        raise Abort(f"Active editor is no longer {dest.name}.")

    def log_ev(ev, op, ch, phase="normal", eid=None, kind=None, prefix_pos=None):
        nonlocal key_count
        p = pos if prefix_pos is None else prefix_pos
        pref = expected[:p]
        tail = pref.rsplit("\n", 1)[-1]
        now = round((time.perf_counter() - t0) * 1000, 1)
        stamps.append(now)
        key_count += 1
        ev.write(json.dumps({
            **base, "t_ms": now, "line": pref.count("\n") + 1, "col": len(tail) + 1,
            "op": op, "ch": ch, "err_id": eid, "phase": phase, "error_kind": kind,
        }) + "\n")

    s.user_clicked.clear()
    s.typing_active.set()
    stuck_pos, stuck_count = -1, 0
    try:
        st_init = read_state()
        if st_init["text"] != expected[:pos] or st_init["offset"] != pos:
            bridge.sync(expected[:pos], pos)
        with open(run_dir / "events.jsonl", "a", encoding="utf-8") as ev, open(run_dir / "pairs.jsonl", "a", encoding="utf-8") as pairs:
            while pos < len(expected):
                if pos == stuck_pos:
                    stuck_count += 1
                    if stuck_count >= 3:
                        st_fix = read_state()
                        bridge.sync(expected[:pos + 1] + st_fix["text"][st_fix["offset"]:], pos + 1)
                        pos += 1
                        stuck_pos, stuck_count = -1, 0
                        continue
                else:
                    stuck_pos, stuck_count = pos, 0
                op_next = "enter" if expected[pos] == "\n" else "tab" if expected[pos] == "\t" else "type"
                ms = next_delay(op_next, expected[pos], "normal", prev, tstate, cfg, rng)
                try:
                    s.sleep(ms / 1000, stop_on_pause=True)
                    if s.paused.is_set() and on_checkpoint:
                        on_checkpoint(snapshot(pos))
                    s.wait_resume(dest.name, dest=dest, target_offset=pos)
                    s.guard(dest.name)
                except (Abort, Paused):
                    if on_checkpoint:
                        on_checkpoint(snapshot(pos))
                    raise

                st = read_state()
                actual, offset = st["text"], st["offset"]
                before, after = actual[:offset], actual[offset:]

                # 1. User moved cursor (mouse click or manual caret move back into written code)
                clicked = s.user_clicked.is_set()
                s.user_clicked.clear()
                moved_back = offset < pos
                if (clicked and (offset != pos or st.get("hasSelection"))) or moved_back or st.get("hasSelection"):
                    if cfg.get("cursor_guard", "return") == "pause":
                        hooks.log("Cursor moved by user — pausing and saving progress.")
                        s.paused.set()
                        if on_checkpoint:
                            on_checkpoint(snapshot(pos))
                        try:
                            s.wait_resume(dest.name, dest=dest, target_offset=pos)
                        except (Abort, Paused):
                            if on_checkpoint:
                                on_checkpoint(snapshot(pos))
                            raise
                        st = read_state()
                        actual, offset = st["text"], st["offset"]
                        before, after = actual[:offset], actual[offset:]
                    else:
                        hooks.log("Cursor moved — returned cursor to active typing spot.")
                        if st.get("hasSelection"):
                            s.key("type", s.K.esc)
                        st = bridge.set_cursor(pos)
                        actual, offset = st["text"], st["offset"]
                        before, after = actual[:offset], actual[offset:]

                # 2. Reconcile before-cursor text with expected
                if before != expected[:pos]:
                    if expected.startswith(before) and len(before) > pos:
                        filled = expected[pos:len(before)]
                        stats["autofill"] = stats.get("autofill", 0) + len(filled)
                        log_ev(ev, "autofill", filled, phase="autofill", prefix_pos=pos)
                        pos = len(before)
                        undo_tries = 0
                        done = pos * 100 // total
                        if done != pct or pos == len(expected):
                            pct = done
                            hooks.progress(dest.name, pct, pos, total, s.cfg["hotkeys"]["abort"])
                        continue

                    lcp = _lcp(before, expected)
                    extra = len(before) - lcp
                    if 1 <= extra <= 12 and before[lcp:].strip() == "":
                        for _ in range(extra):
                            s.key("backspace")
                            stats["backspace"] += 1
                            s.sleep(0.025)
                        pos = lcp
                        undo_tries = 0
                        continue
                    if undo_tries < 2:
                        undo_tries += 1
                        s.key("type", s.K.esc)
                        s.chord("z", dest.name)
                        st2 = read_state()
                        if expected.startswith(st2["text"][:st2["offset"]]):
                            pos = st2["offset"]
                            undo_tries = 0
                            continue
                    # Last-resort exact sync so extension side-effects never stall the run
                    st = bridge.sync(expected[:pos] + after, pos)
                    undo_tries = 0
                    continue

                undo_tries = 0
                ch = expected[pos]
                escaped = pos > 0 and expected[pos - 1] == "\\"

                # 3. Planned human typo + backspace correction
                if ch.isascii() and ch.isalpha() and not escaped and not after.startswith(ch) and rng.random() < cfg["char_error_rate"]:
                    kind = rng.choice(["adjacent", "doubled"])
                    bad = neighbour(ch, rng) if kind == "adjacent" else ch + ch
                    if bad != ch:
                        err_id += 1
                        line_prefix = expected[:pos].rsplit("\n", 1)[-1]
                        for bc in bad:
                            s.key("type", bc)
                            log_ev(ev, "type", bc, phase="error", eid=err_id, kind=kind)
                            s.sleep(next_delay("type", bc, "error", prev, tstate, cfg, rng) / 1000)
                        s.sleep(rng.uniform(*cfg["pauses_ms"]["notice"]) / 1000)
                        for _ in bad:
                            s.key("backspace")
                            stats["backspace"] += 1
                            log_ev(ev, "backspace", "", phase="delete", eid=err_id, kind=kind)
                            s.sleep(next_delay("backspace", "", "delete", ("backspace", ""), tstate, cfg, rng) / 1000)
                        st_err = read_state()
                        if st_err["text"][:st_err["offset"]] != expected[:pos]:
                            bridge.sync(expected[:pos] + after, pos)
                        s.sleep(rng.uniform(*cfg["pauses_ms"]["retype"]) / 1000)
                        s.key("type", ch)
                        log_ev(ev, "type", ch, phase="correction", eid=err_id, kind=kind)
                        errors[kind] = errors.get(kind, 0) + 1
                        pairs.write(json.dumps({
                            **base, "err_id": err_id, "error_kind": kind,
                            "error_state_text": line_prefix + bad,
                            "corrected_text": line_prefix + ch,
                        }) + "\n")
                        pos += 1
                        prev = ("type", ch)
                        done = pos * 100 // total
                        if done != pct or pos == len(expected):
                            pct = done
                            hooks.progress(dest.name, pct, pos, total, s.cfg["hotkeys"]["abort"])
                        continue

                # 4. Auto-closed HTML/JSX closing tag (e.g. </header>, </div>) already sitting in `after`
                if ch == "<" and expected[pos:].startswith("</"):
                    m_tag = re.match(r"</[A-Za-z0-9:._-]+>", expected[pos:])
                    if m_tag and after.startswith(m_tag.group()):
                        tag_txt = m_tag.group()
                        bridge.set_cursor(pos + len(tag_txt))
                        stats["autofill"] = stats.get("autofill", 0) + len(tag_txt)
                        log_ev(ev, "autofill", tag_txt, phase="autofill")
                        pos += len(tag_txt)
                        prev = ("type", ">")
                        done = pos * 100 // total
                        if done != pct or pos == len(expected):
                            pct = done
                            hooks.progress(dest.name, pct, pos, total, s.cfg["hotkeys"]["abort"])
                        continue

                # 4b. Auto-closed closing quote/bracket or newline-before-brace already sitting in `after`
                if after.startswith(ch) and ch in ")]}\"'`":
                    s.key("type", ch)
                    log_ev(ev, "type", ch)
                    s.sleep(0.02)
                    st2 = read_state()
                    if st2["offset"] == pos + 1 and st2["text"][:pos + 1] == expected[:pos + 1]:
                        if len(st2["text"][pos + 1:]) >= len(after):
                            s.key("type", s.K.delete)
                        pos += 1
                        prev = ("type", ch)
                        done = pos * 100 // total
                        if done != pct or pos == len(expected):
                            pct = done
                            hooks.progress(dest.name, pct, pos, total, s.cfg["hotkeys"]["abort"])
                        continue

                if ch == "\n" and after.startswith("\n"):
                    a_next = after.lstrip("\n \t")[:1]
                    e_next = expected[pos:].lstrip("\n \t")[:1]
                    if a_next and a_next in ")]}" and a_next == e_next:
                        bridge.set_cursor(pos + 1)
                        log_ev(ev, "move", "\n", phase="autofill")
                        pos += 1
                        prev = ("enter", "\n")
                        continue

                # 5. Real IntelliSense Tab autocomplete on identifiers
                if ch.isascii() and (ch.isalpha() or ch == "_") and cfg.get("autocomplete_probability", 0.65) > 0:
                    m_pref = re.search(r"[A-Za-z_][A-Za-z0-9_]*$", expected[:pos])
                    m_rem = re.match(r"[A-Za-z0-9_]+", expected[pos:])
                    if m_pref and m_rem and len(m_pref.group()) >= 3 and len(m_rem.group()) >= 4:
                        rem_word = m_rem.group()
                        full_word = m_pref.group() + rem_word
                        if rng.random() < cfg.get("autocomplete_probability", 0.65):
                            try:
                                items = bridge.completions()
                            except Exception:
                                items = []
                            matched = any(
                                "$" not in it.get("insertText", "")
                                and it.get("insertText", "") in (rem_word, full_word)
                                for it in items[:5]
                            )
                            if matched:
                                s.sleep(rng.uniform(0.12, 0.28))
                                s.key("tab")
                                s.sleep(0.05)
                                st2 = read_state()
                                b2 = st2["text"][:st2["offset"]]
                                if expected.startswith(b2) and len(b2) > pos:
                                    filled = expected[pos:len(b2)]
                                    stats["autofill"] = stats.get("autofill", 0) + len(filled)
                                    log_ev(ev, "tab_complete", filled, phase="autofill")
                                    pos = len(b2)
                                    prev = ("type", filled[-1])
                                    done = pos * 100 // total
                                    if done != pct or pos == len(expected):
                                        pct = done
                                        hooks.progress(dest.name, pct, pos, total, s.cfg["hotkeys"]["abort"])
                                    continue
                                s.key("type", s.K.esc)
                                s.chord("z", dest.name)

                # 6. Standard keystroke
                s.key(op_next, ch)
                log_ev(ev, op_next, ch)
                s.sleep(0.025)
                st2 = read_state()
                b2 = st2["text"][:st2["offset"]]
                if b2 == expected[:pos + 1]:
                    pos += 1
                elif expected.startswith(b2) and len(b2) > pos:
                    extra_fill = expected[pos + 1:len(b2)]
                    if extra_fill:
                        stats["autofill"] = stats.get("autofill", 0) + len(extra_fill)
                        log_ev(ev, "autofill", extra_fill, phase="autofill", prefix_pos=pos + 1)
                    pos = len(b2)
                else:
                    # Extension/editor altered the typed char (e.g. '>' auto-close); sync to expected[:pos+1] so it never loops
                    bridge.sync(expected[:pos + 1] + after, pos + 1)
                    pos += 1
                prev = (op_next, ch)
                done = pos * 100 // total
                if done != pct or pos == len(expected):
                    pct = done
                    hooks.progress(dest.name, pct, pos, total, s.cfg["hotkeys"]["abort"])

            # Clean up any trailing auto-closed characters after EOF
            st_end = read_state()
            if st_end["text"] != expected:
                tail_extra = st_end["text"][len(expected):]
                if st_end["text"].startswith(expected) and len(tail_extra) <= 6:
                    for _ in tail_extra:
                        s.key("type", s.K.delete)
                        s.sleep(0.02)
                st_end = read_state()
                if st_end["text"] != expected:
                    bridge.sync(expected, len(expected))
    finally:
        s.typing_active.clear()

    gaps = sorted(b - a for a, b in zip(stamps, stamps[1:])) or [0]
    summary = {**base, "keystrokes": key_count, "errors_by_kind": errors, "corrections": sum(errors.values()),
               "backspaces": stats["backspace"], "autofills": stats.get("autofill", 0),
               "mean_iki_ms": sum(gaps) / len(gaps), "median_iki_ms": gaps[len(gaps) // 2],
               "duration_s": time.perf_counter() - t0}
    (run_dir / f"{tag}.summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

# ---------------- batch ----------------
def resolve_cfg_paths(cfg):
    out = dict(cfg)
    for k in ("projects_folder", "output_folder", "dataset_folder", "log_folder"):
        out[k] = str((HERE / os.path.expandvars(os.path.expanduser(out[k]))).resolve())
    return out

def load_config(path):
    return resolve_cfg_paths(json.loads(Path(path).read_text(encoding="utf-8")))

def run(args, cfg_override=None, files_override=None, hooks=None, on_session=None, pause_exits=False):
    hooks = hooks or UIHooks()
    cfg = resolve_cfg_paths(cfg_override) if cfg_override is not None else load_config(args.config)
    if getattr(args, "editor", None):
        cfg["editor"] = args.editor
        if args.editor == "vscode" and cfg.get("window_title") == "Visual Studio":
            cfg["window_title"] = "Visual Studio Code"
        elif args.editor == "vs" and cfg.get("window_title") == "Visual Studio Code":
            cfg["window_title"] = "Visual Studio"
    if getattr(args, "max_minutes", None) is not None:
        cfg["max_minutes"] = args.max_minutes
    if getattr(args, "vscode_mode", None):
        cfg["vscode_mode"] = args.vscode_mode
    if getattr(args, "cursor_guard", None):
        cfg["cursor_guard"] = args.cursor_guard
    progress = Path(cfg["log_folder"]) / "progress.json"
    if not args.dry_run and os.name != "nt": raise Abort("Live typing needs Windows (use --dry-run).")
    trial_seconds = None
    if not args.dry_run:
        access = licensing.check_access(cfg)
        if access["status"] == "expired":
            raise Abort("7-minute free trial expired. Please pay via M-Pesa or activate a product key.")
        if access["status"] == "offline_blocked":
            raise Abort(access.get("error") or "Internet connection required to verify trial.")
        if access["status"] == "trial":
            trial_seconds = access["seconds_remaining"]
    if not args.dry_run and cfg["require_elevation"] and not is_admin():
        relaunch_elevated(); args.elevated = False; return
    if args.resume:
        if not progress.exists(): raise Abort("No progress file to resume from.")
        st = json.loads(progress.read_text(encoding="utf-8"))
    else:
        files, root = files_override if files_override is not None else select_files(args, cfg)
        st = {"files": list(map(str, files)), "root": str(root), "next": 0, "lines": args.lines,
              "seed": args.seed if args.seed is not None else random.randrange(2**31),
              "allow_secrets": args.allow_secrets}
    root, seed = Path(st["root"]), st["seed"]
    for k in ("output_folder", "dataset_folder", "log_folder"):
        if Path(cfg[k]).is_relative_to(root):
            raise Abort(f"{k} is inside the source folder; choose another location.")
    jobs = []
    hooks.log(f"Seed: {seed}")
    for n, name in enumerate(st["files"][st["next"]:], st["next"]):
        src = Path(name); rel = src.relative_to(root)
        text = read_source(src, st["lines"])
        reason = secret_reason(src, text, cfg)
        if reason and not st["allow_secrets"]:
            raise Abort(f"Refusing {rel}: {reason}. Use --allow-secrets only if you are sure.")
        if reason: hooks.log(f"WARNING: {rel}: {reason}")
        odd = [i for i, l in enumerate(text.split("\n"), 1) if not l.isascii() or any(ord(c) < 32 and c != "\t" for c in l)]
        expected = text
        if odd:
            hooks.log(f"{rel}: non-ASCII/control characters on lines {odd}")
            if not args.dry_run:
                choice = hooks.ask_non_ascii(rel, odd)
                if choice == "s": expected = "".join(c for c in text if c in "\n\t" or 32 <= ord(c) < 127)
                elif choice != "t": raise Abort("Stopped on non-ASCII characters.")
        rng = random.Random(f"{seed}:{rel.as_posix()}")
        acts = plan(expected, cfg, rng)
        assert replay(acts) == expected, "planner bug"
        waits = delays(acts, cfg, rng)
        dest = Path(cfg["output_folder"]) / rel
        errs = len({a[3] for a in acts if a[3]})
        secs = sum(waits) / 1000
        hooks.log(f"  {rel} -> {dest}: {len(expected)} chars, {errs} planned errors, ~{secs / 60:.1f} min")
        jobs.append((n, src, rel, dest, text, expected, acts, waits, secs))
    total_chars, total_s = sum(len(j[5]) for j in jobs), sum(j[8] for j in jobs)
    max_m = float(cfg.get("max_minutes") or 0)
    limit_note = f", max limit {max_m:g} min" if max_m > 0 else ""
    hooks.log(f"Total: {len(jobs)} file(s), {total_chars} chars, ~{total_s / 60:.1f} min{limit_note}")
    if args.dry_run: return
    if (total_chars > cfg["confirm_chars"] or total_s > cfg["confirm_minutes"] * 60) and not hooks.confirm("Large job", "Large job. Continue? [y/N] "):
        return
    s = Session(cfg, hooks=hooks, pause_exits=pause_exits, trial_seconds=trial_seconds)
    if on_session: on_session(s)
    try:
        preflight(s, cfg, [j[1] for j in jobs], hooks=hooks)
        if not (args.yes or (cfg.get("editor", "vs") == "vscode" and vscode_mode(cfg) in ("smart", "raw"))):
            if not hooks.confirm_checklist(VS_CHECKLIST):
                return
        run_dir = Path(st["run_dir"]) if (args.resume and st.get("run_dir") and Path(st["run_dir"]).exists()) else Path(cfg["dataset_folder"]) / time.strftime("run_%Y%m%d_%H%M%S")
        run_dir.mkdir(parents=True, exist_ok=True)
        st["run_dir"] = str(run_dir)
        for n, src, rel, dest, text, expected, acts, waits, _ in jobs:
            s.check_deadline()
            resume_file = st.get("resume_file") if (args.resume and n == st["next"]) else None
            st["next"] = n
            progress.write_text(json.dumps(st), encoding="utf-8")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if resume_file is not None:
                resume_file = reconcile_resume_state(dest, expected, acts, resume_file, hooks)
                dest.write_text(resume_file.get("buf", ""), encoding="utf-8")
                hooks.log(f"Resuming {rel} from keystroke {resume_file.get('idx', 0)}/{resume_file.get('total', len(acts))}...")
            else:
                while dest.exists():
                    act = hooks.ask_existing(dest)
                    if act == "overwrite":
                        dest.unlink()
                        break
                    if act == "quit":
                        raise Abort("Output file already exists.")
                open(dest, "x").close()
            started, status_flag = time.strftime("%Y-%m-%d %H:%M:%S"), "no"
            def save_checkpoint(rs):
                st["resume_file"] = rs
                progress.write_text(json.dumps(st), encoding="utf-8")
            try:
                resume_offset = len(resume_file.get("buf", "")) if resume_file else 0
                s.open_file(dest, target_offset=resume_offset)
                if s.bridge:
                    type_file_smart(s, s.bridge, src, dest, expected, cfg, random.Random(f"{seed}:{rel.as_posix()}:smart"),
                                    seed, run_dir, f"{n:03d}_{src.name}", hooks=hooks, resume_state=resume_file, on_checkpoint=save_checkpoint)
                else:
                    type_file(s, src, dest, expected, acts, waits, seed, run_dir, f"{n:03d}_{src.name}",
                              hooks=hooks, resume_state=resume_file, on_checkpoint=save_checkpoint)
                if not verify(text, s.read_editor(dest.name), hooks=hooks):
                    if text != expected: hooks.log("(You chose to skip characters, so a mismatch is expected.)")
                    raise Abort("Verification failed.")
                if s.bridge:
                    try:
                        s.bridge.save_exact(expected)
                    except Exception:
                        s.chord("s", dest.name)
                else:
                    s.chord("s", dest.name)
                s.sleep(0.5)
                saved = dest.read_bytes()
                try: disk = saved.decode("utf-8-sig")
                except UnicodeDecodeError: raise Abort("Editor did not save as UTF-8 (see README).")
                if not verify(text, disk.replace("\r\n", "\n"), hooks=hooks):
                    if text == expected:
                        # Editor already verified 100% before Ctrl+S; an extension formatter (e.g. Prettier) rewrote whitespace on save.
                        dest.write_text(expected, encoding="utf-8")
                        disk = expected
                    else:
                        raise Abort("Save not confirmed.")
                if "*" in foreground()[0]:
                    raise Abort("Save not confirmed.")
                status_flag = "yes"
                st["resume_file"] = None
                hooks.log("Verified: output matches source exactly.")
            except Paused:
                status_flag = "paused"
                rf = st.get("resume_file")
                if rf is not None:
                    dest.write_text(rf.get("buf", ""), encoding="utf-8")
                    where = f"keystroke {rf.get('idx', 0)}/{rf.get('total', len(acts))}"
                else:
                    where = "start of file"
                hooks.log(f"Paused at {rel} ({where}). Progress saved — click Resume or Start later to continue.")
                hooks.status(f"Paused ({where}) — ready to resume later")
                return "paused"
            except Abort as e:
                raise Abort(f"{rel}: {e}\nProgress saved. Resume with --resume.")
            finally:
                with open(Path(cfg["log_folder"]) / "log.txt", "a", encoding="utf-8") as log:
                    log.write(f"{rel}\tstart={started}\tend={time.strftime('%Y-%m-%d %H:%M:%S')}\tchars={len(expected)}\tverified={status_flag}\tsynthetic=true\n")
        progress.unlink(missing_ok=True)
        hooks.log("Batch complete.")
        return "done"
    finally:
        s.close()

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("path", nargs="?")
    ap.add_argument("--config", default=str(default_config_path()))
    ap.add_argument("--seed", type=int)
    ap.add_argument("--lines", metavar="A-B")
    ap.add_argument("--editor", choices=("vs", "vscode"), help="Target editor: vs (Visual Studio) or vscode (VS Code)")
    ap.add_argument("--vscode-mode", choices=("smart", "raw", "existing"), help="VS Code mode: smart (extensions+IntelliSense+auto-close), raw (no extensions), or existing")
    ap.add_argument("--cursor-guard", choices=("return", "pause"), help="When user moves cursor in editor: return to active spot or pause")
    ap.add_argument("--max-minutes", type=float, help="Maximum running time in minutes (0 = unlimited)")
    ap.add_argument("--activate", metavar="KEY", help="Activate WorkerBee with a product key")
    for flag in ("--dry-run", "--resume", "--allow-secrets", "--all", "--yes", "--elevated"):
        ap.add_argument(flag, action="store_true", help=argparse.SUPPRESS if flag == "--elevated" else None)
    args = ap.parse_args()
    code = 0
    try:
        if args.activate:
            cfg = load_config(args.config)
            info = licensing.activate_key(args.activate, cfg)
            print(f"Activated! License key: {info['license_key']}")
        else:
            run(args)
    except (Abort, OSError, UnicodeError, ValueError, RuntimeError, ConnectionError) as e: print(f"\nSTOPPED: {e}"); code = 1
    except KeyboardInterrupt: print("\nInterrupted."); code = 1
    if args.elevated: input("Press Enter to close...")
    sys.exit(code)

if __name__ == "__main__":
    main()
