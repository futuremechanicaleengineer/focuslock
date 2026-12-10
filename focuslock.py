"""FocusLock - calm website & app blocker with named, scheduled blocks (Windows).

GUI:      FocusLock.exe
Guard:    FocusLock.exe --guard a|b   (headless enforcer, started by the installer)
Build:    run build.bat
"""
import ctypes, datetime as dt, json, os, random, shutil, socket, string, subprocess, sys, threading, time, uuid

APP = "FocusLock"
DATA = os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), APP)
CFG = os.path.join(DATA, "config.json")
INST_DIR = os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), APP)
INST_EXE = os.path.join(INST_DIR, "FocusLock.exe")
HOSTS = r"C:\Windows\System32\drivers\etc\hosts"
MB, ME = "# BEGIN FOCUSLOCK", "# END FOCUSLOCK"
TASK = "FocusLockGuard"
NOWIN, DETACH = 0x08000000, 0x00000208
DEFAULT = {"blocks": [], "wallpaper": "", "pause_until": 0, "shutdown": False, "seeded": False}
# Starter allow-list: YouTube + Claude + Gemini (and the helper domains they need to load)
PRESET = ["youtube.com", "youtu.be", "youtube-nocookie.com", "ytimg.com", "googlevideo.com", "ggpht.com",
          "gemini.google.com", "accounts.google.com", "apis.google.com", "clients6.google.com",
          "play.google.com", "ogs.google.com", "gstatic.com", "googleapis.com", "googleusercontent.com",
          "claude.ai", "claude.com", "anthropic.com", "challenges.cloudflare.com"]
SYS_ALLOW = ["msftconnecttest.com", "msftncsi.com"]  # keeps Windows' "connected" indicator happy


# ------------------------------------------------------------------ core ---
def load():
    try:
        with open(CFG, encoding="utf-8") as f:
            return {**DEFAULT, **json.load(f)}
    except Exception:
        return dict(DEFAULT)


def save(c):
    os.makedirs(DATA, exist_ok=True)
    with open(CFG + ".tmp", "w", encoding="utf-8") as f:
        json.dump(c, f, indent=1)
    os.replace(CFG + ".tmp", CFG)


def run(*a):
    return subprocess.run(list(a), capture_output=True, stdin=subprocess.DEVNULL, creationflags=NOWIN)


def new_block():
    return {"id": uuid.uuid4().hex[:8], "name": "", "sites": [], "apps": [], "days": [0, 1, 2, 3, 4],
            "start": "09:00", "end": "17:00", "scheduled": True, "enabled": True, "strict": True, "until": 0, "mode": "block"}


def tmin(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def is_active(b):
    if b.get("until", 0) > time.time():
        return True
    if not (b["enabled"] and b["scheduled"]):
        return False
    n = dt.datetime.now()
    s, e, cur, d = tmin(b["start"]), tmin(b["end"]), n.hour * 60 + n.minute, n.weekday()
    if s < e:
        return d in b["days"] and s <= cur < e
    if s == e:
        return d in b["days"]
    return (d in b["days"] and cur >= s) or (((d - 1) % 7) in b["days"] and cur < e)  # overnight


def active_blocks(c):
    return [] if c["pause_until"] > time.time() else [b for b in c["blocks"] if is_active(b)]


def is_locked(c):
    return any(b["strict"] or b.get("until", 0) > time.time() for b in active_blocks(c))


def norm(s):
    s = s.strip().lower().replace("https://", "").replace("http://", "").split("/")[0].split("?")[0]
    return s[4:] if s.startswith("www.") else s


def hosts_apply(sites):
    try:
        with open(HOSTS, encoding="utf-8", errors="ignore") as f:
            cur = f.read()
        keep, skip = [], False
        for l in cur.splitlines():
            if l.strip() == MB: skip = True; continue
            if l.strip() == ME: skip = False; continue
            if not skip: keep.append(l)
        new = "\n".join(keep).rstrip() + "\n"
        if sites:
            new += "\n" + MB + "\n" + "".join(f"0.0.0.0 {h}\n::1 {h}\n" for s in sites
                                              for h in (s, "www." + s, "m." + s)) + ME + "\n"
        if new != cur:
            with open(HOSTS, "w", encoding="utf-8", newline="\r\n") as f:
                f.write(new)
            run("ipconfig", "/flushdns")
    except Exception:
        pass


_doh = [None]


def doh(off):
    """While blocking, tell Chrome/Edge not to use DNS-over-HTTPS (it bypasses the hosts file)."""
    if _doh[0] == off: return
    _doh[0] = off
    import winreg as w
    S, D = w.REG_SZ, w.REG_DWORD
    pols = [(r"SOFTWARE\Policies\Google\Chrome", "DnsOverHttpsMode", S, "off"),
            (r"SOFTWARE\Policies\Microsoft\Edge", "DnsOverHttpsMode", S, "off"),
            (r"SOFTWARE\Policies\BraveSoftware\Brave", "DnsOverHttpsMode", S, "off"),
            (r"SOFTWARE\Policies\Mozilla\Firefox\DNSOverHTTPS", "Enabled", D, 0),
            (r"SOFTWARE\Policies\Mozilla\Firefox\DNSOverHTTPS", "Locked", D, 1)]
    for path, name, typ, val in pols:
        try:
            if off:
                k = w.CreateKeyEx(w.HKEY_LOCAL_MACHINE, path, 0, w.KEY_SET_VALUE)
                w.SetValueEx(k, name, 0, typ, val)
            else:
                k = w.OpenKey(w.HKEY_LOCAL_MACHINE, path, 0, w.KEY_SET_VALUE)
                w.DeleteValue(k, name)
        except OSError:
            pass


def kill_apps(apps):
    import psutil
    names = {a.strip().lower() for a in apps if a.strip()}
    names |= {n + ".exe" for n in list(names) if not n.endswith(".exe")}
    for p in psutil.process_iter(["name"]):
        try:
            if (p.info["name"] or "").lower() in names: p.kill()
        except Exception:
            pass


# ---- "allow only these sites" mode: a tiny local DNS server answers only allowed names ----
LOCAL_SUFFIX = (".local", ".lan", ".home", ".internal", ".arpa", ".localdomain")
DNS_FLAG = os.path.join(DATA, "dns.flag")  # exists while we have pointed Windows' DNS at ourselves
ALLOW = {"set": set()}


def dns_ok(name):
    if "." not in name or name.endswith(LOCAL_SUFFIX):
        return True
    return any(name == d or name.endswith("." + d) for d in ALLOW["set"])


def dns_reply(data):
    """Allowed name -> forward upstream. Anything else -> NXDOMAIN (the site 'does not exist')."""
    try:
        i, labels = 12, []
        while data[i]:
            labels.append(data[i + 1:i + 1 + data[i]].decode("ascii", "ignore").lower())
            i += data[i] + 1
        qend = i + 5
        if dns_ok(".".join(labels)):
            for up in ("1.1.1.1", "8.8.8.8"):
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                        s.settimeout(3); s.sendto(data, (up, 53))
                        return s.recv(4096)
                except Exception:
                    pass
            return None
        return data[:2] + b"\x81\x83" + data[4:6] + b"\x00" * 6 + data[12:qend]
    except Exception:
        return None


class DNS:
    def __init__(self):
        self.socks, self.addrs, self.t = [], [], 0

    def start(self):
        socks, addrs = [], []
        for fam, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            try:
                s = socket.socket(fam, socket.SOCK_DGRAM); s.bind((addr, 53)); socks.append(s); addrs.append(addr)
            except OSError:
                if fam == socket.AF_INET:
                    return False  # port 53 busy: the other guard already owns it
        self.socks, self.addrs, self.t = socks, addrs, time.time()
        for s in socks:
            threading.Thread(target=self.serve, args=(s,), daemon=True).start()
        return True

    def serve(self, s):
        while True:
            try:
                data, addr = s.recvfrom(4096)
            except ConnectionResetError:
                continue  # Windows quirk: ICMP "port unreachable" surfaces here
            except OSError:
                return  # socket closed
            threading.Thread(target=self.answer, args=(s, data, addr), daemon=True).start()

    def answer(self, s, data, addr):
        r = dns_reply(data)
        if r:
            try: s.sendto(r, addr)
            except OSError: pass

    def stop(self):
        for s in self.socks:
            try: s.close()
            except OSError: pass
        self.socks = []


dns = DNS()


def set_dns(addrs):
    ps = lambda cmd: run("powershell", "-NoProfile", "-NonInteractive", "-Command", cmd)
    if addrs:
        a = ",".join(f"'{x}'" for x in addrs)
        ps("Get-NetAdapter | Where-Object Status -eq 'Up' | ForEach-Object "
           "{ Set-DnsClientServerAddress -InterfaceIndex $_.ifIndex -ServerAddresses (" + a + ") }")
        open(DNS_FLAG, "w").close()
    else:
        ps("Get-NetAdapter | ForEach-Object { Set-DnsClientServerAddress -InterfaceIndex $_.ifIndex -ResetServerAddresses }")
        try: os.remove(DNS_FLAG)
        except OSError: pass
    run("ipconfig", "/flushdns")


def restore_dns():
    if os.path.exists(DNS_FLAG): set_dns(None)


def manage_dns(want):
    if want:
        if not dns.socks:
            if dns.start(): set_dns(dns.addrs)
        elif time.time() - dns.t > 30:  # re-assert in case DNS settings were changed
            dns.t = time.time(); set_dns(dns.addrs)
    else:
        dns.stop(); restore_dns()


def enforce():
    act = active_blocks(load())
    deny = sorted({norm(s) for b in act if b.get("mode") != "allow" for s in b["sites"] if norm(s)})
    allow_b = [b for b in act if b.get("mode") == "allow"]
    hosts_apply(deny)
    doh(bool(act))
    ALLOW["set"] = ({norm(s) for b in allow_b for s in b["sites"] if norm(s)} | set(SYS_ALLOW)) - set(deny)
    manage_dns(bool(allow_b))
    kill_apps([a for b in act for a in b["apps"]])


# ------------------------------------------------- guards / install ---
K32 = ctypes.windll.kernel32 if os.name == "nt" else None


def mutex(name):
    h = K32.CreateMutexW(None, False, "Global\\" + name)
    return h, K32.GetLastError() == 183


def mutex_exists(name):
    h = K32.OpenMutexW(0x100000, False, "Global\\" + name)
    if h: K32.CloseHandle(h)
    return bool(h)


def exe():
    return INST_EXE if os.path.exists(INST_EXE) else sys.executable


def res(name):  # a file bundled inside the .exe (or next to the script when run directly)
    return os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), name)


def spawn(*args):
    subprocess.Popen([exe(), *args], creationflags=DETACH, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def make_task():
    run("schtasks", "/create", "/tn", TASK, "/tr", f'"{INST_EXE}" --guard a',
        "/sc", "onstart", "/ru", "SYSTEM", "/rl", "HIGHEST", "/f")


def guard(role):
    h, dup = mutex("FocusLockGuard_" + role)
    if dup: return
    other, n = ("b" if role == "a" else "a"), 0
    while True:
        try:
            if load()["shutdown"]:
                hosts_apply([]); doh(False); restore_dns(); return
            enforce()
            if not mutex_exists("FocusLockGuard_" + other): spawn("--guard", other)
            n += 1
            if n % 15 == 0 and os.path.exists(INST_EXE) and run("schtasks", "/query", "/tn", TASK).returncode:
                make_task()  # someone deleted the startup task -> put it back
        except Exception:
            pass
        time.sleep(2)


def installed():
    return os.path.abspath(sys.executable).lower() == INST_EXE.lower()


def install():
    os.makedirs(INST_DIR, exist_ok=True); os.makedirs(DATA, exist_ok=True)
    if not installed(): shutil.copy2(sys.executable, INST_EXE)
    for d in (INST_DIR, DATA):  # SYSTEM + Admins full, Users read-only
        run("icacls", d, "/inheritance:r", "/grant:r", "*S-1-5-18:(OI)(CI)F",
            "*S-1-5-32-544:(OI)(CI)F", "*S-1-5-32-545:(OI)(CI)RX")
    make_task(); run("schtasks", "/run", "/tn", TASK)


def uninstall():
    c = load(); c["shutdown"] = True; save(c)
    run("schtasks", "/delete", "/tn", TASK, "/f")
    time.sleep(5)
    hosts_apply([]); doh(False); restore_dns()
    subprocess.Popen(f'cmd /c ping -n 8 127.0.0.1 >nul & rmdir /s /q "{INST_DIR}" & rmdir /s /q "{DATA}"',
                     shell=True, creationflags=NOWIN)


# ------------------------------------------------------------------ GUI ---
QSS = """
* { font-family: "Segoe UI"; font-size: 13px; color: #eef2f6; }
QDialog, QMessageBox, QInputDialog { background: #1c2733; }
QFrame#card { background: rgba(255,255,255,26); border: 1px solid rgba(255,255,255,40); border-radius: 18px; }
QPushButton { background: rgba(255,255,255,30); border: none; border-radius: 10px; padding: 8px 16px; }
QPushButton:hover { background: rgba(255,255,255,55); }
QPushButton:disabled { color: rgba(255,255,255,80); background: rgba(255,255,255,12); }
QPushButton#accent { background: #6fb8b0; color: #0e1a1f; font-weight: 600; }
QPushButton#accent:hover { background: #86cdc5; }
QPushButton#nav { text-align: left; padding: 11px 14px; background: transparent; }
QPushButton#nav:checked { background: rgba(255,255,255,42); }
QPushButton#day { padding: 6px 0; min-width: 34px; }
QPushButton#day:checked { background: #6fb8b0; color: #0e1a1f; font-weight: 600; }
QComboBox QAbstractItemView { background: #1c2733; selection-background-color: #3d6b6b; }
QLineEdit, QPlainTextEdit, QTimeEdit, QComboBox { background: rgba(0,0,0,80); border: 1px solid rgba(255,255,255,40);
  border-radius: 10px; padding: 6px; }
QScrollArea { background: transparent; border: none; }
QScrollArea > QWidget > QWidget { background: transparent; }
QScrollBar:vertical { width: 8px; background: transparent; }
QScrollBar::handle:vertical { background: rgba(255,255,255,60); border-radius: 4px; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
"""


def gui():
    from PySide6.QtCore import Qt, QTime, QTimer
    from PySide6.QtGui import QAction, QColor, QFont, QIcon, QLinearGradient, QPainter, QPixmap
    from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame,
        QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
        QScrollArea, QStackedWidget, QSystemTrayIcon, QTimeEdit, QVBoxLayout, QWidget)

    app = QApplication(sys.argv)
    app.setStyleSheet(QSS); app.setQuitOnLastWindowClosed(False)
    h, dup = mutex("FocusLockGUI")
    if dup: return

    if not installed() and QMessageBox.question(None, APP, "Install FocusLock now?\n\nIt will protect itself "
            "from being closed while a block is active.") == QMessageBox.Yes:
        install(); subprocess.Popen([INST_EXE], creationflags=DETACH); return
    if not mutex_exists("FocusLockGuard_a") and os.path.exists(INST_EXE): spawn("--guard", "a")
    c = load()
    if not c["blocks"] and not c["seeded"]:  # starter block: only YouTube, Claude & Gemini allowed
        b = new_block(); b.update(name="Deep focus", mode="allow", sites=list(PRESET), scheduled=False)
        c["blocks"].append(b); c["seeded"] = True; save(c)
    c = load()
    if not c["wallpaper"] and not c.get("wall_seeded"):  # bundled default wallpaper, first run only
        try:
            os.makedirs(DATA, exist_ok=True)
            dst = os.path.join(DATA, "wallpaper.jpg"); shutil.copy(res("wallpaper.jpg"), dst); c["wallpaper"] = dst
        except Exception:
            pass
        c["wall_seeded"] = True; save(c)

    def icon():
        pm = QPixmap(64, 64); pm.fill(Qt.transparent)
        p = QPainter(pm); p.setRenderHint(QPainter.Antialiasing); p.setBrush(QColor("#6fb8b0")); p.setPen(Qt.NoPen)
        p.drawEllipse(4, 4, 56, 56); p.setBrush(QColor("#16222f")); p.drawEllipse(22, 22, 20, 20); p.end()
        return QIcon(pm)

    def mod(fn):
        c = load(); fn(c); save(c)

    def label(t, size=13, bold=False, dim=False):
        l = QLabel(t); f = QFont("Segoe UI", 1); f.setPixelSize(size); f.setBold(bold); l.setFont(f)
        if dim: l.setStyleSheet("color: rgba(238,242,246,150);")
        return l

    class Editor(QDialog):
        def __init__(self, b, parent):
            super().__init__(parent); self.b, self.deleted = b, False
            self.setWindowTitle("Block"); self.setMinimumWidth(480)
            L = QVBoxLayout(self); L.setSpacing(10)
            self.name = QLineEdit(b["name"]); self.name.setPlaceholderText("Name  (e.g. Study time)")
            self.sites = QPlainTextEdit("\n".join(b["sites"])); self.sites.setPlaceholderText("Websites, one per line\nyoutube.com")
            self.apps = QPlainTextEdit("\n".join(b["apps"])); self.apps.setPlaceholderText("Apps, one per line\ndiscord.exe")
            for w in (self.sites, self.apps): w.setFixedHeight(90)
            self.mode = QComboBox(); self.mode.addItems(["Block these websites", "Allow ONLY these websites (block everything else)"])
            self.mode.setCurrentIndex(1 if b.get("mode") == "allow" else 0)
            self.wl = label("Websites", bold=True); self.mode.currentIndexChanged.connect(self.mode_changed); self.mode_changed()
            self.sched = QCheckBox("Run on a schedule"); self.sched.setChecked(b["scheduled"])
            self.days = []
            dr = QHBoxLayout()
            for i, t in enumerate("MTWTFSS"):
                d = QPushButton(t); d.setObjectName("day"); d.setCheckable(True); d.setChecked(i in b["days"])
                self.days.append(d); dr.addWidget(d)
            self.t1, self.t2 = QTimeEdit(QTime.fromString(b["start"], "HH:mm")), QTimeEdit(QTime.fromString(b["end"], "HH:mm"))
            for t in (self.t1, self.t2): t.setDisplayFormat("HH:mm")
            tr = QHBoxLayout(); tr.addWidget(label("From")); tr.addWidget(self.t1); tr.addWidget(label("to")); tr.addWidget(self.t2); tr.addStretch()
            self.strict = QCheckBox("Lock while active (can't be edited or stopped)"); self.strict.setChecked(b["strict"])
            for w in (self.name, self.mode, self.wl, self.sites, label("Apps to block", bold=True), self.apps,
                      self.sched): L.addWidget(w)
            L.addLayout(dr); L.addLayout(tr); L.addWidget(self.strict)
            row = QHBoxLayout(); dele = QPushButton("Delete"); cancel = QPushButton("Cancel"); ok = QPushButton("Save")
            ok.setObjectName("accent"); row.addWidget(dele); row.addStretch(); row.addWidget(cancel); row.addWidget(ok); L.addLayout(row)
            dele.clicked.connect(self.remove); cancel.clicked.connect(self.reject); ok.clicked.connect(self.done_ok)

        def mode_changed(self):
            allow = self.mode.currentIndex() == 1
            self.wl.setText("Allowed websites (everything else is blocked)" if allow else "Blocked websites")
            if allow and not self.sites.toPlainText().strip(): self.sites.setPlainText("\n".join(PRESET))

        def remove(self): self.deleted = True; self.accept()

        def done_ok(self):
            if not self.name.text().strip(): self.name.setFocus(); return
            b = self.b
            b.update(name=self.name.text().strip(), mode="allow" if self.mode.currentIndex() == 1 else "block", scheduled=self.sched.isChecked(), strict=self.strict.isChecked(),
                     sites=[norm(s) for s in self.sites.toPlainText().splitlines() if norm(s)],
                     apps=[a.strip() for a in self.apps.toPlainText().splitlines() if a.strip()],
                     days=[i for i, d in enumerate(self.days) if d.isChecked()],
                     start=self.t1.time().toString("HH:mm"), end=self.t2.time().toString("HH:mm"))
            self.accept()

    class NoPaste(QPlainTextEdit):
        def insertFromMimeData(self, s): pass

    class Emergency(QDialog):
        def __init__(self, parent):
            super().__init__(parent); self.setWindowTitle("Emergency unlock"); self.setMinimumWidth(520)
            self.txt = "".join(random.choices(string.ascii_letters + string.digits, k=120))
            L = QVBoxLayout(self)
            L.addWidget(label("Type this text exactly (pasting is disabled). It pauses every block for 15 minutes.", dim=True))
            t = label(self.txt, 15, True); t.setWordWrap(True); t.setTextInteractionFlags(Qt.NoTextInteraction)
            t.setStyleSheet("font-family: Consolas; color: #86cdc5;"); L.addWidget(t)
            self.box = NoPaste(); self.box.setFixedHeight(90); L.addWidget(self.box)
            self.go = QPushButton("Unlock"); self.go.setObjectName("accent"); self.go.setEnabled(False); L.addWidget(self.go)
            self.box.textChanged.connect(lambda: self.go.setEnabled(self.box.toPlainText() == self.txt))
            self.go.clicked.connect(self.accept)

    class Main(QWidget):
        def __init__(self):
            super().__init__(); self.setWindowTitle(APP); self.resize(980, 680); self.setMinimumSize(820, 560)
            self.setWindowIcon(icon()); self.wall, self.cache, self.sig, self.quitting = None, None, None, False
            self.load_wall()
            root = QHBoxLayout(self); root.setContentsMargins(20, 20, 20, 20); root.setSpacing(18)
            side = QFrame(); side.setObjectName("card"); side.setFixedWidth(200)
            sl = QVBoxLayout(side); sl.setContentsMargins(14, 18, 14, 14)
            sl.addWidget(label("● FocusLock", 18, True)); sl.addSpacing(18)
            self.stack, grp = QStackedWidget(), QButtonGroup(self)
            for i, t in enumerate(("Blocks", "Settings")):
                b = QPushButton(t); b.setObjectName("nav"); b.setCheckable(True); b.setChecked(i == 0)
                grp.addButton(b, i); sl.addWidget(b); b.clicked.connect(lambda _, i=i: self.stack.setCurrentIndex(i))
            sl.addStretch(); self.pill = label("", 12); self.pill.setWordWrap(True); sl.addWidget(self.pill)
            root.addWidget(side); root.addWidget(self.stack, 1)
            # blocks page
            pg = QWidget(); pl = QVBoxLayout(pg); pl.setContentsMargins(0, 0, 0, 0)
            top = QHBoxLayout(); col = QVBoxLayout(); self.hello, self.sub = label("", 26, True), label("", 13, dim=True)
            col.addWidget(self.hello); col.addWidget(self.sub); top.addLayout(col); top.addStretch()
            nb = QPushButton("+  New block"); nb.setObjectName("accent"); nb.clicked.connect(self.add); top.addWidget(nb, 0, Qt.AlignTop)
            pl.addLayout(top); pl.addSpacing(10)
            sc = QScrollArea(); sc.setWidgetResizable(True); self.listw = QWidget(); self.lay = QVBoxLayout(self.listw)
            self.lay.setSpacing(12); self.lay.setContentsMargins(0, 0, 8, 0); sc.setWidget(self.listw); pl.addWidget(sc)
            self.stack.addWidget(pg)
            # settings page
            st = QFrame(); st.setObjectName("card"); sv = QVBoxLayout(st); sv.setContentsMargins(24, 22, 24, 22); sv.setSpacing(12)
            sv.addWidget(label("Settings", 22, True)); sv.addWidget(label("Wallpaper", 15, True))
            wr = QHBoxLayout(); a, r = QPushButton("Choose image…"), QPushButton("Remove"); wr.addWidget(a); wr.addWidget(r); wr.addStretch()
            a.clicked.connect(self.pick_wall); r.clicked.connect(lambda: self.set_wall(""))
            sv.addLayout(wr); sv.addSpacing(8); sv.addWidget(label("Safety", 15, True))
            self.emb = QPushButton("Emergency unlock…"); self.emb.clicked.connect(self.emergency)
            self.unb = QPushButton("Uninstall FocusLock"); self.unb.clicked.connect(self.remove_app)
            sv.addWidget(self.emb); sv.addWidget(self.unb); sv.addStretch(); self.stack.addWidget(st)
            # tray
            self.tray = QSystemTrayIcon(icon(), self); m = QMenu()
            sh, qt = QAction("Open FocusLock", self), QAction("Quit", self)
            sh.triggered.connect(self.show_me); qt.triggered.connect(self.quit); m.addAction(sh); m.addAction(qt)
            self.tray.setContextMenu(m); self.tray.activated.connect(lambda r: self.show_me() if r == QSystemTrayIcon.Trigger else None)
            self.tray.show()
            self.timer = QTimer(self); self.timer.timeout.connect(self.refresh); self.timer.start(2000); self.refresh()

        # wallpaper
        def load_wall(self):
            p = load()["wallpaper"]; self.wall = QPixmap(p) if p and os.path.exists(p) else None; self.cache = None

        def set_wall(self, p):
            mod(lambda c: c.update(wallpaper=p)); self.load_wall(); self.update()

        def pick_wall(self):
            f, _ = QFileDialog.getOpenFileName(self, "Wallpaper", "", "Images (*.png *.jpg *.jpeg *.bmp *.webp)")
            if f:
                dst = os.path.join(DATA, "wallpaper" + os.path.splitext(f)[1].lower())
                try: shutil.copy(f, dst)
                except Exception: dst = f
                self.set_wall(dst)

        def paintEvent(self, e):
            p = QPainter(self)
            if self.wall and not self.wall.isNull():
                if not self.cache or self.cache[0] != self.size():
                    self.cache = (self.size(), self.wall.scaled(self.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))
                s = self.cache[1]; p.drawPixmap((self.width() - s.width()) // 2, (self.height() - s.height()) // 2, s)
                p.fillRect(self.rect(), QColor(8, 14, 22, 150))
            else:
                g = QLinearGradient(0, 0, self.width(), self.height())
                g.setColorAt(0, QColor("#16222f")); g.setColorAt(.55, QColor("#2b4455")); g.setColorAt(1, QColor("#3d6b6b"))
                p.fillRect(self.rect(), g)

        # blocks
        def locked_block(self, b, c):
            return is_active(b) and c["pause_until"] <= time.time() and (b["strict"] or b.get("until", 0) > time.time())

        def refresh(self):
            c = load(); act = [b["id"] for b in active_blocks(c)]; paused = c["pause_until"] > time.time()
            sig = json.dumps([c["blocks"], act, paused]); lk = is_locked(c)
            n = dt.datetime.now().hour
            self.hello.setText("Good morning" if n < 12 else "Good afternoon" if n < 18 else "Good evening")
            self.sub.setText("Emergency pause is on" if paused else
                             f"{'🔒 Locked · ' if lk else ''}{len(act)} block{'s' * (len(act) != 1)} active" if act else "All clear. Stay calm, stay focused.")
            self.pill.setText("🔒 Locked" if lk else f"● {len(act)} active" if act else "○ Idle")
            self.unb.setEnabled(not lk); self.emb.setEnabled(lk)
            if sig == self.sig: return
            self.sig = sig
            while self.lay.count():
                w = self.lay.takeAt(0).widget()
                if w: w.deleteLater()
            if not c["blocks"]:
                self.lay.addWidget(label("No blocks yet. Create one to get started.", 14, dim=True))
            for b in c["blocks"]: self.lay.addWidget(self.card(b, c))
            self.lay.addStretch()

        def card(self, b, c):
            f = QFrame(); f.setObjectName("card"); L = QHBoxLayout(f); L.setContentsMargins(20, 16, 20, 16)
            col = QVBoxLayout(); col.addWidget(label(b["name"], 17, True))
            when = ("Every day" if len(b["days"]) == 7 else " ".join("Mon Tue Wed Thu Fri Sat Sun".split()[d] for d in sorted(b["days"]))) + \
                   f" · {b['start']}–{b['end']}" if b["scheduled"] else "Manual only"
            col.addWidget(label(f"{when}  ·  {'Allow-only: ' if b.get('mode') == 'allow' else ''}{len(b['sites'])} sites, {len(b['apps'])} apps", dim=True)); L.addLayout(col, 1)
            lk, on = self.locked_block(b, c), is_active(b) and c["pause_until"] <= time.time()
            st = label("🔒 Locked" if lk else "Active" if on else "Off" if not b["enabled"] and b["scheduled"] else "Idle")
            st.setStyleSheet(f"background: {'rgba(111,184,176,70)' if on else 'rgba(255,255,255,25)'}; border-radius: 10px; padding: 4px 12px;")
            L.addWidget(st)
            sw = QCheckBox("Scheduled"); sw.setChecked(b["enabled"]); sw.setEnabled(not lk and b["scheduled"])
            sw.toggled.connect(lambda v, i=b["id"]: self.patch(i, enabled=v)); L.addWidget(sw)
            fn, ed = QPushButton("Focus now"), QPushButton("Edit")
            ed.setEnabled(not lk); fn.setEnabled(not lk)
            fn.clicked.connect(lambda _, i=b["id"]: self.focus(i)); ed.clicked.connect(lambda _, bb=b: self.edit(bb))
            L.addWidget(fn); L.addWidget(ed); return f

        def patch(self, i, **kw):
            def f(c):
                for b in c["blocks"]:
                    if b["id"] == i: b.update(kw)
            mod(f); self.sig = None; self.refresh()

        def add(self): self.edit(new_block(), True)

        def edit(self, b, new=False):
            d = Editor(dict(b), self)
            if not d.exec(): return
            def f(c):
                c["blocks"] = [x for x in c["blocks"] if x["id"] != b["id"]]
                if not d.deleted: c["blocks"].append(d.b)
            mod(f); self.sig = None; self.refresh()

        def focus(self, i):
            m, ok = QInputDialog.getInt(self, "Focus now", "Lock this block for how many minutes?\nYou won't be able to stop it early.", 25, 1, 1440)
            if ok: self.patch(i, until=time.time() + m * 60)

        # safety
        def emergency(self):
            if Emergency(self).exec():
                def f(c):
                    c["pause_until"] = time.time() + 900
                    for b in c["blocks"]: b["until"] = 0
                mod(f); self.sig = None; self.refresh()

        def remove_app(self):
            if is_locked(load()): return
            if QMessageBox.question(self, APP, "Uninstall FocusLock and remove all blocks?") == QMessageBox.Yes:
                self.quitting = True; uninstall(); QApplication.quit()

        # window
        def show_me(self): self.showNormal(); self.raise_(); self.activateWindow()

        def quit(self):
            if is_locked(load()):
                self.tray.showMessage(APP, "A block is locked, so FocusLock can't be closed right now.")
            else:
                self.quitting = True; QApplication.quit()

        def closeEvent(self, e):
            if self.quitting: e.accept()
            else: e.ignore(); self.hide()

    w = Main(); w.show(); sys.exit(app.exec())


def main():
    a = sys.argv[1:]
    if "--guard" in a:
        i = a.index("--guard"); guard(a[i + 1] if len(a) > i + 1 else "a")
    else:
        gui()


if __name__ == "__main__":
    main()
