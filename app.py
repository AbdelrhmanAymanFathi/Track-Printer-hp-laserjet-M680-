#!/usr/bin/env python3
"""Printer job log tracker (HP M680). Standard library only."""
import csv, hashlib, html, http.cookiejar, ipaddress, io, os, re, secrets, sqlite3, ssl, threading, time, urllib.error, urllib.request
from collections import Counter
from datetime import datetime, timedelta
from html.parser import HTMLParser
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

EVERY = int(os.environ.get("EVERY", "5"))
PORT = int(os.environ.get("PORT", "2019"))
BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "jobs.db")
CERT = os.path.join(BASE, "printer.pem")
DATE = "%m/%d/%Y %I:%M:%S %p"
VERSION = "v12 · Autostart"
DEFAULT_JOBLOG_PATH = "/hp/device/JobLogReport/Edit?jsAnchor=JobLogReportViewSectionId"
DEFAULT_PRINTER_URL = "https://192.168.1.55"
COLOR_SETTINGS_PATH = "/hp/device/RestrictColor/Index"
COLOR_SETTING_OPTIONS = {
    "EnableColor": ("تفعيل الألوان", "ستُطبع المهام الملونة بالألوان."),
    "DisableColor": ("تعطيل الألوان", "ستتحول المهام الملونة إلى أبيض وأسود أو تدرج رمادي."),
    "ColorIfAllowed": ("حسب صلاحيات المستخدم والتطبيق", "تُطبّق قيود الألوان حسب صلاحيات المستخدم وإعدادات التطبيق."),
}
DEFAULT_COLOR_USAGE_PATH = (
    "/hp/device/ReportsAndTestsView/Index?id=37e25f7d-7642-452f-926a-d1cafa8e0772"
    "&StepBackController=RestrictColor&StepBackAction=Edit"
    "&StepBackAnchor=RestrictColorUsageJobLogViewSectionId"
    "&jsAnchor=RestrictColorUsageJobLogViewSectionId"
)

def is_joblog_url(value):
    return "/joblogreport/" in urlparse(value).path.lower() or "/joblog/" in urlparse(value).path.lower()

def normalize_printer_url(value):
    value = value.strip()
    if not value:
        raise ValueError("اكتب عنوان الطابعة أو رابط صفحة Job Log")
    if "://" not in value:
        value = "https://" + value
    try:
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError
        _ = parsed.port
    except ValueError as e:
        raise ValueError("عنوان الطابعة غير صالح؛ استخدم عنوان IP أو رابط HTTP/HTTPS") from e
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if is_joblog_url(value):
        return value
    return origin + DEFAULT_JOBLOG_PATH

def normalize_printer_ip(value):
    try:
        address = ipaddress.ip_address(str(value).strip())
    except ValueError as e:
        raise ValueError("اكتب عنوان IP صحيح للطابعة") from e
    if getattr(address, "scope_id", None):
        raise ValueError("اكتب عنوان IP للطابعة بدون نطاق IPv6")
    host = f"[{address.compressed}]" if address.version == 6 else address.compressed
    return f"https://{host}"

_configured_joblog = os.environ.get("JOBLOG_URL", "").strip()
_configured_log = os.environ.get("LOG_URL", "").strip()
_source_url = _configured_joblog or _configured_log or os.environ.get("PRINTER_URL", DEFAULT_PRINTER_URL)
JOBLOG_URL = normalize_printer_url(_source_url)
_printer_origin = urlparse(JOBLOG_URL)
BASE_URL = f"{_printer_origin.scheme}://{_printer_origin.netloc}"
# Color Usage exposes the original filename in its App column.
LOG_URL = _configured_log if _configured_log and not is_joblog_url(_configured_log) else BASE_URL + DEFAULT_COLOR_USAGE_PATH
JOBLOG_ALT = BASE_URL + "/hp/device/JobLogReport/Index"
PASSWORD = ""
status = "أدخل كلمة مرور الطابعة في صفحة الدخول لبدء سحب السجل"
POLL_WAKE = threading.Event()
POLL_LOCK = threading.Lock()
POLL_THREAD = None
SESSIONS = set()
SHARED_OPENER = None   # جلسة الدخول اللي نجحت من صفحة الدخول، البولينج بيكمل عليها

class Rows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None
    def handle_starttag(self, tag, attrs):
        if tag == "tr": self.row = []
        elif tag == "td" and self.row is not None: self.cell, self.full = [], ""
        if self.cell is not None:
            self.full = max(self.full, dict(attrs).get("title") or "", key=len)
    def handle_endtag(self, tag):
        if tag == "td" and self.cell is not None:
            text = " ".join("".join(self.cell).split())
            short = text.rstrip(". \u2026")
            if short != text and self.full.startswith(short): text = self.full
            self.row.append(text); self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row); self.row = None
    def handle_data(self, data):
        if self.cell is not None: self.cell.append(data)

def parse(text):
    p = Rows(); p.feed(text); out = []
    for r in p.rows:
        if len(r) < 7: continue
        try:
            when = datetime.strptime(r[0], DATE).isoformat(" ")
            out.append((when, r[1], r[2], r[3], int(r[4]), int(r[5]), int(r[6])))
        except ValueError:
            continue
    return out

LABELS = ["شغل", "شخصي", "محتاج مراجعة"]
DEFAULT_WORDS = {
    "work.txt": "كشف\nحضور\nانصراف\nفاتورة\nعقد\nمرتبات\nعرض سعر\nتقرير\nخطاب\ndelton\ninvoice\nquotation\nreport\ncontract\n",
    "personal.txt": "cv\nسيرة ذاتية\nرواية\nلعبة\nتذكرة\nwhatsapp\nfacebook\ngame\nticket\nnetflix\n",
}

def words(name):
    path = os.path.join(BASE, name)
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write(DEFAULT_WORDS[name])
    with open(path, encoding="utf-8-sig") as f:
        return [w.strip().lower() for w in f if w.strip()]

def classify(doc, work, personal):
    name = doc.lower().replace("_", " ")
    def has(w):   # الكلمة الإنجليزي لازم تكون لوحدها، عشان cv متطابقش جوه كلمة تانية
        if w.isascii():
            return re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", name) is not None
        return w in name
    w, p = any(map(has, work)), any(map(has, personal))
    if w == p:
        return LABELS[2]
    return LABELS[0] if w else LABELS[1]

# ساعة البرنتر كانت متقدمة 9 ساعات و55 دقيقة لحد ما اتظبطت يوم 20/12/2026 قبل 10:59 الصبح
# (اتحسب من وقت حفظ ملفات الاسكان في فولدر الشبكة مقارنة بوقت البرنتر لنفس الملف).
# العمليات دي اتسجلت بالوقت الغلط، فبنرجّعها 12 ساعة مرة واحدة بس، ونحفظ الفرق في clock_fix
# عشان لما البرنتر يعرضها بعدين بتاريخ كامل الوقت ميرجعش غلط تاني.
CLOCK_FIX_ID = "printer-clock-pm-2026-12-20"
CLOCK_FIX_SECONDS = -35692
CLOCK_FIX_V2_ID = "printer-clock-offset-35692"
CLOCK_FIX_JOBS = (
    "fde83f95-3545-4384-a9a7-68d81c5002af",
    "e10cdb53-9b43-4acd-98a5-dc7757b8ed72",
    "06ff3a59-eeab-4df7-b58c-c961e120c84c",
    "387bd48a-0530-4241-b4db-3a40cc099be4",
    "8d18dde5-0393-4af0-b764-a1da99fd9ba2",
    "e6653866-899f-426e-a241-10ef5c91495b",
    "c2846ea9-0b9f-445f-bdd1-a1e9c18130a3",
    "fab314af-c5ed-46e6-a088-695818c1db93",
    "2b37ed55-21f5-443d-a736-7cc3bc5b72db",
    "e1511fe2-853d-4075-91c7-90ef3de189bd",
    "ab31da8e-e68d-4883-9ead-9dcc8a9732a6",
    "e49eb256-83e0-4a6c-8e3e-49df73a27cc8",
    "dd8a798e-6e1b-4834-a03d-a70e13133ef7",
    "a28b1bc0-1d99-4ff9-b5b5-c21c25665ec1",
    "8245b638-d7fe-41db-87e2-945d1eb26c88",
    "abccade1-f8bd-4574-803d-3d36c556d768",
    "5b135dcd-78f9-4d0c-a693-19930a97485d",
    "4504294c-b437-41da-a47b-b798985b8eba",
    "344ef48d-1de7-4788-981f-4dd113dfe8dd",
    "90fc7975-a349-412a-ade8-4795803c69b4",
    "099805fc-63c8-4ad0-91b1-e53f712a6fd3",
    "f41de604-a0a3-457e-ad70-4770b738b446",
    "531f68f9-987d-479f-8492-9fe71bb638f1",
    "0f0b54eb-6764-4e88-b311-b4d187cc6bbd",
    "f188bc45-f0c1-435a-aaa9-707ba5a8db5d",
    "893f2687-2b86-4e92-8ae3-25ec9c060b0c",
    "ea001a73-922d-461e-816b-f1dc75837bdc",
    "ff6a480a-3003-473a-b95a-3aa75c3fb106",
    "24fcba5b-6ae6-4f78-810c-40655fe529d1",
    "b05e695e-f079-41cb-82fe-4eeed2192143",
    "44e2f332-8deb-466d-a745-005aad8546dc",
    "bf263638-9947-4845-a93e-a12ff7aba8fc",
)

def fix_printer_clock(c):
    c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    if c.execute("SELECT 1 FROM meta WHERE key=?", (CLOCK_FIX_ID,)).fetchone():
        return
    with c:
        marks = ",".join("?" * len(CLOCK_FIX_JOBS))
        c.execute(f"UPDATE joblog SET clock_fix=?, at=datetime(at, ?) WHERE COALESCE(clock_fix,0)=0 AND id IN ({marks})",
                  (CLOCK_FIX_SECONDS, f"{CLOCK_FIX_SECONDS} seconds", *CLOCK_FIX_JOBS))
        c.execute("INSERT INTO meta VALUES(?, datetime('now','localtime'))", (CLOCK_FIX_ID,))
        c.execute("INSERT OR IGNORE INTO meta VALUES(?, datetime('now','localtime'))", (CLOCK_FIX_V2_ID,))

def fix_printer_clock_v2(c):
    """أول تصحيح كان 12 ساعة؛ الفرق الحقيقي 35692 ثانية، فبنعدّل اللي اتصحّح قبل كده."""
    if c.execute("SELECT 1 FROM meta WHERE key=?", (CLOCK_FIX_V2_ID,)).fetchone():
        return
    with c:
        c.execute("UPDATE joblog SET at=datetime(at, ?), clock_fix=? WHERE clock_fix=?",
                  (f"{43200 + CLOCK_FIX_SECONDS:+d} seconds", CLOCK_FIX_SECONDS, -43200))
        c.execute("INSERT INTO meta VALUES(?, datetime('now','localtime'))", (CLOCK_FIX_V2_ID,))

def db():
    c = sqlite3.connect(DB, timeout=30)
    c.execute("CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, at TEXT, user TEXT,"
              " job TEXT, doc TEXT, mono INT, color INT, sheets INT)")
    c.execute("CREATE TABLE IF NOT EXISTS marks(id TEXT PRIMARY KEY, label TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS joblog(id TEXT PRIMARY KEY, at TEXT, raw TEXT, job TEXT, user TEXT,"
              " status TEXT, kind TEXT, detail TEXT, tries INT DEFAULT 0, file_type TEXT, page_count INT, sheet_count INT)")
    columns = {row[1] for row in c.execute("PRAGMA table_info(joblog)")}
    migrate_details = "file_type" not in columns or "sheet_count" not in columns
    if "file_type" not in columns:
        c.execute("ALTER TABLE joblog ADD COLUMN file_type TEXT")
    if "page_count" not in columns:
        c.execute("ALTER TABLE joblog ADD COLUMN page_count INT")
    if "sheet_count" not in columns:
        c.execute("ALTER TABLE joblog ADD COLUMN sheet_count INT")
    if "scan_name" not in columns:
        c.execute("ALTER TABLE joblog ADD COLUMN scan_name TEXT")
    if "detail_v" not in columns:
        c.execute("ALTER TABLE joblog ADD COLUMN detail_v INT DEFAULT 0")
        c.execute("ALTER TABLE joblog ADD COLUMN refetch_tries INT DEFAULT 0")
    if "clock_fix" not in columns:
        c.execute("ALTER TABLE joblog ADD COLUMN clock_fix INT DEFAULT 0")
    fix_printer_clock(c)
    fix_printer_clock_v2(c)
    # كل ملف بيظهر في فولدر الاسكان بيتسجل هنا، ويفضل محفوظ حتى لو اتنقل أو اتمسح من الفولدر
    c.execute("CREATE TABLE IF NOT EXISTS scan_files(path TEXT PRIMARY KEY, folder TEXT, name TEXT, mtime TEXT,"
              " size INT, first_seen TEXT, gone_at TEXT, job_id TEXT)")
    if migrate_details:
        c.execute("UPDATE joblog SET detail=NULL,tries=0")
    return c

def save(rows):
    seen, new, c = Counter(), 0, db()
    with c:
        for r in rows:
            seen[r] += 1   # مهمتين متطابقتين في نفس الصفحة = مهمتين
            key = hashlib.sha256(repr((r, seen[r])).encode()).hexdigest()
            new += c.execute("INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,?,?,?,?)", (key, *r)).rowcount
    c.close()
    return new

def context():
    # الطابعة شهادتها self-signed: بنحفظها أول مرة ونتأكد منها بعد كده
    u = urlparse(BASE_URL)
    if not os.path.exists(CERT):
        with open(CERT, "w") as f:
            f.write(ssl.get_server_certificate((u.hostname, u.port or 443)))
    ctx = ssl.create_default_context(cafile=CERT)
    ctx.check_hostname = False
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx

class Form(HTMLParser):
    """بيطلع فورم تسجيل الدخول (اللي فيها خانة باسورد) بكل خاناتها."""
    def __init__(self):
        super().__init__()
        self.forms, self.form, self.select = [], None, None
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.form = {
                "action": a.get("action") or "",
                "data": {},
                "password": None,
                "selects": {},
                "select_disabled": {},
                "controls": [],
            }
            self.forms.append(self.form)
        elif self.form is None:
            return
        elif tag == "select":
            self.select = a.get("name")
            self.form["selects"][self.select] = []
            self.form["select_disabled"][self.select] = "disabled" in a
        elif tag == "option" and self.select:
            self.form["selects"][self.select].append((a.get("value", ""), "selected" in a))
        elif tag in ("input", "button") and a.get("name"):
            kind = (a.get("type") or "text").lower()
            if tag == "input":
                self.form["controls"].append({
                    "name": a["name"],
                    "type": kind,
                    "value": "" if kind == "password" else a.get("value") or "",
                    "checked": "checked" in a,
                    "disabled": "disabled" in a,
                })
            if kind == "password":
                self.form["password"] = a["name"]
            elif kind in ("submit", "button", "image"):
                if "cancel" not in a["name"].lower():
                    self.form["data"].setdefault(a["name"], a.get("value") or "")
            elif kind not in ("checkbox", "radio", "reset") or "checked" in a:
                self.form["data"][a["name"]] = a.get("value") or ""
    def handle_endtag(self, tag):
        if tag == "select": self.select = None
        elif tag == "form": self.form = None

def login_form(text):
    p = Form(); p.feed(text)
    return next((f for f in p.forms if f["password"]), None)

def color_setting_form(text):
    parser = Form()
    parser.feed(text)
    form = next(
        (f for f in parser.forms if any(
            c["name"] == "ColorAccessControlMode" and c["type"] == "radio"
            for c in f["controls"]
        )),
        None,
    )
    if not form:
        raise RuntimeError("ملقتش إعداد Main Color Setting في صفحة الطابعة")
    options = [
        c["value"] for c in form["controls"]
        if c["name"] == "ColorAccessControlMode" and c["type"] == "radio"
    ]
    if not options or any(value not in COLOR_SETTING_OPTIONS for value in options):
        raise RuntimeError("قيم Main Color Setting في الطابعة غير معروفة")
    selected = [
        c["value"] for c in form["controls"]
        if c["name"] == "ColorAccessControlMode" and c["type"] == "radio" and c["checked"]
    ]
    if len(selected) != 1:
        raise RuntimeError("الطابعة لم تحدد قيمة Main Color Setting الحالية")
    return form, selected[0]

def color_setting_post_data(form, value):
    if value not in COLOR_SETTING_OPTIONS:
        raise ValueError("اختيار Main Color Setting غير صالح")
    data = []
    for control in form["controls"]:
        name, kind = control["name"], control["type"]
        if not name or control["disabled"] or kind in ("submit", "button", "image", "reset", "file"):
            continue
        if kind == "radio":
            if name != "ColorAccessControlMode" and control["checked"]:
                data.append((name, control["value"]))
        elif kind == "checkbox":
            if control["checked"]:
                data.append((name, control["value"]))
        else:
            data.append((name, control["value"]))
    for name, options in form["selects"].items():
        if form["select_disabled"].get(name):
            continue
        selected = [option for option, is_selected in options if is_selected]
        if options:
            data.append((name, (selected or [options[0][0]])[0]))
    data.extend((
        ("ColorAccessControlMode", value),
        ("FormButtonSubmit", "Apply"),
    ))
    return data

def load_color_setting_form(opener):
    url = BASE_URL + COLOR_SETTINGS_PATH
    page_url, text = get(opener, url)
    if login_form(text):
        if not PASSWORD:
            raise PermissionError("سجّل الدخول إلى الطابعة من صفحة الدخول أولًا")
        sign_in(opener, page_url, text)
        page_url, text = get(opener, url)
    if login_form(text):
        raise PermissionError("انتهت جلسة الطابعة؛ أعد تسجيل الدخول")
    form, selected = color_setting_form(text)
    target = urljoin(page_url, form["action"] or COLOR_SETTINGS_PATH)
    if urlparse(target).netloc != urlparse(BASE_URL).netloc:
        raise RuntimeError("نموذج إعداد الألوان يرسل إلى عنوان غير الطابعة")
    return url, target, form, selected

def read_color_setting():
    return load_color_setting_form(new_printer_opener())[3]

def apply_color_setting(value):
    if value not in COLOR_SETTING_OPTIONS:
        raise ValueError("اختيار Main Color Setting غير صالح")
    opener = new_printer_opener()
    url, target, form, _current = load_color_setting_form(opener)
    _, response = get(opener, target, color_setting_post_data(form, value))
    if login_form(response):
        raise PermissionError("انتهت جلسة الطابعة أثناء التطبيق؛ سجّل الدخول وحاول مرة أخرى")
    _, refreshed = get(opener, url)
    if login_form(refreshed):
        raise PermissionError("انتهت جلسة الطابعة أثناء التطبيق؛ سجّل الدخول وحاول مرة أخرى")
    _, actual = color_setting_form(refreshed)
    if actual != value:
        raise RuntimeError("الطابعة لم تؤكد تطبيق الإعداد المطلوب")
    return actual

def get(opener, url, data=None):
    body = urlencode(data, doseq=True).encode() if data else None
    with opener.open(url, body, timeout=30) as res:
        return res.geturl(), res.read().decode("utf-8", "replace")

def dump(text, name="last_page.html"):
    text = re.sub(r'(?i)(name="CSRFToken"[^>]*value=")[^"]*', r"\1", text)
    text = re.sub(r'(CSRFToken\s*=\s*")[^"]*', r"\1", text)
    with open(os.path.join(BASE, name), "w", encoding="utf-8") as f:
        f.write(text)

LOGGED = {"ok": False}

def sign_in(opener, url, text):
    form = login_form(text)
    if not form:
        url, text = get(opener, urljoin(url, "/hp/device/SignIn/Index"))
        form = login_form(text)
    if not form:
        raise RuntimeError("ملقتش فورم تسجيل الدخول")
    target = urljoin(url, form["action"] or url)
    if urlparse(target).netloc != urlparse(BASE_URL or LOG_URL).netloc:
        raise RuntimeError("فورم الدخول بتبعت لعنوان غير الطابعة")
    data = dict(form["data"])
    for name, options in form["selects"].items():
        values = [v for v, _ in options]
        chosen = [v for v, sel in options if sel]
        admin = [v for v in values if "admin" in v.lower()]
        data[name] = (admin or chosen or values or [""])[0]
    data[form["password"]] = PASSWORD
    _, answer = get(opener, target, data)
    if login_form(answer):
        # محاولة واحدة بس، عشان الحساب ميتقفلش
        raise PermissionError("الطابعة رفضت الدخول، اتأكد من الباسورد وشغّل البرنامج تاني")
    LOGGED["ok"] = True

def fetch(opener, url, parser):
    """يجيب صفحة، ولو مطلوب تسجيل دخول يسجل مرة ويحاول تاني. بيرجع (الصفوف، نص الصفحة)."""
    try:
        page_url, text = get(opener, url)
    except urllib.error.HTTPError as e:
        # البرنتر بيرجّع 500 بدل صفحة الدخول لما الجلسة تكون منتهية
        if e.code != 500 or not PASSWORD:
            raise
        sign_in(opener, url, "")
        text = get(opener, url)[1]
        return parser(text), text
    rows = parser(text)
    if rows or not PASSWORD or not login_form(text):
        return rows, text
    sign_in(opener, page_url, text)
    text = get(opener, url)[1]
    return parser(text), text

def new_printer_opener():
    handlers = [urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())]
    if BASE_URL.startswith("https"):
        handlers.append(urllib.request.HTTPSHandler(context=context()))
    opener = urllib.request.build_opener(*handlers)
    opener.addheaders = [("User-Agent", "Mozilla/5.0 (TrackPrinter)"), ("Referer", JOBLOG_URL)]
    return opener

def authenticate_printer(password):
    global PASSWORD
    PASSWORD = password
    opener = new_printer_opener()
    page_url, text = get(opener, JOBLOG_URL)
    if login_form(text):
        sign_in(opener, page_url, text)
    elif parse_joblog(text):
        LOGGED["ok"] = True
        return opener, parse_joblog(text), text
    else:
        sign_in(opener, page_url, text)
    page_url, text = get(opener, JOBLOG_URL)
    if login_form(text):
        LOGGED["ok"] = False
        raise PermissionError("كلمة المرور غير صحيحة أو لم يكتمل تسجيل الدخول للطابعة")
    events = parse_joblog(text)
    if not events and not LOGGED["ok"]:
        raise RuntimeError("لم أستطع تأكيد تسجيل الدخول أو قراءة جدول Job Log من الطابعة")
    return opener, events, text

# ---------- Information > Job Log (الصفحة الأساسية في موقع HP)
MONTHS = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}
KINDS = ["طباعة", "نسخ", "سكان", "فاكس"]
KIND_BY_TICKET = {"PrintJobTicket": "طباعة", "SecurePrintJobTicket": "طباعة", "HttpJobTicket": "طباعة",
                  "CopyJobTicket": "نسخ", "FolderJobTicket": "سكان", "EmailJobTicket": "سكان",
                  "SharePointJobTicket": "سكان", "UsbJobTicket": "سكان",
                  "SendFaxJobTicket": "فاكس", "ReceiveFaxJobTicket": "فاكس", "ArchiveFaxJobTicket": "فاكس"}

def _clock(text):
    m = re.fullmatch(r"(\d{1,2}):(\d{2}):(\d{2}) ?([AaPp][Mm])", text)
    if not m:
        return None
    h, mi, sec, ap = int(m[1]), int(m[2]), int(m[3]), m[4].upper()
    if not (1 <= h <= 12 and mi < 60 and sec < 60):
        return None
    return h % 12 + (12 if ap == "PM" else 0), mi, sec

def parse_when(text, now=None):
    """بيرجع (وقت، فيه_تاريخ). الطابعة أحياناً تكتب الساعة بس من غير تاريخ."""
    now = now or datetime.now()
    text = " ".join(text.split())
    m = re.fullmatch(r"(\d{1,2}) (\w{3}),? (\d{4}) (.+)", text)
    if m and m[2].capitalize() in MONTHS and _clock(m[4]):
        h, mi, sec = _clock(m[4])
        try:
            return datetime(int(m[3]), MONTHS[m[2].capitalize()], int(m[1]), h, mi, sec), True
        except ValueError:
            return None, False
    if _clock(text):
        h, mi, sec = _clock(text)
        base = now.replace(hour=h, minute=mi, second=sec, microsecond=0)
        return min((base + timedelta(days=d) for d in (-1, 0, 1)), key=lambda c: abs(c - now)), False
    try:
        return datetime.strptime(text, DATE), True
    except ValueError:
        return None, False

class JobLog(HTMLParser):
    """بيقرا جدول JobLogTable: كل صف class=...JobTicket وخلاياه JobLogName_/User_/Status_/Date_."""
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.key, self.cell = [], None, None, []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "tr" and "JobTicket" in (a.get("class") or ""):
            ticket = next(c for c in a["class"].split() if c.endswith("JobTicket"))
            self.row = {"ticket": ticket, "guid": ""}
        elif self.row is not None:
            if tag == "input" and a.get("type") == "radio":
                self.row["guid"] = a.get("value") or ""
            elif tag == "td":
                m = re.match(r"(JobLog(?:Name|User|Status|Date))_", a.get("id") or "")
                self.key, self.cell = (m[1] if m else None), []
    def handle_data(self, data):
        if self.key:
            self.cell.append(data)
    def handle_endtag(self, tag):
        if tag == "td" and self.key and self.row is not None:
            self.row[self.key] = " ".join("".join(self.cell).split())
            self.key = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row); self.row = None

def parse_joblog(text, now=None):
    p = JobLog(); p.feed(text); out = []
    for r in p.rows:
        raw, name, user = r.get("JobLogDate", ""), r.get("JobLogName", ""), r.get("JobLogUser", "")
        when, dated = parse_when(raw, now)
        if not when or not name:
            continue
        ident = r["guid"] or hashlib.sha256(f"{raw}|{name}|{user}".encode()).hexdigest()
        out.append({"id": ident, "at": when.isoformat(" "), "raw": raw, "dated": dated, "job": name, "user": user,
                    "status": r.get("JobLogStatus", ""), "kind": KIND_BY_TICKET.get(r["ticket"], "أخرى")})
    return out

def save_joblog(events):
    new, c = 0, db()
    with c:
        for e in events:
            cur = c.execute("INSERT OR IGNORE INTO joblog(id,at,raw,job,user,status,kind) VALUES(?,?,?,?,?,?,?)",
                            (e["id"], e["at"], e["raw"], e["job"], e["user"], e["status"], e["kind"]))
            new += cur.rowcount
            if not cur.rowcount:
                c.execute("UPDATE joblog SET status=? WHERE id=?", (e["status"], e["id"]))
                if e["dated"]:   # لو الطابعة كتبت التاريخ بعد كده نصلّح الوقت
                    c.execute("UPDATE joblog SET at=datetime(?, COALESCE(clock_fix,0)||' seconds'), raw=? WHERE id=?",
                              (e["at"], e["raw"], e["id"]))
    c.close()
    return new

def visible_lines(text):
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", "\n", text)
    return [l for l in (" ".join(html.unescape(x).split()) for x in text.split("\n")) if l]

def form_action(page_text, fallback):
    for m in re.finditer(r'<form[^>]*action="([^"]*)"', page_text):
        target = html.unescape(m.group(1))
        if "JobLog" in target:
            return target
    return fallback

DETAIL_LABELS = {
    "original size": "مقاس الورق",
    "paper size": "مقاس الورق",
    "original sides": "الطباعة على الوجه",
    "destination": "الوجهة",
    "color black": "اللون",
    "color/black": "اللون",
    "resolution": "الدقة",
    "started": "بدأت",
    "completed": "اكتملت",
    "نوع الملف": "نوع الملف",
    "مقاس الورق": "مقاس الورق",
    "الدقة": "الدقة",
}
DETAIL_VERSION = 2
FILE_NAME_LABELS = {"file name", "filename", "document name", "scan file name", "اسم الملف"}
PAGE_COUNT_LABELS = {
    "pages", "total pages", "page count", "pages printed", "number of pages", "total pages", "عدد الصفحات",
    "images", "image count", "number of images", "scanned images", "scanned pages", "pages scanned",
    "originals", "number of originals", "total images", "impressions", "total impressions",
}
SHEET_COUNT_LABELS = {
    "sheets", "sheet count", "sheets printed", "number of sheets", "total sheets",
    "عدد الورق", "عدد الأوراق",
}

class DetailRows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

def parse_job_details(text):
    parser = DetailRows()
    parser.feed(text)
    fields, file_type, page_count, sheet_count, file_name = [], "", None, None, ""
    for row in parser.rows:
        if len(row) < 2:
            continue
        for index in range(0, len(row) - 1, 2):
            label = " ".join(row[index].strip().rstrip(":").lower().split())
            value = row[index + 1].strip()
            if not label or not value:
                continue
            normalized = re.sub(r"\s+", " ", label.replace("/", " ")).strip()
            if label in FILE_NAME_LABELS:
                file_name = value
                fields.append(f"اسم الملف: {value}")
            elif label in ("file type", "نوع الملف"):
                file_type = value
                fields.append(f"نوع الملف: {value}")
            elif normalized in PAGE_COUNT_LABELS or label in PAGE_COUNT_LABELS:
                match = re.search(r"\b\d+\b", value)
                if match:
                    page_count = int(match.group())
                    fields.append(f"عدد الصفحات: {page_count}")
            elif normalized in SHEET_COUNT_LABELS or label in SHEET_COUNT_LABELS:
                match = re.search(r"\b\d+\b", value)
                if match:
                    sheet_count = int(match.group())
                    fields.append(f"عدد الورق: {sheet_count}")
            elif label in DETAIL_LABELS:
                fields.append(f"{DETAIL_LABELS[label]}: {value}")
    return {
        "detail": " · ".join(fields)[:600],
        "file_type": file_type[:80],
        "page_count": page_count,
        "sheet_count": sheet_count,
        "file_name": file_name[:300],
    }

DUMPED_DETAILS = set()

def job_details(opener, page_text, guid):
    query = urlencode({
        "id": guid,
        "StepBackController": "JobLogReport",
        "StepBackAction": "Edit",
        "StepBackAnchor": "JobLogReportViewSectionId",
        "jsAnchor": "JobLogReportViewSectionId",
    })
    detail_url = f"{BASE_URL}/hp/device/JobLogReportDetails/Index?{query}"
    _, answer = get(opener, detail_url)
    details = parse_job_details(answer)
    job_type = re.search(r"Job Type:?\s*</t[dh]>\s*<t[dh][^>]*>\s*([^<]+)", answer)
    kind = re.sub(r"\W+", "_", job_type.group(1).strip().lower()) if job_type else "other"
    if details["detail"] and kind not in DUMPED_DETAILS:
        DUMPED_DETAILS.add(kind)
        dump(answer, f"last_detail_{kind}.html")   # نسخة من صفحة التفاصيل لكل نوع عملية
    if details["detail"]:
        return details

    token = re.search(r'CSRFToken\s*=\s*"([^"]*)"', page_text)
    data = {"CSRFToken": token.group(1) if token else "", "FilterList": "cJSFilterAll",
            "JobLogRadioButton": guid, "ViewDetailsButton": "View Details", "IsJSEnabled": "false"}
    _, answer = get(opener, urljoin(JOBLOG_URL, form_action(page_text, "/hp/device/JobLogReport/Save")), data)
    return parse_job_details(answer)

def add_details(opener, page_text):
    c = db()
    pending = c.execute(
        "SELECT id FROM joblog WHERE ((detail IS NULL OR file_type IS NULL OR file_type='') AND tries<3) "
        "OR (COALESCE(detail_v,0)<? AND COALESCE(refetch_tries,0)<2) ORDER BY at DESC LIMIT 5", (DETAIL_VERSION,)
    ).fetchall()
    c.close()
    for (jid,) in pending:
        try:
            details = job_details(opener, page_text, jid)
        except Exception:
            details = None
        c = db()
        with c:
            if details is None or not details["detail"]:
                # الطابعة ممكن تكون مسحت العملية: منمسحش التفاصيل القديمة
                c.execute("UPDATE joblog SET tries=tries+(detail IS NULL), refetch_tries=COALESCE(refetch_tries,0)+1 WHERE id=?", (jid,))
            else:
                c.execute(
                    "UPDATE joblog SET detail=?,file_type=?,page_count=?,sheet_count=?,tries=tries+?,detail_v=" + str(DETAIL_VERSION) + ","
                    "scan_name=COALESCE(NULLIF(?,''),scan_name) WHERE id=?",
                    (details["detail"], details["file_type"], details["page_count"], details["sheet_count"],
                     int(not details["file_type"]), details.get("file_name", ""), jid),
                )
        c.close()

# ---------- أسماء ملفات الاسكان ----------
# سجل الطابعة بيكتب اسم الـ Quick Set (مثلاً "Scan Folder") مش اسم الملف.
# الملف نفسه بيتحفظ في فولدر الشبكة المكتوب في "الوجهة"، فبنقرا الفولدر ده
# ونربط كل ملف بعملية الاسكان اللي وقت انتهائها أقرب لوقت تعديل الملف.
SCAN_SLACK = int(os.environ.get("TRACKPRINTER_SCAN_SLACK", "30"))   # ثواني سماحية فرق الساعة
SCAN_DIRS = [d.strip() for d in os.environ.get("TRACKPRINTER_SCAN_DIR", "").split(";") if d.strip()]
DETAIL_TIME = "%d %b, %Y %I:%M:%S %p"

def detail_times(detail):
    out = {}
    for key in ("بدأت", "اكتملت"):
        m = re.search(key + r": ([^·]+?)(?: ·|$)", detail or "")
        if m:
            try:
                out[key] = datetime.strptime(m.group(1).strip(), DETAIL_TIME)
            except ValueError:
                pass
    return out.get("بدأت"), out.get("اكتملت")

def detail_destination(detail):
    m = re.search(r"الوجهة: (\\\\[^·]+?)(?: \([^)]*\))?(?: ·|$)", detail or "")
    return m.group(1).strip() if m else ""

SCAN_EVERY = float(os.environ.get("TRACKPRINTER_SCAN_EVERY", "2"))
SCAN_FOLDERS = dict.fromkeys(SCAN_DIRS)   # الفولدرات المعروفة (من الإعداد أو من "الوجهة" في تفاصيل الاسكان)
SCAN_THREAD = None
SCAN_STATUS = ""

def current_status():
    return f"{status} · {SCAN_STATUS}" if SCAN_STATUS else status

def known_scan_folders():
    if not SCAN_DIRS:
        c = db()
        for (detail,) in c.execute("SELECT detail FROM joblog WHERE kind='سكان' AND detail LIKE '%الوجهة: \\\\%' "
                                   "ORDER BY at DESC LIMIT 50"):
            dest = detail_destination(detail)
            if dest:
                SCAN_FOLDERS.setdefault(dest, None)
        c.close()
    return list(SCAN_FOLDERS)

def record_scan_folders(days=3):
    """يسجل ملفات فولدر الاسكان في scan_files ويعلّم اللي اختفى (اتنقل/اتمسح). بيرجع عدد الملفات الجديدة."""
    global SCAN_STATUS
    now = datetime.now()
    since = (now - timedelta(days=days)).timestamp()
    new, notes = 0, []
    folders = known_scan_folders()
    if not folders:
        SCAN_STATUS = "فولدر الاسكان: لسه مش معروف (مستني أول اسكان)"
    for folder in folders:
        present = {}
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    try:
                        if entry.is_file():
                            st = entry.stat()
                            present[os.path.join(folder, entry.name)] = (entry.name, st)
                    except OSError:
                        continue
        except OSError as e:
            # الفولدر مش متاح دلوقتي: منعلّمش حاجة إنها اتمسحت، بس نبيّن السبب
            reason = "مفيش صلاحية" if isinstance(e, PermissionError) else (
                "الفولدر مش موجود أو السيرفر مش متاح" if isinstance(e, FileNotFoundError) else (e.strerror or str(e)))
            notes.append(f"تعذر فتح فولدر الاسكان {folder}: {reason}")
            continue
        notes.append(f"فولدر الاسكان متاح ({len(present)} ملف)")
        c = db()
        with c:
            for path, (name, st) in present.items():
                if st.st_mtime < since:
                    continue   # ملفات قديمة: بنعرف إنها موجودة بس منسجلهاش
                mtime = datetime.fromtimestamp(st.st_mtime).isoformat(" ", "seconds")
                cur = c.execute("INSERT OR IGNORE INTO scan_files(path,folder,name,mtime,size,first_seen) VALUES(?,?,?,?,?,?)",
                                (path, folder, name, mtime, st.st_size, now.isoformat(" ", "seconds")))
                new += cur.rowcount
                if not cur.rowcount:
                    c.execute("UPDATE scan_files SET gone_at=NULL,size=? WHERE path=? AND gone_at IS NOT NULL",
                              (st.st_size, path))
            gone = [p for (p,) in c.execute("SELECT path FROM scan_files WHERE folder=? AND gone_at IS NULL", (folder,))
                    if p not in present]
            c.executemany("UPDATE scan_files SET gone_at=? WHERE path=?",
                          [(now.isoformat(" ", "seconds"), p) for p in gone])
        c.close()
    if notes:
        if SCAN_STATUS != " · ".join(notes) and any("تعذر" in n for n in notes):
            print(" · ".join(notes), flush=True)
        SCAN_STATUS = " · ".join(notes)
    return new

def match_scan_files(now=None, days=3):
    """يملا scan_name لعمليات الاسكان من الملفات المسجلة في scan_files. بيرجع عدد العمليات اللي اتسمّت."""
    record_scan_folders(days)
    now = now or datetime.now()
    since = now - timedelta(days=days)
    c = db()
    jobs = c.execute("SELECT id,detail,COALESCE(clock_fix,0) FROM joblog WHERE kind='سكان' AND detail IS NOT NULL AND scan_name IS NULL "
                     "AND status LIKE 'Success%' AND at>=?", (since.isoformat(" "),)).fetchall()
    files = c.execute("SELECT path,name,mtime FROM scan_files WHERE job_id IS NULL AND mtime>=?",
                      ((since - timedelta(seconds=SCAN_SLACK)).isoformat(" "),)).fetchall()
    c.close()
    windows = []
    for jid, detail, fix in jobs:
        started, completed = detail_times(detail)
        if completed:
            shift = timedelta(seconds=fix)
            windows.append((jid, (started or completed) + shift, completed + shift))
    if not windows or not files:
        return 0
    slack = timedelta(seconds=SCAN_SLACK)
    found = {}
    for path, name, mtime in files:
        mtime = datetime.fromisoformat(mtime)
        best = None
        for jid, started, completed in windows:
            if started - slack <= mtime <= completed + slack:
                gap = abs((mtime - completed).total_seconds())
                if best is None or gap < best[0]:
                    best = (gap, jid)
        if best:
            found.setdefault(best[1], []).append((mtime, name, path))
    c = db()
    with c:
        for jid, items in found.items():
            items.sort()
            c.execute("UPDATE joblog SET scan_name=? WHERE id=? AND scan_name IS NULL",
                      (" ، ".join(n for _, n, _ in items)[:500], jid))
            c.executemany("UPDATE scan_files SET job_id=? WHERE path=?", [(jid, p) for _, _, p in items])
    c.close()
    return len(found)

def watch_scan_folders():
    while True:
        try:
            if record_scan_folders():
                match_scan_files()
        except Exception as e:
            print(f"تعذر قراءة فولدر الاسكان: {e}", flush=True)
        time.sleep(SCAN_EVERY)

def start_scan_watch():
    global SCAN_THREAD
    if SCAN_THREAD is None or not SCAN_THREAD.is_alive():
        SCAN_THREAD = threading.Thread(target=watch_scan_folders, daemon=True)
        SCAN_THREAD.start()

def data_stamp():
    c = db()
    row = (c.execute("SELECT count(*),max(at),count(scan_name),count(detail) FROM joblog").fetchone(),
           c.execute("SELECT group_concat(id||':'||COALESCE(label,''),',') FROM marks").fetchone(),
           c.execute("SELECT group_concat(status,',') FROM (SELECT status FROM joblog ORDER BY at DESC LIMIT 5)").fetchone(),
           c.execute("SELECT count(*) FROM jobs").fetchone(),
           c.execute("SELECT count(*),count(gone_at),count(job_id) FROM scan_files").fetchone())
    c.close()
    return hashlib.sha1(repr(row).encode()).hexdigest()[:16]

COLOR_RETRY_AT = [0.0, ""]   # تقرير Color Usage لو وقع منضربهوش كل 5 ثواني
COLOR_DISCOVERY = {"done": False}
COLOR_PAGES = ("/hp/device/RestrictColor/Edit", COLOR_SETTINGS_PATH, "/hp/device/RestrictColor/Edit?jsAnchor=RestrictColorUsageJobLogViewSectionId")

def color_usage_view_button(text):
    """زرار View في قسم Color Usage Job Log (input أو button)."""
    for m in re.finditer(r"<(input|button)\b([^>]*)>(.*?)(?:</button>|(?=<))", text, re.I | re.S):
        attrs = dict(re.findall(r'([\w-]+)\s*=\s*"([^"]*)"', m.group(2)))
        name = attrs.get("name", "")
        label = (attrs.get("value") or re.sub(r"<[^>]+>", "", m.group(3) or "")).strip()
        kind = attrs.get("type", "submit" if m.group(1).lower() == "button" else "text").lower()
        if name and kind in ("submit", "button") and (label.lower() == "view" or "joblog" in name.lower() or "usage" in name.lower()):
            return html.unescape(name), html.unescape(attrs.get("value") or label)
    return None

def press_color_usage_view(opener, page_url, text):
    """بيضغط View: بيبعت الفورم بنفس الإعداد الحالي (من غير Apply) والبرنتر بيحوّل لصفحة التقرير."""
    button = color_usage_view_button(text)
    if not button:
        return None
    try:
        form, selected = color_setting_form(text)
    except RuntimeError:
        return None
    data = [kv for kv in color_setting_post_data(form, selected) if kv[0] != "FormButtonSubmit"]
    data.append(button)
    target = urljoin(page_url, form["action"] or page_url)
    if urlparse(target).netloc != urlparse(BASE_URL).netloc:
        return None
    report_url, report = get(opener, target, data)
    if parse(report):
        dump(report, "last_colorusage.html")
        return report_url
    dump(report, "last_colorusage_attempt.html")
    return None

def discover_color_usage_url(opener):
    """رابط Color Usage الثابت بيختلف حسب نسخة الـ firmware. بندوّر عليه في صفحات Restrict Color نفسها."""
    found = []
    for path in COLOR_PAGES:
        try:
            page_url, text = get(opener, BASE_URL + path)
        except urllib.error.HTTPError:
            continue
        if login_form(text):
            sign_in(opener, page_url, text)
            page_url, text = get(opener, BASE_URL + path)
        dump(text, "last_restrictcolor.html")
        if parse(text):                      # الجدول نفسه موجود في الصفحة
            return BASE_URL + path
        viewed = press_color_usage_view(opener, page_url, text)
        if viewed:
            return viewed
        for m in re.finditer(r'(?:href|action|data-url|data-href|onclick)\s*=\s*"([^"]*(?:ReportsAndTests|ColorUsage|UsageJobLog)[^"]*)"', text, re.I):
            raw = html.unescape(m.group(1))
            link = re.search(r"(/hp/device/[^'\"\s)]+)", raw)
            url = urljoin(page_url, link.group(1) if link else raw)
            if urlparse(url).netloc == urlparse(BASE_URL).netloc and url not in found:
                found.append(url)
    for url in found:
        try:
            _, text = get(opener, url)
        except urllib.error.HTTPError:
            continue
        if parse(text):
            dump(text, "last_colorusage.html")
            return url
    return None

def poll():
    global status, JOBLOG_URL, LOG_URL
    opener, last = None, ""
    while True:
        try:
            if POLL_WAKE.is_set():
                POLL_WAKE.clear()
                opener = SHARED_OPENER
            if opener is None:
                LOGGED["ok"] = False
                handlers = [urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())]
                if (BASE_URL or LOG_URL).startswith("https"):
                    handlers.append(urllib.request.HTTPSHandler(context=context()))
                opener = urllib.request.build_opener(*handlers)
                opener.addheaders = [("User-Agent", "Mozilla/5.0 (TrackPrinter)"), ("Referer", JOBLOG_URL or LOG_URL)]
            new_events = new_jobs = color_rows = 0
            events = []
            if JOBLOG_URL:
                events, text, failure = [], "", None
                for url in dict.fromkeys(u for u in (JOBLOG_URL, JOBLOG_ALT) if u):
                    try:
                        events, text = fetch(opener, url, parse_joblog)
                    except urllib.error.HTTPError as e:
                        if e.code in (401, 403):
                            raise
                        failure = e
                        continue
                    if events:
                        JOBLOG_URL = url
                    failure = None
                    break
                if failure:
                    raise failure
                new_events = save_joblog(events)
                if events and not os.path.exists(os.path.join(BASE, "last_joblog.html")):
                    dump(text, "last_joblog.html")
                if events:
                    add_details(opener, text)
                try:
                    named = match_scan_files()
                except Exception as e:
                    named = 0
                    print(f"تعذر قراءة فولدر الاسكان: {e}", flush=True)
                new_events += named
            color_error = ""
            if LOG_URL and time.time() < COLOR_RETRY_AT[0]:
                color_error = COLOR_RETRY_AT[1]
            elif LOG_URL:
                try:
                    rows, _ = fetch(opener, LOG_URL, parse)
                    color_rows = len(rows)
                    new_jobs = save(rows)
                except urllib.error.HTTPError as e:
                    if e.code in (401, 403):
                        raise
                    color_error = f"HTTP {e.code}"
                except (OSError, urllib.error.URLError) as e:
                    color_error = str(getattr(e, "reason", e))
                if color_error and not COLOR_DISCOVERY["done"]:
                    COLOR_DISCOVERY["done"] = True
                    try:
                        better = discover_color_usage_url(opener)
                    except Exception as e:
                        better = None
                        print(f"البحث عن رابط Color Usage فشل: {e}", flush=True)
                    if better and better != LOG_URL:
                        print(f"لقيت رابط Color Usage: {urlparse(better).path}", flush=True)
                        LOG_URL = better
                        try:
                            rows, _ = fetch(opener, LOG_URL, parse)
                            color_rows, new_jobs, color_error = len(rows), save(rows), ""
                        except Exception as e:
                            color_error = str(getattr(e, "code", "") or e)
                    elif color_error:
                        print(f"ملقتش رابط Color Usage شغال؛ الصفحة اتحفظت في last_restrictcolor.html", flush=True)
                if color_error:
                    COLOR_RETRY_AT[:] = [time.time() + 600, color_error]
            now = datetime.now().strftime("%H:%M:%S")
            if JOBLOG_URL and not events:
                msg = "لم تظهر صفوف Job Log؛ تحقق من الرابط أو صلاحية الدخول"
            else:
                msg = f"{new_events} عملية جديدة في Job Log"
            if LOG_URL and color_error:
                msg += f" · تقرير Color Usage مش متاح ({color_error}) — ده مش مأثر على Job Log"
            elif LOG_URL:
                msg += f" · {color_rows} سجل من Color Usage ({new_jobs} جديد)"
            status = f"آخر سحب {now}: {msg}"
            new = new_events + new_jobs
        except PermissionError as e:
            status = str(e)
            print(status, flush=True)
            return
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                status = "الطابعة رفضت الدخول؛ راجع كلمة المرور ثم أعد الاتصال من الصفحة"
                print(status, flush=True)
                return
            page_name = urlparse(getattr(e, "filename", "") or "").path or "الطابعة"
            status, opener, new = f"فشل السحب: HTTP {e.code} من {page_name}", None, 0
        except Exception as e:
            status, opener, new = f"فشل السحب: {e}", None, 0
        line = status.split(": ", 1)[-1]
        if new or line != last:
            print(status, flush=True)
        last = line
        if POLL_WAKE.wait(EVERY):
            POLL_WAKE.clear()
            opener = SHARED_OPENER

def start_polling():
    global POLL_THREAD
    with POLL_LOCK:
        if POLL_THREAD is None or not POLL_THREAD.is_alive():
            POLL_THREAD = threading.Thread(target=poll, daemon=True)
            POLL_THREAD.start()
    start_scan_watch()

def connect_printer(printer_ip, password):
    global PASSWORD, status, JOBLOG_URL, BASE_URL, LOG_URL, JOBLOG_ALT
    if not password:
        raise ValueError("اكتب كلمة مرور الطابعة")
    BASE_URL = normalize_printer_ip(printer_ip)
    JOBLOG_URL = BASE_URL + DEFAULT_JOBLOG_PATH
    LOG_URL = BASE_URL + DEFAULT_COLOR_USAGE_PATH
    JOBLOG_ALT = BASE_URL + "/hp/device/JobLogReport/Index"
    LOGGED["ok"] = False
    global SHARED_OPENER
    try:
        SHARED_OPENER, events, _text = authenticate_printer(password)
    except (PermissionError, RuntimeError, OSError, urllib.error.URLError):
        PASSWORD = ""
        raise
    count = save_joblog(events)
    status = f"تم الاتصال بالطابعة — تم جلب {len(events)} عملية ({count} جديدة)"
    POLL_WAKE.set()
    start_polling()

# ---------- تذكّر كلمة مرور الطابعة (عشان البرنامج يشتغل لوحده بعد إعادة تشغيل الجهاز)
# الباسورد بيتحفظ متشفّر بـ Windows DPAPI على مستوى الجهاز: ميتفكّش على أي جهاز تاني،
# والملف جوه فولدر التسطيب اللي صلاحياته لـ SYSTEM والأدمن بس.
SECRET_FILE = os.path.join(BASE, "printer_secret.json")
REMEMBERED = {"on": False}

def _dpapi(data, protect):
    import ctypes
    from ctypes import wintypes
    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]
    buf = ctypes.create_string_buffer(data, len(data))
    src, out = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), BLOB()
    flags = 0x1 | 0x4   # UI_FORBIDDEN | LOCAL_MACHINE (SYSTEM والمستخدم الاتنين يقدروا يفكّوه على الجهاز ده)
    crypt = ctypes.windll.crypt32
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    if protect:
        ok = fn(ctypes.byref(src), "TrackPrinter", None, None, None, flags, ctypes.byref(out))
    else:
        ok = fn(ctypes.byref(src), None, None, None, None, flags, ctypes.byref(out))
    if not ok:
        raise OSError("DPAPI فشل")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)

def remember_password(printer_ip, password):
    import base64, json
    blob = base64.b64encode(_dpapi(password.encode("utf-8"), True)).decode()
    tmp = SECRET_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"printer_ip": printer_ip, "password": blob}, f)
    os.replace(tmp, SECRET_FILE)
    REMEMBERED["on"] = True

def forget_password():
    REMEMBERED["on"] = False
    try:
        os.remove(SECRET_FILE)
    except OSError:
        pass

def load_remembered():
    import base64, json
    with open(SECRET_FILE, encoding="utf-8") as f:
        d = json.load(f)
    return d["printer_ip"], _dpapi(base64.b64decode(d["password"]), False).decode("utf-8")

def auto_connect():
    """مع تشغيل الجهاز: يدخل للطابعة بالباسورد المحفوظ، ويعيد المحاولة لحد ما الطابعة/الشبكة تبقى جاهزة."""
    global status
    if not os.path.exists(SECRET_FILE):
        return
    try:
        printer_ip, password = load_remembered()
    except Exception as e:
        status = f"تعذر قراءة كلمة المرور المحفوظة ({e})؛ سجّل الدخول من الصفحة"
        return
    REMEMBERED["on"] = True
    wait = 10
    while REMEMBERED["on"] and not PASSWORD:
        try:
            connect_printer(printer_ip, password)
            print(status, flush=True)
            return
        except PermissionError as e:
            status = f"كلمة المرور المحفوظة مرفوضة من الطابعة؛ سجّل الدخول من الصفحة ({e})"
            forget_password()
            print(status, flush=True)
            return
        except Exception as e:
            status = f"مستني الطابعة تبقى متاحة… هحاول تاني بعد {wait} ثانية ({e})"
            print(status, flush=True)
            time.sleep(wait)
            wait = min(wait * 2, 120)

def people():
    """people.txt: DELTON-3$ = اسم الموظف. بيربط اسم جهاز الطباعة بالشخص."""
    path = os.path.join(BASE, "people.txt")
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write("# اسم الجهاز (زي ما بيظهر في سجل الطابعة) = اسم الموظف\n# DELTON-3$ = أحمد محمد\n# DELTON-4$ = سارة علي\n")
    out = {}
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                if key.strip() and value.strip():
                    out[key.strip().lower()] = value.strip()
    return out

def display_user(raw, names=None):
    names = people() if names is None else names
    short = raw.rsplit("\\", 1)[-1]
    name = names.get(raw.lower()) or names.get(short.lower())
    return f"{name} ({short})" if name else raw

FILE_TYPES = {"pdf": "PDF", "excel": "Excel", "word": "Word", "other": "أخرى", "unknown": "غير محدد"}
FILE_EXTENSIONS = {
    "pdf": {"pdf"},
    "excel": {"xls", "xlsx", "xlsm", "xlsb", "csv", "ods"},
    "word": {"doc", "docx", "docm", "odt", "rtf"},
}

def file_type(filename, printer_type=""):
    detected = (printer_type or "").lower()
    if "pdf" in detected or "portable document" in detected:
        return "pdf"
    if "excel" in detected or "spreadsheet" in detected or re.search(r"\bxls[xmb]?\b", detected):
        return "excel"
    if "word" in detected or re.search(r"\bdoc[xm]?\b", detected):
        return "word"
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    for kind, extensions in FILE_EXTENSIONS.items():
        if extension in extensions:
            return kind
    return "other" if detected or extension else "unknown"

def file_type_label(filename, printer_type=""):
    return (printer_type or "").strip() or FILE_TYPES[file_type(filename)]

def document_from_detail(detail):
    extensions = "|".join(sorted(set().union(*FILE_EXTENSIONS.values())))
    match = re.search(rf"([^\s·|,;<>\"']+\.(?:{extensions}))\b", detail or "", re.IGNORECASE)
    return match.group(1) if match else ""

def display_time(value):
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return esc(value)
    return (f'<span class="time-date">{dt.strftime("%d/%m/%Y")}</span>'
            f'<strong class="time-clock" dir="ltr">{dt.strftime("%I:%M:%S %p")}</strong>')

def query_events(q="", date_from="", date_to="", selected_file_type=""):
    kind = q if q in KINDS else ""
    conditions, params = [], []
    if kind:
        conditions.append("e.kind=?"); params.append(kind)
    if date_from:
        conditions.append("substr(e.at,1,10) >= ?"); params.append(date_from)
    if date_to:
        conditions.append("substr(e.at,1,10) <= ?"); params.append(date_to)
    sql = ("SELECT e.at,e.user,e.job,e.status,e.kind,e.detail,COALESCE(j.doc,e.scan_name),COALESCE(j.mono,0),COALESCE(j.color,0),"
           "COALESCE(e.sheet_count,j.sheets),COALESCE((SELECT label FROM marks WHERE id=e.id),m.label),"
           "j.id,e.id,e.file_type,e.page_count,e.sheet_count,COALESCE(e.clock_fix,0) FROM joblog e"
           " LEFT JOIN jobs j ON j.job=e.job AND abs(strftime('%s',j.at)-strftime('%s',e.at))<900"
           " LEFT JOIN marks m ON m.id=j.id")
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    c = db()
    rows = c.execute(sql + " GROUP BY e.id ORDER BY e.at DESC", params).fetchall()
    c.close()
    work, personal, names = words("work.txt"), words("personal.txt"), people()
    c = db()
    scan_state = {}
    for jid, name, gone, folder in c.execute("SELECT job_id,name,gone_at,folder FROM scan_files WHERE job_id IS NOT NULL"):
        scan_state.setdefault(jid, []).append((name, gone, folder))
    c.close()
    out = []
    for r in rows:
        label = r[10] or (classify(r[6], work, personal) if r[6] else LABELS[2])
        detail = r[5]
        if r[16]:
            note = f"الوقت اتصحّح {abs(r[16]) // 3600} ساعة و{abs(r[16]) % 3600 // 60} دقيقة (ساعة البرنتر كانت غلط وقتها)"
            detail = f"{detail} · {note}" if detail else note
        for name, gone, folder in scan_state.get(r[12], []):
            note = (f"الملف {name}: اتنقل أو اتمسح من الفولدر ({gone})" if gone
                    else f"الملف {name}: موجود في {folder}")
            detail = f"{detail} · {note}" if detail else note
        out.append((*r[:5], detail, *r[6:10], label, r[11], r[12], r[13], r[14], r[15]))
    if q in LABELS:
        out = [r for r in out if r[10] == q]
    if q and not kind and q not in LABELS:
        needle = q.lower()
        out = [r for r in out if needle in " ".join(str(x) for x in (r[0], r[1], display_user(r[1], names), r[2], r[5] or "", r[6] or "")).lower()]
    if selected_file_type in FILE_TYPES:
        out = [r for r in out if file_type(r[6] or document_from_detail(r[5]), r[13]) == selected_file_type]
    return out

def query(q, date_from="", date_to="", selected_file_type=""):
    conditions, params = [], []
    if q and q not in LABELS:
        like = f"%{q}%"
        conditions.append("(user LIKE ? OR doc LIKE ? OR at LIKE ?)")
        params.extend((like,) * 3)
    if date_from:
        conditions.append("substr(at,1,10) >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("substr(at,1,10) <= ?")
        params.append(date_to)
    sql = ("SELECT at,user,job,doc,mono,color,sheets,label,jobs.id FROM jobs"
           " LEFT JOIN marks ON marks.id=jobs.id")
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    c = db()
    rows = c.execute(sql + " ORDER BY at DESC", params).fetchall()
    c.close()
    work, personal = words("work.txt"), words("personal.txt")
    out = [(*r[:7], r[7] or classify(r[3], work, personal), r[8]) for r in rows]
    if q in LABELS:
        out = [r for r in out if r[7] == q]
    if selected_file_type in FILE_TYPES:
        out = [r for r in out if r[3] and file_type(r[3]) == selected_file_type]
    return out

def mark(job_id, label):
    c = db()
    with c:
        c.execute("INSERT OR REPLACE INTO marks VALUES(?,?)", (job_id, label))
    c.close()

HEAD = ["الوقت", "المستخدم", "المهمة", "الملف", "أبيض", "ألوان", "ورق", "التصنيف"]

def table(head, rows):
    cells = lambda r, t: "".join(f"<{t}>{html.escape(str(v))}</{t}>" for v in r)
    return "<table><tr>" + cells(head, "th") + "</tr>" + "".join(f"<tr>{cells(r, 'td')}</tr>" for r in rows) + "</table>"

CSS = """
*{box-sizing:border-box}html{scroll-behavior:smooth}body{margin:0;font-family:'Segoe UI',Cairo,'Noto Sans Arabic',sans-serif;background:radial-gradient(ellipse at 92% 0%,#dfe8fb 0,transparent 34%),radial-gradient(ellipse at 0% 40%,#f8f2e3 0,transparent 30%),#eef2f7;color:#182139}
header{position:sticky;top:0;z-index:10;background:linear-gradient(120deg,#101934,#314986);color:#fff;padding:7px 20px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;border-bottom:2px solid #d5ad56;box-shadow:0 3px 12px #10193420;animation:header-enter .45s ease-out both}
.brand{display:flex;align-items:center;gap:10px}.brand img{width:144px;height:48px;object-fit:contain;filter:drop-shadow(0 0 1px #ffffffb3)}
.brand span{font-size:18px;font-weight:700}.ver{opacity:.65;font-size:11px;direction:ltr}h2{font-size:16px;margin:0;padding:14px 16px}
main{max-width:1280px;margin:auto;padding:20px;animation:content-enter .5s .04s ease-out both}
.pill{background:#ffffff18;border:1px solid #ffffff26;border-radius:20px;padding:7px 13px;font-size:13px}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:#42df91;margin-left:8px;animation:p 1.5s infinite}
.off .dot{background:#ff6868;animation:none}@keyframes p{50%{opacity:.3}}
.bar{display:flex;gap:9px;flex-wrap:wrap;align-items:center;margin-bottom:16px;padding:13px;background:#fff;border:1px solid #e3e8f0;border-radius:14px;box-shadow:0 3px 14px #1821390c}
input[type=search],input[type=text],input[type=date]{padding:10px 14px;border:1px solid #d3dae7;border-radius:10px;font:inherit;background:#fff;transition:border-color .2s,box-shadow .2s}
input[type=password]{padding:10px 14px;border:1px solid #d3dae7;border-radius:10px;font:inherit;background:#fff;transition:border-color .2s,box-shadow .2s}
input:focus-visible,select:focus-visible,.btn:focus-visible,button:focus-visible,a:focus-visible{outline:3px solid #d5ad5680;outline-offset:2px}
input:focus,select:focus{border-color:#647bb4;box-shadow:0 0 0 3px #31498616;outline:0}
input:focus-visible,select:focus-visible{outline:3px solid #d5ad5680;outline-offset:2px}
input[type=search],input[type=text]{flex:1;min-width:200px}
select.filter{padding:10px 14px;border:1px solid #d3dae7;background:#fff;border-radius:10px;font:inherit;color:#36415a}
.date-filter{display:flex;align-items:center;gap:6px;white-space:nowrap;color:#69738a;font-size:14px}
.btn{border:1px solid #d3dae7;background:#fff;color:#182139;border-radius:10px;padding:9px 14px;font:inherit;font-size:14px;text-decoration:none;cursor:pointer;transition:transform .18s ease,border-color .18s,box-shadow .18s,background .18s}
.btn:hover{transform:translateY(-2px);border-color:#9ba8c2;box-shadow:0 5px 14px #18213916}.btn:active{transform:translateY(0) scale(.98)}.btn:disabled{opacity:.68;cursor:wait;transform:none}.btn.on{background:#314986;border-color:#314986;color:#fff}
.btn.search{background:#d5ad56;border-color:#c49b43;color:#17233d;font-weight:700}
.page-nav{display:flex;align-items:center;gap:8px}.page-nav .btn{color:#fff;background:#ffffff18;border-color:#ffffff30}
.logout{border:0;background:transparent;color:#fff;font:inherit;cursor:pointer;text-decoration:underline}
.login-wrap{min-height:calc(100vh - 78px);display:grid;place-items:center}
.login-card{width:min(440px,100%);padding:30px;background:#ffffffed;border:1px solid #e3e8f0;border-radius:18px;box-shadow:0 12px 38px #18213916;backdrop-filter:blur(12px);animation:card-enter .55s .08s cubic-bezier(.2,.8,.2,1) both}
.login-card h1{font-size:21px;margin:0 0 8px}.login-card p{color:#69738a;margin:0 0 22px}
.login-card form{display:grid;gap:12px}.login-card input[type=password]{width:100%;direction:ltr}
.remember{display:flex;gap:8px;align-items:flex-start;font-size:13px;color:#55607a}.remember input{margin-top:3px;accent-color:#314986}
.login-error{padding:10px 12px;border-radius:10px;background:#fde3e3;color:#a32020;margin-bottom:14px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px;margin-bottom:16px}
#live.has-hydrated .card,#live.has-hydrated .box{animation:none}
.card,.box{background:#ffffffed;border-radius:14px;box-shadow:0 3px 14px #18213910;border:1px solid #edf0f5;backdrop-filter:blur(8px)}
.card{padding:14px 16px;animation:card-enter .45s both;transition:transform .2s ease,box-shadow .2s ease}.card:hover{transform:translateY(-3px);box-shadow:0 9px 22px #18213916}.card:nth-child(2){animation-delay:.04s}.card:nth-child(3){animation-delay:.08s}.card:nth-child(4){animation-delay:.12s}.card:nth-child(5){animation-delay:.16s}.card:nth-child(6){animation-delay:.2s}
.card b{display:block;font-size:28px}.card span{color:#727b91;font-size:13px}
a.card{display:block;color:inherit;text-decoration:none;cursor:pointer;border:2px solid #edf0f5}
a.card.on{background:#314986;border-color:#314986;box-shadow:0 9px 22px #31498640}a.card.on b,a.card.on span{color:#fff}
#cards.has-hydrated .card{animation:none}
.color-settings{max-width:820px;margin:12px auto;padding:0 20px 20px}
.settings-intro{color:#69738a;margin:0 16px 16px}
.setting-options{display:grid;gap:10px;margin:0 16px 16px}
.setting-option{display:flex;align-items:flex-start;gap:12px;padding:14px;border:1px solid #e3e8f0;border-radius:12px;cursor:pointer;transition:transform .18s,border-color .18s,background .18s,box-shadow .18s;animation:content-enter .4s both}
.setting-option:nth-child(2){animation-delay:.06s}.setting-option:nth-child(3){animation-delay:.12s}.setting-option:hover{transform:translateX(-3px);border-color:#9ba8c2;box-shadow:0 5px 14px #1821390c}
.setting-option.selected{border-color:#314986;background:#f4f6fc;box-shadow:inset -3px 0 #314986}
.setting-option input{margin-top:5px;accent-color:#314986}
.setting-option strong,.setting-option small{display:block}.setting-option small{color:#69738a;margin-top:4px}
.settings-warning,.current-setting{margin:12px 16px;color:#69738a}
.notice{margin:12px 16px;padding:11px 14px;border-radius:10px}
.notice.success{background:#e2f4e9;color:#17693a}.notice.error{background:#fde3e3;color:#a32020}
.color-settings form{padding:0 16px}.color-settings form .btn{margin-top:4px}
.back{display:inline-block}
.box{margin-bottom:16px;overflow-x:auto;animation:content-enter .5s .08s ease-out both}table{width:100%;border-collapse:collapse;font-size:14px}
th{color:#69738a;font-weight:600;background:#f7f9fc;white-space:nowrap}th,td{padding:11px 16px;text-align:right;border-top:1px solid #edf0f5}
tr.day-heading th{background:#e8edf7;color:#314986;font-weight:700}
tbody tr{transition:background .16s}tbody tr:hover{background:#f7f9ff}.user,.doc{unicode-bidi:plaintext;word-break:break-word}
.k{padding:2px 9px;border-radius:12px;background:#eef3ff;color:#314986;font-size:12px;white-space:nowrap}
details summary{cursor:pointer;color:#314986}.detail{max-width:420px;white-space:normal;font-size:12px;color:#55607a;unicode-bidi:plaintext;padding-top:6px}
select{border:0;border-radius:20px;padding:5px 12px;font:inherit;font-size:13px}
.timestamp{white-space:nowrap}.time-date{display:block;color:#69738a;font-size:11px}
.time-clock{display:inline-block;color:#243f80;font-size:15px;font-weight:800;letter-spacing:.02em;direction:ltr}
.file-type{display:inline-block;padding:3px 9px;border-radius:12px;font-size:11px;font-weight:700;white-space:nowrap}
.ft-pdf{background:#fde3e3;color:#a32020}.ft-excel{background:#dff3e5;color:#17693a}
.ft-word{background:#e5edff;color:#2857a4}.ft-other,.ft-unknown{background:#edf0f5;color:#596579}
.l0{background:#dff3e5;color:#17693a}.l1{background:#fde3e3;color:#a32020}.l2{background:#fff0cc;color:#8a6100}
@keyframes spin{to{transform:rotate(360deg)}}@keyframes header-enter{from{opacity:0;transform:translateY(-8px)}to{opacity:1;transform:translateY(0)}}
@keyframes content-enter{from{opacity:0;transform:translateY(9px)}to{opacity:1;transform:translateY(0)}}
@keyframes card-enter{from{opacity:0;transform:translateY(12px) scale(.985)}to{opacity:1;transform:translateY(0) scale(1)}}
.page-loader{position:fixed;inset:0;z-index:100;display:grid;place-content:center;justify-items:center;gap:14px;background:#f4f6faed;backdrop-filter:blur(7px);color:#314986;opacity:0;visibility:hidden;transition:opacity .22s ease,visibility .22s}
html.js body.is-loading .page-loader{opacity:1;visibility:visible}
.loader-spinner,.button-spinner,.mini-spinner{display:inline-block;border:3px solid #31498626;border-top-color:#314986;border-radius:50%;animation:spin .8s linear infinite}
.loader-spinner{width:46px;height:46px}.loader-label{font-size:14px;font-weight:700}
.component-loader{width:max-content;max-width:100%;margin:0 auto 12px;padding:8px 13px;border-radius:99px;background:#fff;border:1px solid #e3e8f0;color:#465879;font-size:13px;box-shadow:0 3px 12px #1821390c;animation:content-enter .2s ease-out}
.component-loader[hidden]{display:none}.mini-spinner{width:15px;height:15px;vertical-align:-3px;margin-left:7px;border-width:2px}
.button-spinner{display:none;width:14px;height:14px;vertical-align:-2px;margin-right:7px;border-width:2px;border-top-color:currentColor}
.is-loading .button-spinner{display:inline-block}
#live{transition:opacity .2s ease}#live.is-updating{opacity:.58;pointer-events:none}
@media(max-width:700px){main{padding:12px}header{padding:6px 12px}.brand{gap:7px}.brand img{width:112px;height:40px}.brand span{font-size:16px}.pill{padding:5px 9px}.bar input[type=search]{flex-basis:100%}th,td{padding:9px 10px}.login-card{padding:24px 20px}.color-settings{padding:0 12px 16px}}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{scroll-behavior:auto!important;animation-duration:.01ms!important;animation-iteration-count:1!important;transition-duration:.01ms!important}}
"""

PAGE_LOADER = '<div class="page-loader" id="page-loader" role="status" aria-live="polite"><span class="loader-spinner" aria-hidden="true"></span><span class="loader-label" id="loader-label">جارٍ تحميل الصفحة...</span></div>'

PAGE_LOADING_JS = """
function showPageLoader(label){
  if(label)document.getElementById('loader-label').textContent=label;
  document.body.classList.add('is-loading');
}
function hidePageLoader(){document.body.classList.remove('is-loading')}
window.addEventListener('load',()=>{
  setTimeout(hidePageLoader,180);
  setTimeout(()=>document.getElementById('live')?.classList.add('has-hydrated'),650);
});
window.addEventListener('pageshow',hidePageLoader);
document.addEventListener('submit',event=>{
  const form=event.target.closest('form[data-loading-text]');
  if(!form||form.dataset.submitting==='true')return;
  form.dataset.submitting='true';
  form.setAttribute('aria-busy','true');
  form.classList.add('is-loading');
  const button=form.querySelector('button[type="submit"],button:not([type])');
  if(button)button.disabled=true;
  showPageLoader(form.dataset.loadingText);
});
document.addEventListener('click',event=>{
  const link=event.target.closest('a[href]');
  if(!link||link.target||link.hasAttribute('download')||event.defaultPrevented||event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
  const destination=new URL(link.href,location.href);
  if(destination.origin===location.origin)showPageLoader('جارٍ فتح الصفحة...');
});
"""

JS = """
const $=id=>document.getElementById(id);
function componentBusy(busy){
  const live=$('live'),loader=$('component-loader');
  if(live)live.classList.toggle('is-updating',busy);
  if(loader)loader.hidden=!busy;
}
async function refresh(){
  if(document.activeElement.tagName=='SELECT'||document.querySelector('details[open]'))return;
  try{
    const r=await fetch(location.href,{cache:'no-store'});
    if(!r.ok)throw new Error(`HTTP ${r.status}`);
    const d=new DOMParser().parseFromString(await r.text(),'text/html');
    $('live').innerHTML=d.getElementById('live').innerHTML;
    $('cards').innerHTML=d.getElementById('cards').innerHTML;$('cards').classList.add('has-hydrated');
    $('state').textContent=d.getElementById('state').textContent;
    $('conn').className='pill';
  }catch(e){$('conn').className='pill off';$('state').textContent='تعذر تحديث البيانات'}
}
let lastStamp='',lastFull=Date.now();
async function watch(){
  try{
    const r=await fetch('/stamp',{cache:'no-store'});
    if(!r.ok)throw new Error(`HTTP ${r.status}`);
    const t=await r.text(),[stamp,...rest]=t.split('|');
    $('state').textContent=rest.join('|');$('conn').className='pill';
    if(stamp!==lastStamp||Date.now()-lastFull>30000){
      const first=!lastStamp;lastStamp=stamp;
      if(!first||Date.now()-lastFull>30000){await refresh();lastFull=Date.now()}
    }
  }catch(e){$('conn').className='pill off';$('state').textContent='تعذر تحديث البيانات'}
}
setInterval(watch,2000);watch();
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh()});
async function setLabel(id,label){
  componentBusy(true);
  try{
    const r=await fetch('/mark',{method:'POST',body:new URLSearchParams({id,label})});
    if(!r.ok)throw new Error(`HTTP ${r.status}`);
    document.activeElement.blur();
    await refresh();
  }catch(e){alert(`تعذر حفظ التصنيف: ${e.message}`)}
  finally{componentBusy(false)}
}
$('f').onchange=async()=>{
  const file=$('f').files[0];
  if(!file)return;
  const control=$('import-control');
  control.classList.add('is-loading');
  control.setAttribute('aria-busy','true');
  componentBusy(true);
  try{
    const r=await fetch('/import',{method:'POST',body:await file.text()});
    const message=await r.text();
    if(!r.ok)throw new Error(message||`HTTP ${r.status}`);
    alert(message);
    await refresh();
  }catch(e){alert(`تعذر استيراد السجل: ${e.message}`)}
  finally{
    control.classList.remove('is-loading');
    control.removeAttribute('aria-busy');
    $('f').value='';
    componentBusy(false);
  }
};
"""

def esc(v):
    return html.escape(str(v))

def jobs_table(rows, names=None):
    names = people() if names is None else names
    body = ""
    days = {}
    for r in rows:
        days.setdefault(r[0][:10], []).append(r)
    for day, day_rows in days.items():
        label = datetime.strptime(day, "%Y-%m-%d").strftime("%d/%m/%Y")
        sheets = sum(r[6] for r in day_rows)
        body += (f'<tr class="day-heading"><th colspan="8">يوم {label} — '
                 f'{len(day_rows)} مهمة — {sheets} ورقة</th></tr>')
        for r in day_rows:
            opts = "".join(f"<option{' selected' if l == r[7] else ''}>{l}</option>" for l in LABELS)
            kind = file_type(r[3])
            body += (f'<tr><td class="timestamp">{display_time(r[0])}</td><td class="user">{esc(display_user(r[1], names))}</td>'
                     f'<td class="doc" title="{esc(r[2])}">{esc(r[3])}</td><td><span class="file-type ft-{kind}">{FILE_TYPES[kind]}</span></td>'
                     f'<td>{r[4]}</td><td>{r[5]}</td><td>{r[6]}</td>'
                     f'<td><select class="l{LABELS.index(r[7])}" onchange="setLabel(\'{esc(r[8])}\',this.value)">{opts}</select></td></tr>')
    heads = ["التاريخ والوقت", "المستخدم", "الملف", "النوع", "أبيض", "ألوان", "ورق", "التصنيف"]
    return ("<table><thead><tr>" + "".join(f"<th>{h}</th>" for h in heads) + "</tr></thead><tbody>"
            + (body or '<tr><td colspan="8">لا توجد مهام</td></tr>') + "</tbody></table>")

def events_table(events, names):
    body, days = "", {}
    for e in events:
        days.setdefault(e[0][:10], []).append(e)
    for day, items in days.items():
        label = datetime.strptime(day, "%Y-%m-%d").strftime("%d/%m/%Y")
        body += f'<tr class="day-heading"><th colspan="9">يوم {label} — {len(items)} عملية</th></tr>'
        for at, user, job, state, kind, detail, doc, mono, color, sheets, tag, jid, event_id, printer_file_type, page_count, sheet_count in items:
            opts = "".join(f"<option{' selected' if l == tag else ''}>{l}</option>" for l in LABELS)
            tag_cell = f'<select class="l{LABELS.index(tag)}" onchange="setLabel(\'{esc(event_id)}\',this.value)">{opts}</select>'
            extra = (f'<details><summary>عرض التفاصيل</summary><div class="detail">{esc(detail)}</div></details>' if detail else "-")
            filename = doc or document_from_detail(detail) or job
            kind_file = file_type(filename, printer_file_type)
            type_label = file_type_label(filename, printer_file_type)
            printed_sheets = sheet_count if sheet_count is not None else sheets
            if printed_sheets is not None:
                pages = f"{printed_sheets} ورقة"
            elif page_count is not None:
                pages = f"{page_count} {'صفحة اسكان' if kind == 'سكان' else 'صفحة'}"
            else:
                pages = "-"
            body += (f'<tr><td class="timestamp">{display_time(at)}</td><td class="user">{esc(display_user(user, names))}</td>'
                     f'<td><span class="k">{esc(kind)}</span></td><td class="doc" title="{esc(filename)}">{esc(filename)}</td>'
                     f'<td><span class="file-type ft-{kind_file}">{esc(type_label)}</span></td><td>{esc(state)}</td>'
                     f'<td>{pages}</td><td>{extra}</td><td>{tag_cell}</td></tr>')
    heads = ["التاريخ والوقت", "المستخدم", "النوع", "الملف / المهمة", "نوع الملف", "الحالة", "ورق", "تفاصيل مهمة", "التصنيف"]
    return ("<table><thead><tr>" + "".join(f"<th>{h}</th>" for h in heads) + "</tr></thead><tbody>"
            + (body or '<tr><td colspan="9">لسه مفيش عمليات من سجل الطابعة</td></tr>') + "</tbody></table>")

def query_url(path, q, date_from, date_to, selected_file_type=""):
    params = {}
    if q:
        params["q"] = q
    if date_from:
        params["from"] = date_from
    if date_to:
        params["to"] = date_to
    if selected_file_type in FILE_TYPES:
        params["type"] = selected_file_type
    return path + ("?" + urlencode(params) if params else "")

def login_page(error="", printer_ip=None):
    alert = f'<div class="login-error">{esc(error)}</div>' if error else ""
    if printer_ip is None:
        printer_ip = urlparse(BASE_URL).hostname or ""
        try:
            normalize_printer_ip(printer_ip)
        except ValueError:
            printer_ip = ""
    return f"""<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>تسجيل الدخول | Delton</title>
<link rel="icon" type="image/png" href="/assets/delton-logo.png">
<script>document.documentElement.classList.add('js')</script>
<style>{CSS}.login-brand{{display:flex;justify-content:center;margin:0 auto 22px}}.login-brand img{{width:180px;height:60px;object-fit:contain}}</style></head>
<body class="is-loading">{PAGE_LOADER}<header><div class="brand"><img src="/assets/delton-logo.png" alt="Delton"><span>سجل الطباعة</span></div></header>
<main class="login-wrap"><section class="login-card"><div class="login-brand"><img src="/assets/delton-logo.png" alt="Delton"></div>
<h1>تسجيل الدخول للطابعة</h1><p>أدخل عنوان IP للطابعة وكلمة مرور Administrator لبدء جلب سجل الطباعة.</p>{alert}
<form action="/login" method="post" data-loading-text="جارٍ الاتصال بالطابعة وجلب السجل...">
<label for="printer-ip">عنوان IP الطابعة</label>
<input id="printer-ip" name="printer_ip" type="text" inputmode="decimal" autocomplete="off" placeholder="مثال: 192.168.1.55" value="{esc(printer_ip)}" required>
<label for="password">كلمة مرور الطابعة</label>
<input id="password" name="password" type="password" autocomplete="current-password" required autofocus>
<label class="remember"><input type="checkbox" name="remember" value="1" checked> تذكّر كلمة المرور على الجهاز ده (البرنامج يشتغل لوحده بعد إعادة التشغيل)</label>
<button class="btn on" type="submit">دخول وجلب السجل</button></form></section></main><script>{PAGE_LOADING_JS}</script></body></html>"""

def color_settings_page(selected=None, message="", error=""):
    alert = (
        f'<div class="notice {"error" if error else "success"}">{esc(error or message)}</div>'
        if error or message else ""
    )
    current = (
        f'<p class="current-setting">الإعداد الحالي: <strong>{esc(COLOR_SETTING_OPTIONS[selected][0])}</strong></p>'
        if selected in COLOR_SETTING_OPTIONS else ""
    )
    choices = "".join(
        f'<label class="setting-option{" selected" if selected == value else ""}"><input type="radio" name="mode" value="{value}"'
        f'{" checked" if selected == value else ""} required>'
        f'<span><strong>{title}</strong><small>{description}</small></span></label>'
        for value, (title, description) in COLOR_SETTING_OPTIONS.items()
    )
    logout = '<form action="/logout" method="post" data-loading-text="جارٍ تسجيل الخروج..."><button class="logout" type="submit">تسجيل الخروج</button></form>'
    return f"""<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Delton | إعدادات الألوان</title>
<link rel="icon" type="image/png" href="/assets/delton-logo.png"><script>document.documentElement.classList.add('js')</script><style>{CSS}</style></head>
<body class="is-loading">{PAGE_LOADER}
<header><div class="brand"><img src="/assets/delton-logo.png" alt="Delton"><span>سجل الطباعة</span><small class="ver">{VERSION}</small></div>
<nav class="page-nav"><a class="btn" href="/">سجل الطباعة</a></nav>{logout}
<div class="pill"><span class="dot"></span><span>{esc(status)}</span></div></header>
<main><section class="box color-settings"><h2>Main Color Setting</h2>
<p class="settings-intro">حدد إذا كانت الألوان متاحة دائمًا، أو معطلة، أو حسب الصلاحيات وإعدادات التطبيق.</p>
{alert}{current}
<form action="/color-settings" method="post" data-loading-text="جارٍ تطبيق الإعداد والتحقق منه..." onsubmit="return confirm('سيؤثر هذا التغيير على الطباعة لكل مستخدمي الطابعة. هل تريد تطبيقه؟')">
<div class="setting-options">{choices}</div>
<p class="settings-warning">هذا إعداد عام للطابعة، وسيؤثر على كل المستخدمين.</p>
<button class="btn on" type="submit">تطبيق على الطابعة</button></form></section>
<a class="btn back" href="/">العودة إلى سجل الطباعة</a></main><script>{PAGE_LOADING_JS}</script></body></html>"""

def page(q, date_from="", date_to="", selected_file_type=""):
    names = people()
    events = query_events(q, date_from, date_to, selected_file_type)
    matched = {e[11] for e in events if e[11]}
    legacy = [r for r in query("" if q in KINDS else q, date_from, date_to, selected_file_type) if r[8] not in matched] if q not in KINDS else []
    totals = {}
    for e in events:
        t = totals.setdefault(display_user(e[1], names), {"kind": {}, "sheets": 0, "personal": 0})
        t["kind"][e[4]] = t["kind"].get(e[4], 0) + 1
        t["sheets"] += e[9] if e[9] is not None else (e[14] if e[14] is not None and e[4] != "سكان" else e[7] + e[8])
        t["personal"] += e[10] == LABELS[1]
    all_events = events if not q else query_events("", date_from, date_to, selected_file_type)
    count = lambda k: sum(e[4] == k for e in all_events)
    cards = [("عمليات", "", len(all_events)), ("طباعة", "طباعة", count("طباعة")), ("نسخ", "نسخ", count("نسخ")),
             ("سكان", "سكان", count("سكان")), ("شغل", LABELS[0], sum(e[10] == LABELS[0] for e in all_events)),
             ("شخصي", LABELS[1], sum(e[10] == LABELS[1] for e in all_events)),
             ("محتاج مراجعة", LABELS[2], sum(e[10] == LABELS[2] for e in all_events))]
    cards = "".join(
        f'<a class="card{" on" if q == v else ""}" href="{esc(query_url("/", v, date_from, date_to, selected_file_type))}">'
        f'<b>{n_}</b><span>{n}</span></a>' for n, v, n_ in cards)
    users = "".join(f'<tr><td class="user">{esc(u)}</td>' + "".join(f"<td>{t['kind'].get(k, 0)}</td>" for k in ("طباعة", "نسخ", "سكان"))
                    + f"<td>{t['sheets']}</td><td>{t['personal']}</td></tr>" for u, t in totals.items())
    heads = "".join(f"<th>{h}</th>" for h in ["المستخدم", "طباعة", "نسخ", "سكان", "ورق", "شخصي"])
    old = (f'<div class="box"><h2>المهام</h2>{jobs_table(legacy, names)}</div>' if legacy else "")
    type_options = "".join(
        f'<option value="{kind}"{" selected" if selected_file_type == kind else ""}>{label}</option>'
        for kind, label in FILE_TYPES.items()
    )
    logout = '<form action="/logout" method="post" data-loading-text="جارٍ تسجيل الخروج..."><button class="logout" type="submit">تسجيل الخروج</button></form>'
    return f"""<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Delton | سجل الطباعة</title>
<link rel="icon" type="image/png" href="/assets/delton-logo.png"><script>document.documentElement.classList.add('js')</script><style>{CSS}</style></head>
<body class="is-loading">{PAGE_LOADER}
<header><div class="brand"><img src="/assets/delton-logo.png" alt="Delton"><span>سجل الطباعة</span><small class="ver">{VERSION}</small></div>
<nav class="page-nav"><a class="btn" href="/color-settings">إعدادات الألوان</a></nav>{logout}
<div class="pill" id="conn"><span class="dot"></span><span id="state">{esc(current_status())}</span></div></header>
<main><div class="cards" id="cards">{cards}</div>
<form class="bar" method="get" action="/" data-loading-text="جارٍ تحديث النتائج...">
<input type="hidden" name="q" value="{esc(q)}">
<select class="filter" name="type" aria-label="نوع الملف"><option value="">كل أنواع الملفات</option>{type_options}</select>
<label class="date-filter">من <input type="date" name="from" value="{esc(date_from)}"></label>
<label class="date-filter">إلى <input type="date" name="to" value="{esc(date_to)}"></label>
<button class="btn search" type="submit">تطبيق</button><a class="btn" download href="{esc(query_url("/csv", q, date_from, date_to, selected_file_type))}">تحميل CSV</a>
<label class="btn" id="import-control"><span>استيراد سجل</span><span class="button-spinner" aria-hidden="true"></span><input type="file" accept=".html,.htm" id="f" hidden></label></form>
<div class="component-loader" id="component-loader" role="status" aria-live="polite" hidden><span class="mini-spinner" aria-hidden="true"></span>جارٍ تحديث البيانات...</div>
<div id="live">
<div class="box"><h2>إجمالي كل مستخدم</h2><table><thead><tr>{heads}</tr></thead><tbody>{users}</tbody></table></div>
<div class="box"><h2>نشاط الطابعة (من Job Log)</h2>{events_table(events, names)}</div>{old}</div></main>
<script>{PAGE_LOADING_JS}</script><script>{JS}</script></body></html>"""

def date_range(params):
    date_from = params.get("from", [""])[0]
    date_to = params.get("to", [""])[0]
    for label, value in (("البداية", date_from), ("النهاية", date_to)):
        if value:
            try:
                parsed = datetime.strptime(value, "%Y-%m-%d")
            except ValueError as e:
                raise ValueError(f"تاريخ {label} غير صالح") from e
            if parsed.strftime("%Y-%m-%d") != value:
                raise ValueError(f"تاريخ {label} غير صالح")
    if date_from and date_to and date_from > date_to:
        raise ValueError("تاريخ البداية يجب أن يكون قبل تاريخ النهاية")
    return date_from, date_to

class Web(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def send(self, body, kind="text/html", code=200, headers=()):
        data = body.encode("utf-8-sig" if kind == "text/csv" else "utf-8")
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass   # المتصفح قفل الطلب (refresh أو قفل التاب): مش خطأ
    def local(self):
        ok = self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")
        if not ok: self.send("forbidden", "text/plain", 403)
        return ok
    def session(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except CookieError:
            return ""
        morsel = cookie.get("tp_session")
        return morsel.value if morsel else ""
    def authenticated(self):
        # لو الباسورد محفوظ والبرنامج متصل، الداشبورد بيفتح على طول من الجهاز ده (127.0.0.1 بس)
        return self.session() in SESSIONS or (REMEMBERED["on"] and bool(PASSWORD))
    def do_GET(self):
        if not self.local(): return
        u = urlparse(self.path)
        if u.path in ("/assets/delton-logo.png", "/favicon.ico"):
            path = os.path.join(BASE, "assets", "delton-logo.png")
            if not os.path.isfile(path):
                return self.send("not found", "text/plain", 404)
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            return self.wfile.write(data)
        if u.path == "/login":
            return self.send(page("")) if self.authenticated() else self.send(login_page())
        if u.path not in ("/", "/csv", "/color-settings", "/stamp"):
            return self.send("not found", "text/plain", 404)
        if not self.authenticated():
            return self.send(login_page(), code=401)
        if u.path == "/stamp":
            return self.send(data_stamp() + "|" + current_status(), "text/plain; charset=utf-8")
        if u.path == "/color-settings":
            try:
                return self.send(color_settings_page(read_color_setting()))
            except PermissionError as e:
                return self.send(color_settings_page(error=str(e)), code=401)
            except urllib.error.HTTPError as e:
                return self.send(color_settings_page(error=f"الطابعة رجعت خطأ HTTP {e.code}"), code=502)
            except (RuntimeError, OSError, urllib.error.URLError) as e:
                return self.send(color_settings_page(error=f"تعذر قراءة الإعداد من الطابعة: {e}"), code=502)
        if u.path.startswith(("/download/", "/file/")):
            return self.send("not found", "text/plain", 404)
        params = parse_qs(u.query)
        try:
            date_from, date_to = date_range(params)
        except ValueError as e:
            return self.send(str(e), "text/plain", 400)
        q = params.get("q", [""])[0]
        selected_file_type = params.get("type", [""])[0]
        if selected_file_type not in FILE_TYPES:
            selected_file_type = ""
        if u.path == "/csv":
            out = io.StringIO(); w = csv.writer(out)
            w.writerow(["التاريخ والوقت", "المستخدم", "المهمة", "النوع", "الحالة", "الملف", "نوع الملف", "أبيض", "ألوان", "ورق", "التصنيف", "تفاصيل"])
            names = people()
            events = query_events(q, date_from, date_to, selected_file_type)
            matched = {e[11] for e in events if e[11]}
            lines = []
            for e in events:
                filename = e[6] or document_from_detail(e[5])
                lines.append((e[0], display_user(e[1], names), e[2], e[4], e[3], filename,
                              file_type_label(filename, e[13]) if filename or e[13] else "",
                              e[7], e[8], e[9], e[10], e[5] or ""))
            if q not in KINDS:
                lines += [(r[0], display_user(r[1], names), r[2], "طباعة", "", r[3],
                           FILE_TYPES[file_type(r[3])], r[4], r[5], r[6], r[7], "")
                          for r in query(q, date_from, date_to, selected_file_type) if r[8] not in matched]
            for line in lines:
                # منع تنفيذ أسماء الملفات كمعادلات في Excel
                w.writerow(["'" + v if isinstance(v, str) and v and v[0] in "=+-@" else v for v in line])
            return self.send(out.getvalue(), "text/csv")
        self.send(page(q, date_from, date_to, selected_file_type))
    def do_POST(self):
        if not self.local(): return
        origin = self.headers.get("Origin")
        u = urlparse(self.path)
        if u.path not in ("/login", "/connect", "/logout", "/import", "/mark", "/color-settings") or origin not in (None, f"http://{self.headers['Host']}"):
            return self.send("forbidden", "text/plain", 403)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8", "replace")
        if u.path in ("/login", "/connect"):
            d = parse_qs(body, keep_blank_values=True)
            printer_ip = d.get("printer_ip", [""])[0].strip()
            try:
                connect_printer(printer_ip, d.get("password", [""])[0])
            except ValueError as e:
                return self.send(login_page(str(e), printer_ip), code=400)
            except PermissionError as e:
                return self.send(login_page(str(e), printer_ip), code=401)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    return self.send(login_page("الطابعة رفضت تسجيل الدخول؛ تحقق من IP وكلمة المرور", printer_ip), code=401)
                return self.send(login_page(f"الطابعة أرجعت خطأ HTTP {e.code}", printer_ip), code=502)
            except (RuntimeError, OSError, urllib.error.URLError) as e:
                return self.send(login_page(f"تعذر الاتصال بالطابعة: {e}", printer_ip), code=502)
            if d.get("remember", [""])[0] == "1":
                try:
                    remember_password(printer_ip, d.get("password", [""])[0])
                except Exception as e:
                    print(f"تعذر حفظ كلمة المرور: {e}", flush=True)
            else:
                forget_password()
            token = secrets.token_urlsafe(32)
            SESSIONS.add(token)
            return self.send(
                "",
                kind="text/plain",
                code=303,
                headers=[
                    ("Location", "/"),
                    ("Set-Cookie", f"tp_session={token}; HttpOnly; SameSite=Strict; Path=/"),
                ],
            )
        if u.path == "/logout":
            SESSIONS.discard(self.session())
            forget_password()   # تسجيل الخروج = امسح الباسورد المحفوظ
            return self.send(login_page(), headers=[("Set-Cookie", "tp_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")])
        if not self.authenticated():
            return self.send(login_page("انتهت الجلسة؛ سجل الدخول مرة أخرى"), code=401)
        if u.path == "/mark":
            d = parse_qs(body)
            job_id, label = d.get("id", [""])[0], d.get("label", [""])[0]
            if label not in LABELS:
                return self.send("bad label", "text/plain", 400)
            mark(job_id, label)
            return self.send("ok", "text/plain")
        if u.path == "/color-settings":
            d = parse_qs(body)
            value = d.get("mode", [""])[0]
            if value not in COLOR_SETTING_OPTIONS:
                return self.send("اختيار Main Color Setting غير صالح", "text/plain", 400)
            try:
                applied = apply_color_setting(value)
                return self.send(color_settings_page(applied, message="تم تطبيق الإعداد وتأكيده من الطابعة"))
            except PermissionError as e:
                return self.send(color_settings_page(error=str(e)), code=401)
            except urllib.error.HTTPError as e:
                return self.send(color_settings_page(error=f"الطابعة رجعت خطأ HTTP {e.code}"), code=502)
            except (RuntimeError, OSError, urllib.error.URLError) as e:
                return self.send(color_settings_page(error=f"تعذر تطبيق الإعداد على الطابعة: {e}"), code=502)
        events, rows = parse_joblog(body), parse(body)
        self.send(f"Job Log: اتقرا {len(events)} عملية ({save_joblog(events)} جديدة) · "
                  f"Color Usage: اتقرا {len(rows)} مهمة ({save(rows)} جديدة)", "text/plain")

if __name__ == "__main__":
    import sys
    for stream in (sys.stdout, sys.stderr):
        try:   # لما يشتغل من Task Scheduler والمخرجات رايحة لملف: العربي ميوقعش البرنامج
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    db().close()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Web)
    except OSError as e:
        raise SystemExit(f"البورت {PORT} مشغول: غالباً نسخة قديمة من البرنامج لسه شغالة. اقفلها وشغّل تاني ({e})")
    print(f"Track Printer {VERSION}", flush=True)
    print(f"http://127.0.0.1:{PORT}", flush=True)
    threading.Thread(target=auto_connect, daemon=True).start()
    server.serve_forever()
