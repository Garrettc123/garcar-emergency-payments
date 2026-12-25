"""Loopback-only HTTP transport regression tests; no provider requests."""
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request

from fulfillment_transport import open_no_redirect


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.received = []
        received = self.received

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                received.append((self.path, self.headers.get('Authorization'), body))
                if self.path.startswith('/redirect/'):
                    self.send_response(int(self.path.rsplit('/', 1)[1]))
                    self.send_header('Location', '/other')
                else:
                    self.send_response(202)
                self.send_header('Content-Length', '0')
                self.end_headers()

            def do_GET(self):
                received.append((self.path, self.headers.get('Authorization'), b''))
                self.send_response(202)
                self.send_header('Content-Length', '0')
                self.end_headers()

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 3)
        self.addCleanup(self.server.shutdown)
        self.base = 'http://127.0.0.1:' + str(self.server.server_port)

    def request(self, path):
        return Request(self.base + path, data=b'{}', method='POST',
                       headers={'Authorization': 'Bearer local-fixture-only'})

    def test_direct_acknowledgment(self):
        with open_no_redirect(self.request('/direct'), timeout=3) as response:
            self.assertEqual(response.status, 202)
        self.assertEqual(self.received, [('/direct', 'Bearer local-fixture-only', b'{}')])

    def test_redirects_never_send_second_request(self):
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                self.received.clear()
                with self.assertRaises(HTTPError) as exc:
                    open_no_redirect(self.request('/redirect/' + str(code)), timeout=3)
                self.assertEqual(exc.exception.code, code)
                exc.exception.close()
                self.assertEqual(self.received, [('/redirect/' + str(code), 'Bearer local-fixture-only', b'{}')])
