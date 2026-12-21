import os, sys, tempfile, unittest
from datetime import datetime
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app

DETAIL = ("الوجهة: \\\\Server\\shared\\Scan Folder (Success) · نوع الملف: PDF · "
          "بدأت: 20 Dec, 2026 8:40:01 PM · اكتملت: 20 Dec, 2026 8:41:48 PM")

class ScanNames(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db, self.old_dirs = app.DB, app.SCAN_DIRS
        app.DB = os.path.join(self.tmp.name, "jobs.db")
        app.SCAN_DIRS = [self.tmp.name]
        self.old_folders = app.SCAN_FOLDERS
        app.SCAN_FOLDERS = {self.tmp.name: None}
        c = app.db()
        with c:
            c.execute("INSERT INTO joblog(id,at,raw,job,user,status,kind,detail) VALUES(?,?,?,?,?,?,?,?)",
                      ("g1", "2026-12-20 20:41:48", "", "Scan Folder", "Staff", "Success", "سكان", DETAIL))
        c.close()

    def tearDown(self):
        app.DB, app.SCAN_DIRS, app.SCAN_FOLDERS = self.old_db, self.old_dirs, self.old_folders
        self.tmp.cleanup()

    def touch(self, name, when):
        path = os.path.join(self.tmp.name, name)
        open(path, "w").close()
        ts = when.timestamp(); os.utime(path, (ts, ts))

    def test_parses_destination_and_times(self):
        self.assertEqual(app.detail_destination(DETAIL), "\\\\Server\\shared\\Scan Folder")
        self.assertEqual(app.detail_times(DETAIL)[1], datetime(2026, 12, 20, 20, 41, 48))

    def test_matches_file_by_time_and_shows_it(self):
        self.touch("contract.pdf", datetime(2026, 12, 20, 20, 41, 50))
        self.touch("old.pdf", datetime(2026, 12, 20, 10, 0, 0))
        self.assertEqual(app.match_scan_files(now=datetime(2026, 12, 20, 21, 0), days=3650), 1)
        self.assertEqual(app.query_events("سكان")[0][6], "contract.pdf")

    def test_reads_file_name_from_printer_details(self):
        html = "<table><tr><td>File Name</td><td>invoice_77.pdf</td></tr></table>"
        self.assertEqual(app.parse_job_details(html)["file_name"], "invoice_77.pdf")

    def test_name_kept_after_file_is_cut(self):
        self.touch("cut_me.pdf", datetime(2026, 12, 20, 20, 41, 49))
        app.record_scan_folders(days=3650)          # المراقب شاف الملف
        os.remove(os.path.join(self.tmp.name, "cut_me.pdf"))   # حد عمله cut قبل ما التفاصيل توصل
        self.assertEqual(app.match_scan_files(now=datetime(2026, 12, 20, 21, 0), days=3650), 1)
        row = app.query_events("سكان")[0]
        self.assertEqual(row[6], "cut_me.pdf")
        self.assertIn("اتنقل أو اتمسح", row[5])



class SessionRecovery(unittest.TestCase):
    def test_http_500_signs_in_again_and_retries(self):
        import urllib.error
        calls = []
        def fake_get(opener, url, data=None):
            calls.append(url)
            if len(calls) == 1:
                raise urllib.error.HTTPError(url, 500, "err", {}, None)
            return url, "<table></table>"
        old = (app.get, app.sign_in, app.PASSWORD)
        app.get, app.PASSWORD = fake_get, "x"
        app.sign_in = lambda opener, url, text: calls.append("sign_in")
        try:
            rows, _ = app.fetch(None, "https://p/hp/device/JobLogReport/Index", lambda t: ["ok"])
        finally:
            app.get, app.sign_in, app.PASSWORD = old
        self.assertEqual(rows, ["ok"])
        self.assertEqual(calls[1], "sign_in")


if __name__ == "__main__":
    unittest.main()
