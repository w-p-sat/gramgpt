import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import local_services
from local_services import HOST, check_ports, healthy, request_stop, supervise


FAKE_SERVICE = """
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"status":"healthy"}')

port, marker = int(sys.argv[1]), Path(sys.argv[2])
with HTTPServer(("127.0.0.1", port), Handler) as service:
    service.timeout = 0.1
    while not marker.exists():
        service.handle_request()
Path(f"closed-{port}").write_text("ok")
"""


CRASHING_SERVICE = FAKE_SERVICE.replace("""    while not marker.exists():
        service.handle_request()""", """    crashed, trigger = Path(f"crashed-{port}"), Path(f"crash-{port}")
    while not marker.exists():
        service.handle_request()
        if trigger.exists() and not crashed.exists():
            crashed.write_text("1")
            sys.exit(3)""")


class LocalServiceTests(unittest.TestCase):
    def test_detects_occupied_port(self):
        with socket.socket() as held:
            held.bind((HOST, 0))
            held.listen()
            with self.assertRaisesRegex(RuntimeError, str(held.getsockname()[1])):
                check_ports([held.getsockname()[1]])

    def test_ready_stop_and_restart_both_children(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "fixture.py"
            fixture.write_text(FAKE_SERVICE)
            runtime = root / "runtime"
            with socket.socket() as first, socket.socket() as second:
                first.bind((HOST, 0))
                second.bind((HOST, 0))
                current = {first.getsockname()[1]: "/api/health", second.getsockname()[1]: "/"}
            calls = [([sys.executable, str(fixture), str(port)], root) for port in current]
            failures = []

            def run():
                try:
                    supervise(runtime, calls, current, startup_timeout=6, shutdown_timeout=4)
                except Exception as exc:
                    failures.append(exc)

            for _ in range(2):
                thread = threading.Thread(target=run)
                thread.start()
                try:
                    deadline = time.monotonic() + 6
                    while not all(healthy(port, path) for port, path in current.items()):
                        self.assertLess(time.monotonic(), deadline, failures)
                        time.sleep(0.1)
                finally:
                    request_stop(runtime, timeout=6)
                    thread.join(timeout=6)
                self.assertFalse(thread.is_alive())
                self.assertEqual(failures, [])
                for port in current:
                    acknowledgement = root / f"closed-{port}"
                    self.assertTrue(acknowledgement.exists())
                    acknowledgement.unlink()

class WatchdogTests(unittest.TestCase):
    def test_crashed_service_is_restarted_after_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "fixture.py"
            fixture.write_text(CRASHING_SERVICE)
            runtime = root / "runtime"
            with socket.socket() as probe:
                probe.bind((HOST, 0))
                port = probe.getsockname()[1]
            failures = []

            def run():
                try:
                    supervise(runtime, [([sys.executable, str(fixture), str(port)], root)], {port: "/api/health"},
                              startup_timeout=6, shutdown_timeout=4, watch_interval=0.2)
                except Exception as exc:
                    failures.append(exc)

            announced = threading.Event()
            printer = mock.patch.object(local_services, "print", create=True,
                                        side_effect=lambda *args, **kwargs: announced.set())
            printer.start()
            self.addCleanup(printer.stop)
            thread = threading.Thread(target=run)
            thread.start()
            try:
                self.assertTrue(announced.wait(10), failures)
                (root / f"crash-{port}").write_text("1")
                deadline = time.monotonic() + 15
                while not (root / f"crashed-{port}").exists() or not healthy(port, "/api/health"):
                    self.assertLess(time.monotonic(), deadline, failures)
                    time.sleep(0.1)
                self.assertEqual(failures, [])
            finally:
                request_stop(runtime, timeout=6)
                thread.join(timeout=6)
            self.assertFalse(thread.is_alive())
            self.assertEqual(failures, [])



class EventLoopStallTests(unittest.TestCase):
    def test_blocked_event_loop_writes_thread_stacks_once(self):
        import asyncio
        from tempfile import TemporaryDirectory

        async def blocked_handler():
            local_services.watch_event_loop(asyncio.get_running_loop(), Path(directory), limit=0.3, interval=0.1)
            await asyncio.sleep(0.3)
            time.sleep(1.2)  # synchronous work inside the loop, as a blocking handler would do
            await asyncio.sleep(0.3)

        with TemporaryDirectory() as directory, mock.patch.object(local_services, "log"):
            asyncio.run(blocked_handler())
            dumps = list(Path(directory).glob("backend-stall-*.log"))
            self.assertEqual(len(dumps), 1)
            text = dumps[0].read_text(encoding="utf-8")
            self.assertIn("Event loop silent", text)
            self.assertIn("blocked_handler", text)


@unittest.skipUnless(sys.platform == "win32", "Proactor event loop is Windows-only")
class ClientAbortTests(unittest.TestCase):
    def serve_after_aborted_accept(self, resilient):
        import asyncio

        async def scenario():
            loop = asyncio.get_running_loop()
            real = loop._proactor.accept
            failed = []

            def aborted_once(listener):
                if not failed:
                    failed.append(True)
                    future = loop.create_future()
                    future.set_exception(OSError(22, "The specified network name is no longer available", None, 64))
                    return future
                return real(listener)

            loop._proactor.accept = aborted_once
            if resilient:
                local_services.keep_accepting(loop)
            server = await asyncio.start_server(lambda reader, writer: writer.close(), HOST, 0)
            port = server.sockets[0].getsockname()[1]
            await asyncio.sleep(0.2)
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(HOST, port), 3)
                writer.close()
                return True
            except OSError:
                return False
            finally:
                server.close()

        loop = asyncio.ProactorEventLoop()
        loop.set_exception_handler(lambda *_: None)
        try:
            return loop.run_until_complete(scenario())
        finally:
            loop.close()

    def test_listener_survives_a_client_that_dropped_before_accept(self):
        self.assertFalse(self.serve_after_aborted_accept(resilient=False))
        self.assertTrue(self.serve_after_aborted_accept(resilient=True))
