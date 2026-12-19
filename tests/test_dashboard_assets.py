import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

import app


class DashboardAssetTests(unittest.TestCase):
    def setUp(self):
        self.old_port = app.PORT
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Web)
        app.PORT = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        app.PORT = self.old_port

    def test_company_logo_is_served_locally(self):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}/assets/delton-logo.png"
        )
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "image/png")
            self.assertTrue(response.read().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_favicon_request_returns_the_local_brand_icon(self):
        request = urllib.request.Request(f"http://127.0.0.1:{self.server.server_port}/favicon.ico")
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "image/png")
            self.assertTrue(response.read().startswith(b"\x89PNG\r\n\x1a\n"))


if __name__ == "__main__":
    unittest.main()
