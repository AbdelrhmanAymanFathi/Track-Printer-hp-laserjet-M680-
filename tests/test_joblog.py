import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

import app

ROW = """<tr class="{ticket}"><td class="command" id="JobLogSelection"><div class="control radio">
<input type="radio" value="{guid}" id="JobLogRadioButton_{i}" name="JobLogRadioButton"/></div></td>
<td id="JobLogName_{i}">{name}</td><td id="JobLogUser_{i}">{user}</td>
<td id="JobLogStatus_{i}">{status}</td><td id="JobLogDate_{i}">{date}</td></tr>"""

def page(*rows):
    body = "".join(ROW.format(i=i, **r) for i, r in enumerate(rows))
    return ('<table id="JobLogTable"><thead><tr><th class="command"></th><th>Job</th><th>User</th>'
            f'<th>Status</th><th>Date</th></tr></thead><tbody>{body}</tbody></table>')

def color_form_html(selected):
    modes = ("EnableColor", "DisableColor", "ColorIfAllowed")
    radios = "".join(
        f'<input type="radio" name="ColorAccessControlMode" value="{mode}"'
        f'{" checked" if mode == selected else ""}>'
        for mode in modes
    )
    return f"""<form action="/hp/device/RestrictColor/Save" method="post">
<input type="hidden" name="CSRFToken" value="test-csrf">
<input type="hidden" name="DisabledSetting" value="ignored" disabled>
{radios}
<input type="checkbox" name="RestrictColorUsingPermissionSets" value="on" checked>
<input type="checkbox" name="deviceUser" value="copy-Color" checked>
<input type="checkbox" name="deviceUser" value="print-Color" checked>
<select name="AppDefaultColorAccess"><option value="GoodNoColor">Remove All Color</option>
<option value="BestColor" selected>Allow Color</option></select>
<input type="submit" name="FormButtonView" value="View">
<input type="submit" name="FormButtonSubmit" value="Apply"></form>"""

NOW = datetime(2026, 12, 19, 13, 0, 0)
PRINT = dict(ticket="PrintJobTicket", guid="g-1", name="IPP-JOB-0001-01", user="EXAMPLE\\PC-1$",
             status="Success", date="9:44:36 PM")
SCAN = dict(ticket="FolderJobTicket", guid="g-2", name="Scan Folder", user="Staff Example",
            status="Success", date="18 Dec, 2026 3:01:43 AM")


class JobLogTests(unittest.TestCase):
    def test_parses_hp_details_for_exact_file_type_and_sheet_count(self):
        detail_page = """<table>
<tr><td>Original Size:</td><td>A4 (210x297 mm)</td></tr>
<tr><td>File Type:</td><td>JPEG</td></tr>
<tr><td>Pages Printed:</td><td>3</td></tr>
<tr><td>Sheets Printed:</td><td>2</td></tr>
<tr><td>Resolution:</td><td>600 dpi</td></tr>
<tr><td>Unrelated:</td><td>Ignore me</td></tr>
</table>"""
        details = app.parse_job_details(detail_page)
        self.assertEqual(details["file_type"], "JPEG")
        self.assertEqual(details["page_count"], 3)
        self.assertEqual(details["sheet_count"], 2)
        self.assertIn("نوع الملف: JPEG", details["detail"])
        self.assertIn("عدد الصفحات: 3", details["detail"])
        self.assertIn("عدد الورق: 2", details["detail"])
        self.assertNotIn("Ignore me", details["detail"])

    def test_parses_hp_details_with_multiple_label_value_pairs_per_row(self):
        details = app.parse_job_details("""<table>
<tr><th>Job Name:</th><td>Scan Folder</td><th>File Type:</th><td>JPEG</td></tr>
<tr><th>Pages Printed:</th><td>3</td><th>Sheets Printed:</th><td>2</td></tr>
</table>""")
        self.assertEqual(details["file_type"], "JPEG")
        self.assertEqual(details["page_count"], 3)
        self.assertEqual(details["sheet_count"], 2)

    def test_job_details_reads_printer_details_url_by_job_id(self):
        old_base = app.BASE_URL
        requests = []

        def fake_get(opener, url, data=None):
            requests.append((url, data))
            return url, "<table><tr><td>File Type:</td><td>JPEG</td></tr></table>"

        try:
            app.BASE_URL = "https://192.168.1.55"
            with patch("app.get", side_effect=fake_get):
                details = app.job_details(object(), "<html></html>", "detail-id")
            self.assertEqual(details["file_type"], "JPEG")
            self.assertIn("/hp/device/JobLogReportDetails/Index?", requests[0][0])
            self.assertIn("id=detail-id", requests[0][0])
            self.assertIsNone(requests[0][1])
        finally:
            app.BASE_URL = old_base

    def test_color_setting_form_preserves_settings_and_changes_only_main_mode(self):
        form, selected = app.color_setting_form(color_form_html("DisableColor"))
        self.assertEqual(form["action"], "/hp/device/RestrictColor/Save")
        self.assertEqual(selected, "DisableColor")

        data = app.color_setting_post_data(form, "EnableColor")
        self.assertEqual(
            [value for name, value in data if name == "ColorAccessControlMode"],
            ["EnableColor"],
        )
        self.assertEqual(
            [value for name, value in data if name == "deviceUser"],
            ["copy-Color", "print-Color"],
        )
        self.assertEqual(dict(data)["AppDefaultColorAccess"], "BestColor")
        self.assertEqual(dict(data)["CSRFToken"], "test-csrf")
        self.assertEqual(dict(data)["FormButtonSubmit"], "Apply")
        self.assertNotIn("FormButtonView", dict(data))
        self.assertNotIn("DisabledSetting", dict(data))
        with self.assertRaises(ValueError):
            app.color_setting_post_data(form, "unrecognized")

    def test_apply_color_setting_posts_to_hp_and_verifies_the_saved_value(self):
        old_base = app.BASE_URL
        current = {"value": "DisableColor"}
        requests = []

        def fake_get(opener, url, data=None):
            requests.append((url, data))
            if data:
                current["value"] = dict(data)["ColorAccessControlMode"]
            return url, color_form_html(current["value"])

        try:
            app.BASE_URL = "https://192.168.1.55"
            with patch("app.new_printer_opener", return_value=object()), patch("app.get", side_effect=fake_get):
                self.assertEqual(app.apply_color_setting("ColorIfAllowed"), "ColorIfAllowed")
            self.assertIn("/hp/device/RestrictColor/Index", requests[0][0])
            self.assertIn("/hp/device/RestrictColor/Save", requests[1][0])
            self.assertEqual(dict(requests[1][1])["ColorAccessControlMode"], "ColorIfAllowed")
            self.assertIsNone(requests[2][1])
        finally:
            app.BASE_URL = old_base

    def test_apply_color_setting_reports_when_printer_does_not_save_change(self):
        old_base = app.BASE_URL

        def fake_get(opener, url, data=None):
            return url, color_form_html("DisableColor")

        try:
            app.BASE_URL = "https://192.168.1.55"
            with patch("app.new_printer_opener", return_value=object()), patch("app.get", side_effect=fake_get):
                with self.assertRaisesRegex(RuntimeError, "لم تؤكد تطبيق الإعداد"):
                    app.apply_color_setting("EnableColor")
        finally:
            app.BASE_URL = old_base

    def test_color_settings_page_shows_current_mode_and_global_warning(self):
        body = app.color_settings_page("DisableColor")
        self.assertIn("<title>Delton | إعدادات الألوان</title>", body)
        self.assertIn('name="mode" value="DisableColor" checked', body)
        self.assertIn("هذا إعداد عام للطابعة، وسيؤثر على كل المستخدمين", body)
        self.assertIn("هل تريد تطبيقه؟", body)

    def test_details_are_saved_and_shown_with_exact_type_and_sheet_count(self):
        old = app.DB
        with tempfile.TemporaryDirectory() as tmp:
            app.DB = os.path.join(tmp, "jobs.db")
            try:
                app.save_joblog(app.parse_joblog(page(PRINT), NOW))
                c = app.db()
                with c:
                    c.execute("UPDATE joblog SET detail='old details',file_type=NULL")
                c.close()
                extracted = {
                    "detail": "نوع الملف: JPEG · عدد الورق: 2 · عدد الصفحات: 3",
                    "file_type": "JPEG",
                    "page_count": 3,
                    "sheet_count": 2,
                }
                with patch("app.job_details", return_value=extracted):
                    app.add_details(object(), "<html></html>")
                with patch("app.words", return_value=[]), patch("app.people", return_value={}):
                    (event,) = app.query_events()
                    rendered = app.events_table([event], {})
                self.assertEqual((event[13], event[14], event[15]), ("JPEG", 3, 2))
                self.assertIn(">JPEG</span>", rendered)
                self.assertIn("2 ورقة", rendered)
                self.assertIn("عدد الصفحات: 3", rendered)
            finally:
                app.DB = old

    def test_existing_joblog_database_gets_detail_columns(self):
        old = app.DB
        with tempfile.TemporaryDirectory() as tmp:
            app.DB = os.path.join(tmp, "jobs.db")
            try:
                c = sqlite3.connect(app.DB)
                c.execute("CREATE TABLE joblog(id TEXT PRIMARY KEY, at TEXT, raw TEXT, job TEXT, user TEXT,"
                          " status TEXT, kind TEXT, detail TEXT, tries INT DEFAULT 0)")
                c.close()
                c = app.db()
                columns = {row[1] for row in c.execute("PRAGMA table_info(joblog)")}
                c.close()
                self.assertIn("file_type", columns)
                self.assertIn("page_count", columns)
                self.assertIn("sheet_count", columns)
            finally:
                app.DB = old

    def test_parses_rows_kinds_and_dates(self):
        rows = app.parse_joblog(page(PRINT, SCAN), NOW)
        self.assertEqual([r["id"] for r in rows], ["g-1", "g-2"])
        self.assertEqual([r["kind"] for r in rows], ["طباعة", "سكان"])
        self.assertEqual(rows[1]["at"], "2026-12-18 03:01:43")
        self.assertTrue(rows[1]["dated"])
        # ساعة من غير تاريخ: نختار اليوم الأقرب للوقت الحالي (الطابعة ممكن تكون متقدمة)
        self.assertEqual(rows[0]["at"], "2026-12-19 21:44:36")
        self.assertFalse(rows[0]["dated"])
        self.assertEqual(rows[0]["user"], "EXAMPLE\\PC-1$")

    def test_color_usage_report_recovers_the_two_printed_filenames(self):
        color_usage = """<table><thead>
<tr><th colspan="4"></th><th>Sides</th><th>Sheets</th></tr>
<tr><th>Date/Time</th><th>User</th><th>Job</th><th>App</th><th>Mono</th><th>Color</th><th>Total</th></tr>
</thead><tbody>
<tr><td>12/19/2026 11:16:16 PM</td><td>DELTON-EG\\DELTON-3$</td>
<td>IPP-JOB-0002-01</td><td>PXAYM2KCJAZQSKNSJDZQW6AM10 سمسرة.pdf</td><td>1</td><td>0</td><td>1</td></tr>
<tr><td>12/19/2026 9:44:36 PM</td><td>DELTON-EG\\DELTON-3$</td>
<td>IPP-JOB-0001-01</td><td>ارقام عمال ويسترن ل منى.xlsx</td><td>1</td><td>0</td><td>1</td></tr>
</tbody></table>"""
        rows = app.parse(color_usage)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][3], "PXAYM2KCJAZQSKNSJDZQW6AM10 سمسرة.pdf")
        self.assertEqual(rows[1][3], "ارقام عمال ويسترن ل منى.xlsx")

        old = app.DB
        with tempfile.TemporaryDirectory() as tmp:
            app.DB = os.path.join(tmp, "jobs.db")
            try:
                events = app.parse_joblog(page(
                    dict(PRINT, guid="g-2", name="IPP-JOB-0002-01", date="19 Dec, 2026 11:16:16 PM"),
                    dict(PRINT, guid="g-3", name="IPP-JOB-0001-01", date="19 Dec, 2026 9:44:36 PM"),
                ), NOW)
                app.save_joblog(events)
                app.save(rows)
                with patch("app.words", return_value=[]), patch("app.people", return_value={}):
                    found = {event[2]: event[6] for event in app.query_events()}
                self.assertEqual(found["IPP-JOB-0002-01"], "PXAYM2KCJAZQSKNSJDZQW6AM10 سمسرة.pdf")
                self.assertEqual(found["IPP-JOB-0001-01"], "ارقام عمال ويسترن ل منى.xlsx")
            finally:
                app.DB = old

    def test_twelve_oclock_and_bad_dates(self):
        self.assertEqual(app.parse_when("2:05:00 AM", NOW)[0], datetime(2026, 12, 19, 2, 5, 0))
        self.assertEqual(app.parse_when("12:05:00 PM", NOW)[0], datetime(2026, 12, 19, 12, 5, 0))
        late = datetime(2026, 12, 19, 0, 5, 0)
        self.assertEqual(app.parse_when("11:55:00 PM", late)[0], datetime(2026, 12, 18, 23, 55, 0))
        self.assertEqual(app.parse_when("12:10:00 AM", late)[0], datetime(2026, 12, 19, 0, 10, 0))
        self.assertEqual(app.parse_when("garbage", NOW), (None, False))
        self.assertEqual(app.parse_when("31 Feb, 2026 1:00:00 AM", NOW), (None, False))
        self.assertEqual(app.parse_joblog("<html>no table</html>"), [])

    def test_save_is_idempotent_and_updates_status(self):
        old = app.DB
        with tempfile.TemporaryDirectory() as tmp:
            app.DB = os.path.join(tmp, "jobs.db")
            try:
                rows = app.parse_joblog(page(PRINT, SCAN), NOW)
                self.assertEqual(app.save_joblog(rows), 2)
                self.assertEqual(app.save_joblog(rows), 0)
                rows[0]["status"] = "Failed"
                app.save_joblog(rows)
                with patch("app.words", return_value=[]), patch("app.people", return_value={}):
                    found = app.query_events()
                    self.assertEqual(len(found), 2)
                    self.assertEqual({e[3] for e in found}, {"Success", "Failed"})
                    self.assertEqual([e[4] for e in app.query_events("سكان")], ["سكان"])
                    self.assertEqual(len(app.query_events("", "2026-12-18", "2026-12-19")), 2)
                    self.assertEqual(len(app.query_events("", "2026-12-18", "2026-12-18")), 1)
                    self.assertEqual(len(app.query_events("", "2026-12-17", "2026-12-17")), 0)
            finally:
                app.DB = old

    def test_matches_color_usage_row_and_maps_person(self):
        old = app.DB
        with tempfile.TemporaryDirectory() as tmp:
            app.DB = os.path.join(tmp, "jobs.db")
            try:
                app.save_joblog(app.parse_joblog(page(dict(PRINT, date="18 Dec, 2026 9:44:40 PM")), NOW))
                app.save([("2026-12-18 21:44:36", "EXAMPLE\\PC-1$", "IPP-JOB-0001-01", "تقرير.pdf", 1, 0, 2)])
                names = {"pc-1$": "أحمد"}
                with patch("app.words", return_value=[]), patch("app.people", return_value=names):
                    (event,) = app.query_events()
                    self.assertEqual(event[6], "تقرير.pdf")
                    self.assertEqual(event[9], 2)
                    self.assertEqual(app.display_user(event[1], names), "أحمد (PC-1$)")
                    self.assertEqual(len(app.query_events("أحمد")), 1)
                    self.assertEqual(len(app.query_events("سارة")), 0)
                    self.assertEqual(len(app.query_events("", selected_file_type="pdf")), 1)
                    self.assertEqual(len(app.query_events("", selected_file_type="excel")), 0)
            finally:
                app.DB = old

    def test_manual_label_works_without_color_usage_and_file_types_are_detected(self):
        old = app.DB
        with tempfile.TemporaryDirectory() as tmp:
            app.DB = os.path.join(tmp, "jobs.db")
            try:
                app.save_joblog(app.parse_joblog(page(dict(PRINT, date="18 Dec, 2026 9:44:36 PM")), NOW))
                with patch("app.words", return_value=[]), patch("app.people", return_value={}):
                    (event,) = app.query_events()
                    self.assertEqual(event[10], app.LABELS[2])
                    app.mark(event[12], app.LABELS[1])
                    self.assertEqual(app.query_events()[0][10], app.LABELS[1])
                    self.assertEqual(len(app.query_events(app.LABELS[1])), 1)
                    self.assertIn("09:44:36 PM", app.display_time(event[0]))
                self.assertEqual(app.file_type("report.PDF"), "pdf")
                self.assertEqual(app.file_type("budget.xlsx"), "excel")
                self.assertEqual(app.file_type("letter.docx"), "word")
                self.assertEqual(app.file_type("Scan Folder"), "unknown")
                self.assertEqual(app.FILE_TYPES[app.file_type("Scan Folder")], "غير محدد")
                self.assertEqual(app.file_type("archive.xyz"), "other")
            finally:
                app.DB = old

    def test_login_is_not_repeated_when_logged_in_and_page_is_empty(self):
        calls = []
        def fake_get(opener, url, data=None):
            calls.append((url, data))
            return url, "<html>empty</html>"
        app.LOGGED["ok"] = True
        with patch("app.get", fake_get), patch("app.PASSWORD", "x"):
            self.assertEqual(app.fetch(None, "https://p/x", app.parse_joblog), ([], "<html>empty</html>"))
        self.assertEqual(len(calls), 1)
        app.LOGGED["ok"] = False

    def test_csv_does_not_quote_empty_cells_but_guards_formulas(self):
        import threading, urllib.request
        from http.server import ThreadingHTTPServer
        old, old_port = app.DB, app.PORT
        with tempfile.TemporaryDirectory() as tmp:
            app.DB = os.path.join(tmp, "jobs.db")
            server = ThreadingHTTPServer(("127.0.0.1", 0), app.Web)
            app.PORT = server.server_port
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                app.save_joblog(app.parse_joblog(page(dict(PRINT, name="=cmd", date="18 Dec, 2026 9:44:40 PM")), NOW))
                with patch("app.people", return_value={}):
                    token = "csv-test-session"
                    app.SESSIONS.add(token)
                    request = urllib.request.Request(
                        f"http://127.0.0.1:{app.PORT}/csv",
                        headers={"Cookie": f"tp_session={token}"},
                    )
                    data = urllib.request.urlopen(request).read().decode("utf-8-sig")
                self.assertIn("'=cmd", data)
                self.assertNotIn("'\n", data)
                self.assertNotIn(",',", data)
            finally:
                app.SESSIONS.discard("csv-test-session")
                server.shutdown(); server.server_close(); app.DB, app.PORT = old, old_port


class PrinterConnectionTests(unittest.TestCase):
    def test_normalizes_printer_address_to_joblog_page(self):
        self.assertEqual(
            app.normalize_printer_url("192.168.1.55"),
            "https://192.168.1.55/hp/device/JobLogReport/Edit?jsAnchor=JobLogReportViewSectionId",
        )
        supplied = "https://192.168.1.55/hp/device/JobLogReport/Edit?jsAnchor=JobLogReportViewSectionId"
        self.assertEqual(app.normalize_printer_url(supplied), supplied)
        with self.assertRaises(ValueError):
            app.normalize_printer_url("ftp://192.168.1.55")

    def test_login_accepts_only_ip_addresses_for_printer_hosts(self):
        self.assertEqual(app.normalize_printer_ip("192.168.1.55"), "https://192.168.1.55")
        self.assertEqual(app.normalize_printer_ip("2001:db8::1"), "https://[2001:db8::1]")
        with self.assertRaises(ValueError):
            app.normalize_printer_ip("printer.local")
        with self.assertRaises(ValueError):
            app.normalize_printer_ip("https://192.168.1.55")

    def test_login_page_requests_printer_ip_and_password(self):
        body = app.login_page()
        self.assertIn('name="printer_ip"', body)
        self.assertIn('name="password"', body)
        self.assertIn('value="192.168.1.55"', body)
        self.assertNotIn('name="printer_url"', body)
        self.assertNotIn('name="color_url"', body)

    def test_connect_printer_builds_joblog_and_color_urls_from_ip(self):
        old = (
            app.BASE_URL, app.JOBLOG_URL, app.LOG_URL, app.JOBLOG_ALT, app.PASSWORD,
            app.status, app.LOGGED["ok"], app.POLL_WAKE.is_set(),
        )
        try:
            with patch("app.authenticate_printer", return_value=(object(), [], "")) as authenticate, \
                    patch("app.save_joblog", return_value=0), patch("app.start_polling"):
                app.connect_printer("10.0.0.55", "example-password")
            authenticate.assert_called_once_with("example-password")
            self.assertEqual(app.BASE_URL, "https://10.0.0.55")
            self.assertEqual(app.JOBLOG_URL, "https://10.0.0.55" + app.DEFAULT_JOBLOG_PATH)
            self.assertEqual(app.LOG_URL, "https://10.0.0.55" + app.DEFAULT_COLOR_USAGE_PATH)
            self.assertEqual(app.JOBLOG_ALT, "https://10.0.0.55/hp/device/JobLogReport/Index")
        finally:
            (
                app.BASE_URL, app.JOBLOG_URL, app.LOG_URL, app.JOBLOG_ALT, app.PASSWORD,
                app.status, app.LOGGED["ok"], wake_was_set,
            ) = old
            app.POLL_WAKE.set() if wake_was_set else app.POLL_WAKE.clear()

    def test_printer_login_submits_password_then_reads_joblog(self):
        old = (app.PASSWORD, app.BASE_URL, app.JOBLOG_URL, app.LOGGED["ok"])
        login = ('<form action="/hp/device/SignIn/Submit">'
                 '<input name="UserName" value="Administrator">'
                 '<input type="password" name="Password"><button name="SignIn" value="Sign In">Sign In</button></form>')
        protected = page(PRINT)
        calls = []

        def fake_get(opener, url, data=None):
            calls.append((url, data))
            if data:
                return url, "<html>Signed in</html>"
            if len(calls) == 1:
                return url, login
            return url, protected

        try:
            app.BASE_URL = "https://192.168.1.55"
            app.JOBLOG_URL = app.BASE_URL + "/hp/device/JobLogReport/Edit"
            with patch("app.new_printer_opener", return_value=object()), patch("app.get", side_effect=fake_get):
                _, events, _ = app.authenticate_printer("example-password")
            self.assertEqual(len(events), 1)
            self.assertEqual(calls[0][1], None)
            self.assertEqual(calls[1][1]["Password"], "example-password")
            self.assertEqual(calls[1][1]["UserName"], "Administrator")
        finally:
            app.PASSWORD, app.BASE_URL, app.JOBLOG_URL, app.LOGGED["ok"] = old

    def test_printer_rejected_password_does_not_authenticate(self):
        old = (app.PASSWORD, app.BASE_URL, app.JOBLOG_URL, app.LOGGED["ok"])
        login = '<form action="/signin"><input type="password" name="Password"></form>'

        def fake_get(opener, url, data=None):
            return url, login

        try:
            app.BASE_URL = "https://192.168.1.55"
            app.JOBLOG_URL = app.BASE_URL + "/hp/device/JobLogReport/Edit"
            with patch("app.new_printer_opener", return_value=object()), patch("app.get", side_effect=fake_get):
                with self.assertRaises(PermissionError):
                    app.authenticate_printer("wrong-password")
            self.assertFalse(app.LOGGED["ok"])
        finally:
            app.PASSWORD, app.BASE_URL, app.JOBLOG_URL, app.LOGGED["ok"] = old

    def test_login_endpoint_creates_authenticated_session_without_echoing_password(self):
        import threading
        import urllib.parse
        import urllib.request
        from http.server import ThreadingHTTPServer

        old = (app.DB, app.PORT, app.status)
        existing_sessions = set(app.SESSIONS)
        with tempfile.TemporaryDirectory() as tmp:
            app.DB = os.path.join(tmp, "jobs.db")
            server = ThreadingHTTPServer(("127.0.0.1", 0), app.Web)
            app.PORT = server.server_port
            threading.Thread(target=server.serve_forever, daemon=True).start()
            secret = "password&with=symbols"
            target = f"http://127.0.0.1:{app.PORT}/login"
            data = urllib.parse.urlencode({"printer_ip": "192.168.1.55", "password": secret}).encode()
            request = urllib.request.Request(
                target, data=data, headers={"Origin": f"http://127.0.0.1:{app.PORT}"}, method="POST"
            )
            try:
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{app.PORT}/")
                except urllib.error.HTTPError as unauthorized:
                    self.assertEqual(unauthorized.code, 401)
                    self.assertIn('name="password"', unauthorized.read().decode())
                    unauthorized.close()
                class NoRedirect(urllib.request.HTTPRedirectHandler):
                    def redirect_request(self, req, fp, code, msg, headers, newurl):
                        return None

                no_redirect = urllib.request.build_opener(NoRedirect())
                with patch("app.connect_printer") as connect:
                    try:
                        no_redirect.open(request)
                    except urllib.error.HTTPError as redirect:
                        self.assertEqual(redirect.code, 303)
                        body = redirect.read().decode()
                        cookie = redirect.headers["Set-Cookie"]
                        redirect.close()
                self.assertNotIn(secret, body)
                connect.assert_called_once_with("192.168.1.55", secret)
                token = cookie.split("tp_session=", 1)[1].split(";", 1)[0]
                self.assertIn(token, app.SESSIONS)
                home = urllib.request.Request(
                    f"http://127.0.0.1:{app.PORT}/",
                    headers={"Cookie": f"tp_session={token}"},
                )
                self.assertIn("تطبيق", urllib.request.urlopen(home).read().decode())
            finally:
                server.shutdown()
                server.server_close()
                app.SESSIONS.difference_update(set(app.SESSIONS) - existing_sessions)
                app.DB, app.PORT, app.status = old

    def test_legacy_connect_route_ignores_submitted_printer_urls(self):
        import threading
        import urllib.parse
        import urllib.request
        from http.server import ThreadingHTTPServer

        old_port = app.PORT
        existing_sessions = set(app.SESSIONS)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.Web)
        app.PORT = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        request = urllib.request.Request(
            f"http://127.0.0.1:{app.PORT}/connect",
            data=urllib.parse.urlencode({
                "printer_ip": "192.168.1.55",
                "printer_url": "https://attacker.example/",
                "color_url": "https://attacker.example/data",
                "password": "printer-password",
            }).encode(),
            headers={"Origin": f"http://127.0.0.1:{app.PORT}"},
            method="POST",
        )
        try:
            with patch("app.connect_printer") as connect:
                try:
                    urllib.request.build_opener(NoRedirect()).open(request)
                except urllib.error.HTTPError as response:
                    self.assertEqual(response.code, 303)
                    response.close()
            connect.assert_called_once_with("192.168.1.55", "printer-password")
        finally:
            app.SESSIONS.difference_update(set(app.SESSIONS) - existing_sessions)
            server.shutdown()
            server.server_close()
            app.PORT = old_port


class ColorSettingsWebTests(unittest.TestCase):
    def test_color_settings_routes_require_login_and_apply_selected_value(self):
        import threading
        import urllib.parse
        import urllib.request
        from http.server import ThreadingHTTPServer

        old_port = app.PORT
        old_sessions = set(app.SESSIONS)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.Web)
        app.PORT = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()
        token = "color-settings-test-session"
        app.SESSIONS.add(token)
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            try:
                urllib.request.urlopen(f"{base}/color-settings")
            except urllib.error.HTTPError as response:
                self.assertEqual(response.code, 401)
                response.close()

            request = urllib.request.Request(
                f"{base}/color-settings",
                headers={"Cookie": f"tp_session={token}"},
            )
            with patch("app.read_color_setting", return_value="DisableColor"):
                page_body = urllib.request.urlopen(request).read().decode()
            self.assertIn("Main Color Setting", page_body)
            self.assertIn('value="DisableColor" checked', page_body)

            post = urllib.request.Request(
                f"{base}/color-settings",
                data=urllib.parse.urlencode({"mode": "EnableColor"}).encode(),
                headers={
                    "Cookie": f"tp_session={token}",
                    "Origin": base,
                },
                method="POST",
            )
            with patch("app.apply_color_setting", side_effect=lambda value: value) as apply:
                result = urllib.request.urlopen(post).read().decode()
            apply.assert_called_once_with("EnableColor")
            self.assertIn("تم تطبيق الإعداد وتأكيده من الطابعة", result)
            self.assertIn('value="EnableColor" checked', result)
        finally:
            app.SESSIONS.difference_update(set(app.SESSIONS) - old_sessions)
            server.shutdown()
            server.server_close()
            app.PORT = old_port


if __name__ == "__main__":
    unittest.main()
