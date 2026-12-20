#!/usr/bin/env python3
"""Printer job log tracker (HP M680). Standard library only."""
import csv, hashlib, html, http.cookiejar, ipaddress, io, os, re, secrets, sqlite3, ssl, threading, time, urllib.error, urllib.request
from collections import Counter
from datetime import datetime, timedelta
from html.parser import HTMLParser
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

EVERY = int(os.environ.get("EVERY", "10"))
PORT = int(os.environ.get("PORT", "8080"))
BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "jobs.db")
CERT = os.path.join(BASE, "printer.pem")
DATE = "%m/%d/%Y %I:%M:%S %p"
VERSION = "v7 · Job Log"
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
    page_url, text = get(opener, url)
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
                    c.execute("UPDATE joblog SET at=?, raw=? WHERE id=?", (e["at"], e["raw"], e["id"]))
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
PAGE_COUNT_LABELS = {
    "pages", "page count", "pages printed", "number of pages", "total pages", "عدد الصفحات",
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
    fields, file_type, page_count, sheet_count = [], "", None, None
    for row in parser.rows:
        if len(row) < 2:
            continue
        for index in range(0, len(row) - 1, 2):
            label = " ".join(row[index].strip().rstrip(":").lower().split())
            value = row[index + 1].strip()
            if not label or not value:
                continue
            normalized = re.sub(r"\s+", " ", label.replace("/", " ")).strip()
            if label in ("file type", "نوع الملف"):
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
    }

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
        "SELECT id FROM joblog WHERE (detail IS NULL OR file_type IS NULL OR file_type='') "
        "AND tries<3 ORDER BY at DESC LIMIT 5"
    ).fetchall()
    c.close()
    for (jid,) in pending:
        try:
            details = job_details(opener, page_text, jid)
        except Exception:
            details = None
        c = db()
        with c:
            if details is None:
                c.execute("UPDATE joblog SET tries=tries+1 WHERE id=?", (jid,))
            else:
                c.execute(
                    "UPDATE joblog SET detail=?,file_type=?,page_count=?,sheet_count=?,tries=tries+? WHERE id=?",
                    (details["detail"], details["file_type"], details["page_count"], details["sheet_count"],
                     int(not details["file_type"]), jid),
                )
        c.close()

def poll():
    global status, JOBLOG_URL
    opener, last = None, ""
    while True:
        try:
            if POLL_WAKE.is_set():
                POLL_WAKE.clear()
                opener = None
                LOGGED["ok"] = False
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
            if LOG_URL:
                rows, _ = fetch(opener, LOG_URL, parse)
                color_rows = len(rows)
                new_jobs = save(rows)
            now = datetime.now().strftime("%H:%M:%S")
            if JOBLOG_URL and not events:
                msg = "لم تظهر صفوف Job Log؛ تحقق من الرابط أو صلاحية الدخول"
            else:
                msg = f"{new_events} عملية جديدة في Job Log"
            if LOG_URL:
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
            status, opener, new = f"فشل السحب: HTTP {e.code} من الطابعة", None, 0
        except Exception as e:
            status, opener, new = f"فشل السحب: {e}", None, 0
        line = status.split(": ", 1)[-1]
        if new or line != last:
            print(status, flush=True)
        last = line
        if POLL_WAKE.wait(EVERY):
            POLL_WAKE.clear()
            opener = None
            LOGGED["ok"] = False

def start_polling():
    global POLL_THREAD
    with POLL_LOCK:
        if POLL_THREAD is None or not POLL_THREAD.is_alive():
            POLL_THREAD = threading.Thread(target=poll, daemon=True)
            POLL_THREAD.start()

def connect_printer(printer_ip, password):
    global PASSWORD, status, JOBLOG_URL, BASE_URL, LOG_URL, JOBLOG_ALT
    if not password:
        raise ValueError("اكتب كلمة مرور الطابعة")
    BASE_URL = normalize_printer_ip(printer_ip)
    JOBLOG_URL = BASE_URL + DEFAULT_JOBLOG_PATH
    LOG_URL = BASE_URL + DEFAULT_COLOR_USAGE_PATH
    JOBLOG_ALT = BASE_URL + "/hp/device/JobLogReport/Index"
    LOGGED["ok"] = False
    try:
        _opener, events, _text = authenticate_printer(password)
    except (PermissionError, RuntimeError, OSError, urllib.error.URLError):
        PASSWORD = ""
        raise
    count = save_joblog(events)
    status = f"تم الاتصال بالطابعة — تم جلب {len(events)} عملية ({count} جديدة)"
    POLL_WAKE.set()
    start_polling()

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
    sql = ("SELECT e.at,e.user,e.job,e.status,e.kind,e.detail,j.doc,COALESCE(j.mono,0),COALESCE(j.color,0),"
           "COALESCE(e.sheet_count,j.sheets),COALESCE((SELECT label FROM marks WHERE id=e.id),m.label),"
           "j.id,e.id,e.file_type,e.page_count,e.sheet_count FROM joblog e"
           " LEFT JOIN jobs j ON j.job=e.job AND abs(strftime('%s',j.at)-strftime('%s',e.at))<900"
           " LEFT JOIN marks m ON m.id=j.id")
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    c = db()
    rows = c.execute(sql + " GROUP BY e.id ORDER BY e.at DESC", params).fetchall()
    c.close()
    work, personal, names = words("work.txt"), words("personal.txt"), people()
    out = []
    for r in rows:
        label = r[10] or (classify(r[6], work, personal) if r[6] else LABELS[2])
        out.append((*r[:10], label, r[11], r[12], r[13], r[14], r[15]))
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
.login-error{padding:10px 12px;border-radius:10px;background:#fde3e3;color:#a32020;margin-bottom:14px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:16px}
#live.has-hydrated .card,#live.has-hydrated .box{animation:none}
.card,.box{background:#ffffffed;border-radius:14px;box-shadow:0 3px 14px #18213910;border:1px solid #edf0f5;backdrop-filter:blur(8px)}
.card{padding:14px 16px;animation:card-enter .45s both;transition:transform .2s ease,box-shadow .2s ease}.card:hover{transform:translateY(-3px);box-shadow:0 9px 22px #18213916}.card:nth-child(2){animation-delay:.04s}.card:nth-child(3){animation-delay:.08s}.card:nth-child(4){animation-delay:.12s}.card:nth-child(5){animation-delay:.16s}.card:nth-child(6){animation-delay:.2s}
.card b{display:block;font-size:28px}.card span{color:#727b91;font-size:13px}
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
    $('state').textContent=d.getElementById('state').textContent;
    $('conn').className='pill';
  }catch(e){$('conn').className='pill off';$('state').textContent='تعذر تحديث البيانات'}
}
setInterval(refresh,3000);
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
            pages = f"{printed_sheets} ورقة" if printed_sheets is not None else "-"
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
        t["sheets"] += e[9] if e[9] is not None else e[7] + e[8]
        t["personal"] += e[10] == LABELS[1]
    count = lambda k: sum(e[4] == k for e in events)
    cards = [("عمليات", len(events)), ("طباعة", count("طباعة")), ("نسخ", count("نسخ")), ("سكان", count("سكان")),
             ("شخصي", sum(e[10] == LABELS[1] for e in events)), ("محتاج مراجعة", sum(e[10] == LABELS[2] for e in events))]
    cards = "".join(f'<div class="card"><b>{v}</b><span>{n}</span></div>' for n, v in cards)
    users = "".join(f'<tr><td class="user">{esc(u)}</td>' + "".join(f"<td>{t['kind'].get(k, 0)}</td>" for k in ("طباعة", "نسخ", "سكان"))
                    + f"<td>{t['sheets']}</td><td>{t['personal']}</td></tr>" for u, t in totals.items())
    heads = "".join(f"<th>{h}</th>" for h in ["المستخدم", "طباعة", "نسخ", "سكان", "ورق", "شخصي"])
    tabs = "".join(f'<a class="btn{" on" if q == v else ""}" href="{esc(query_url("/", v, date_from, date_to, selected_file_type))}">{n}</a>'
                   for n, v in (("الكل", ""), ("طباعة", "طباعة"), ("نسخ", "نسخ"), ("سكان", "سكان"),
                                ("الشخصي", LABELS[1]), ("محتاج مراجعة", LABELS[2])))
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
<div class="pill" id="conn"><span class="dot"></span><span id="state">{esc(status)}</span></div></header>
<main><form class="bar" method="get" action="/" data-loading-text="جارٍ تحديث النتائج...">
<input type="search" name="q" value="{esc(q)}" placeholder="ابحث باسم مستخدم أو جهاز أو ملف">
<select class="filter" name="type" aria-label="نوع الملف"><option value="">كل أنواع الملفات</option>{type_options}</select>
<label class="date-filter">من <input type="date" name="from" value="{esc(date_from)}"></label>
<label class="date-filter">إلى <input type="date" name="to" value="{esc(date_to)}"></label>
<button class="btn search" type="submit">بحث</button>{tabs}<a class="btn" download href="{esc(query_url("/csv", q, date_from, date_to, selected_file_type))}">تحميل CSV</a>
<label class="btn" id="import-control"><span>استيراد سجل</span><span class="button-spinner" aria-hidden="true"></span><input type="file" accept=".html,.htm" id="f" hidden></label></form>
<div class="component-loader" id="component-loader" role="status" aria-live="polite" hidden><span class="mini-spinner" aria-hidden="true"></span>جارٍ تحديث البيانات...</div>
<div id="live"><div class="cards">{cards}</div>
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
        self.end_headers(); self.wfile.write(data)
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
        return self.session() in SESSIONS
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
        if u.path not in ("/", "/csv", "/color-settings"):
            return self.send("not found", "text/plain", 404)
        if not self.authenticated():
            return self.send(login_page(), code=401)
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
    db().close()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Web)
    except OSError as e:
        raise SystemExit(f"البورت {PORT} مشغول: غالباً نسخة قديمة من البرنامج لسه شغالة. اقفلها وشغّل تاني ({e})")
    print(f"Track Printer {VERSION}")
    print(f"http://127.0.0.1:{PORT}")
    server.serve_forever()
