import base64
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from http.client import HTTPConnection
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app import (DEFAULT_PASSWORD, DEFAULTS, LAST_STAMP, MUSIC, SCREEN, ControlServer, Library, Playback,
                 load_password, make_server)


class SlideshowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.lib = Library(Path(self.temp.name))
        # The tests do not depend on this computer's clock service; the clock tests choose their own answer.
        clock = patch("app.clock_synced", return_value=True)
        clock.start()
        self.addCleanup(clock.stop)

    def start(self, password="test"):
        server = make_server(("127.0.0.1", 0), self.lib, password)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_port}"

    def status(self, request):
        try:
            with urlopen(request, timeout=3) as response:
                return response.status
        except HTTPError as error:
            error.close()
            return error.code

    def raw(self, server, method, path, body=None, headers=None):
        """One request without following redirects: (status, headers, body)."""
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def test_sign_in_card_routes(self):
        server, base = self.start()
        from app import apply_remote_key
        apply_remote_key(server, "Right1234", "00" * 32)
        post = {"X-Slideshow": "1", "Content-Type": "application/json"}
        # The page itself is open: it shows the sign-in card. No browser password box.
        for path in ("/", "/phone/"):
            code, _, body = self.raw(server, "GET", path)
            self.assertEqual(code, 200)
            self.assertIn(b"BK Pi Slideshow", body)
        code, headers, _ = self.raw(server, "GET", "/state")
        self.assertEqual(code, 401)
        self.assertIsNone(headers["WWW-Authenticate"])
        code, headers, body = self.raw(server, "GET", "/icon.svg")
        self.assertEqual((code, headers["Content-Type"]), (200, "image/svg+xml"))
        self.assertTrue(body.startswith(b"<svg"))
        # Sign-in needs the page's header, so another site cannot post a form here.
        code, _, _ = self.raw(server, "POST", "/login", b'{"password":"test"}', {"Content-Type": "application/json"})
        self.assertEqual(code, 403)
        code, _, body = self.raw(server, "POST", "/login", b'{"password":"nope"}', post)
        self.assertEqual((code, json.loads(body)["error"]), (403, "That password is not right."))
        code, headers, _ = self.raw(server, "POST", "/login", b'{"password":"test"}', post)
        self.assertEqual(code, 200)
        admin = headers["Set-Cookie"]
        self.assertTrue(admin.startswith("bk_session=") and "HttpOnly" in admin and "SameSite=Strict" in admin)
        admin = {"Cookie": admin.split(";")[0]}
        code, _, body = self.raw(server, "GET", "/state", headers=admin)
        self.assertEqual((code, json.loads(body)["role"]), (200, "admin"))
        code, _, body = self.raw(server, "POST", "/remote-login", b'{"key":"Wrong9999"}', post)
        self.assertEqual((code, json.loads(body)["error"]), (403, "That key is not right."))
        code, headers, _ = self.raw(server, "POST", "/remote-login", b'{"key":"Right1234"}', post)
        remote = headers["Set-Cookie"]
        self.assertTrue(code == 200 and remote.startswith("bk_remote=") and "SameSite=Lax" in remote)
        remote = {"Cookie": remote.split(";")[0]}
        code, _, body = self.raw(server, "GET", "/state", headers=remote)
        state = json.loads(body)
        self.assertEqual((code, state["role"], state["default_password"], state["net_pending"]), (200, "remote", False, None))
        code, _, body = self.raw(server, "POST", "/settings", b"{}", {**post, **remote})
        self.assertEqual(code, 403)
        self.assertIn(b"player password", body)
        code, headers, _ = self.raw(server, "POST", "/logout", b"", post)
        cleared = headers.get_all("Set-Cookie")
        self.assertEqual(sorted(line.split("=")[0] for line in cleared), ["bk_remote", "bk_session"])
        self.assertTrue(all("Max-Age=0" in line for line in cleared))

    def sign_in_as_admin(self, server, password="test"):
        post = {"X-Slideshow": "1", "Content-Type": "application/json"}
        code, headers, _ = self.raw(server, "POST", "/login", json.dumps({"password": password}).encode(), post)
        self.assertEqual(code, 200)
        return {"Cookie": headers["Set-Cookie"].split(";")[0]}

    def test_signing_out_ends_that_session_on_the_pi(self):
        server, base = self.start()
        post = {"X-Slideshow": "1", "Content-Type": "application/json"}
        state = lambda target, cookie: self.raw(target, "GET", "/state", headers=cookie)[0]
        first, second = self.sign_in_as_admin(server), self.sign_in_as_admin(server)
        self.assertNotEqual(first, second)
        self.assertEqual((state(server, first), state(server, second)), (200, 200))
        saved = (self.lib.root / "sessions.json").read_text()  # only hashes are kept, never the cookie values
        for cookie in (first, second):
            self.assertNotIn(cookie["Cookie"].split("=", 1)[1], saved)
        code, headers, _ = self.raw(server, "POST", "/logout", b"", {**post, **first})
        self.assertEqual(code, 200)
        self.assertTrue(all("Max-Age=0" in line for line in headers.get_all("Set-Cookie")))
        self.assertEqual((state(server, first), state(server, second)), (401, 200))
        # After a restart the other browser is still signed in and the one that signed out is still out.
        again, _ = self.start()
        self.assertEqual((state(again, first), state(again, second)), (401, 200))
        # A password changed by hand in the password file ends every session.
        other, _ = self.start("a different password")
        self.assertEqual(state(other, second), 401)

    def test_a_new_remote_key_signs_out_the_other_browsers(self):
        server, base = self.start()
        post = {"X-Slideshow": "1", "Content-Type": "application/json"}
        mine, other = self.sign_in_as_admin(server), self.sign_in_as_admin(server)
        code, headers, _ = self.raw(server, "POST", "/remote-key", b'{"random":true}', {**post, **mine})
        self.assertEqual(code, 200)
        fresh = {"Cookie": headers["Set-Cookie"].split(";")[0]}
        states = [self.raw(server, "GET", "/state", headers=cookie)[0] for cookie in (fresh, mine, other)]
        self.assertEqual(states, [200, 401, 401])
        # Saving the same key again keeps every session, and this browser keeps its own.
        key = json.loads(self.raw(server, "GET", "/remote", headers=fresh)[2])["key"]
        code, headers, _ = self.raw(server, "POST", "/remote-key", json.dumps({"key": key}).encode(), {**post, **fresh})
        self.assertEqual((code, headers["Set-Cookie"].split(";")[0]), (200, fresh["Cookie"]))

    def test_many_sign_ins_keep_only_the_newest_sessions(self):
        server, base = self.start()
        cookies = [self.sign_in_as_admin(server) for _ in range(ControlServer.SESSION_LIMIT + 1)]
        self.assertEqual(self.raw(server, "GET", "/state", headers=cookies[0])[0], 401)
        self.assertEqual(self.raw(server, "GET", "/state", headers=cookies[-1])[0], 200)

    def test_phone_address_without_the_slash_goes_to_the_phone_page(self):
        server, base = self.start()
        for asked, wanted in [("/phone", "/phone/"), ("/phone?k=Right1234", "/phone/?k=Right1234")]:
            code, headers, _ = self.raw(server, "GET", asked)
            self.assertEqual((code, headers["Location"]), (303, wanted))
            self.assertIsNone(headers["Set-Cookie"])

    def test_key_links_set_the_remote_cookie_and_drop_the_key(self):
        server, base = self.start()
        from app import apply_remote_key
        apply_remote_key(server, "Right1234", "00" * 32)
        for path in ("/phone/", "/"):
            code, headers, _ = self.raw(server, "GET", path + "?k=Right1234")
            self.assertEqual((code, headers["Location"]), (303, path))
            self.assertTrue(headers["Set-Cookie"].startswith("bk_remote="))
        code, headers, _ = self.raw(server, "GET", "/?k=Wrong0000")
        self.assertEqual((code, headers["Location"], headers["Set-Cookie"]), (303, "/phone/#wrong-key", None))

    def test_network_change_follows_to_the_new_address(self):
        server, base = self.start()
        auth = {"Authorization": "Basic " + base64.b64encode(b"image:test").decode(), "X-Slideshow": "1"}
        change = json.dumps({"action": "net-set", "args": ["uuid-1", "manual", "192.168.1.50/24", "192.168.1.1", "192.168.1.1"]})
        with patch("app.network_action", return_value={"ok": True}) as helper:
            code, _, body = self.raw(server, "POST", "/network/action", change, auth)
            result = json.loads(body)
            self.assertEqual(code, 200)
            self.assertEqual(result["goTo"], f"http://192.168.1.50:{server.server_port}/")
            code, _, body = self.raw(server, "GET", "/state", headers=auth)
            pending = json.loads(body)["net_pending"]
            self.assertEqual((pending["method"], pending["address"]), ("manual", "192.168.1.50"))
            self.assertGreater(pending["left"], 170)
            # The page at the new address is signed in by the one-time link, once.
            code, headers, _ = self.raw(server, "GET", "/?follow=" + result["follow"])
            self.assertEqual((code, headers["Location"]), (303, "/"))
            self.assertTrue(headers["Set-Cookie"].startswith("bk_session="))
            cookie = {"Cookie": headers["Set-Cookie"].split(";")[0], "X-Slideshow": "1"}
            code, headers, _ = self.raw(server, "GET", "/?follow=" + result["follow"])
            self.assertEqual((code, headers["Set-Cookie"]), (303, None))
            code, _, _ = self.raw(server, "POST", "/network/action", json.dumps({"action": "net-keep", "args": []}), cookie)
            self.assertEqual(code, 200)
            self.assertEqual([c.args[0]["action"] for c in helper.call_args_list], ["net-set", "net-keep"])
        code, _, body = self.raw(server, "GET", "/state", headers=auth)
        self.assertIsNone(json.loads(body)["net_pending"])

    def test_phone_sets_the_clock_only_without_internet_time(self):
        server, base = self.start()
        from app import apply_remote_key
        apply_remote_key(server, "Right1234", "00" * 32)
        _, headers, _ = self.raw(server, "GET", "/phone/?k=Right1234")
        phone = {"Cookie": headers["Set-Cookie"].split(";")[0], "X-Slideshow": "1"}
        with patch("app.network_action", return_value={"ok": True}) as helper:
            with patch("app.clock_synced", return_value=True):
                code, _, _ = self.raw(server, "POST", "/clock", b"1893456000", phone)
                self.assertEqual(code, 409)
            with patch("app.clock_synced", return_value=False):
                self.assertEqual(self.raw(server, "POST", "/clock", b'"soon"', phone)[0], 400)
                self.assertEqual(self.raw(server, "POST", "/clock", b"1893456000", phone)[0], 200)
        helper.assert_called_once_with({"action": "set-time", "args": ["1893456000"]})

    def test_other_host_names_are_refused(self):
        (self.lib.root / "allowed-hosts").write_text("slides.lan\n")
        server, base = self.start()
        auth = {"Authorization": "Basic " + base64.b64encode(b"image:test").decode()}
        for host, code in [("evil.example:8080", 403), ("192.168.1.9:8080", 200), ("[::1]:8080", 200),
                           ("localhost", 200), ("SLIDES.lan:8080", 200)]:
            self.assertEqual(self.status(Request(base + "/state", headers={**auth, "Host": host})), code, host)

    def test_wrong_keys_and_passwords_lock_out_one_address(self):
        server, base = self.start()
        server.remote_key = "Right1234"
        for _ in range(12):  # One wrong value repeated, as from an old browser tab, counts once.
            self.assertEqual(self.status(Request(base + "/api/next?k=Wrong0000")), 403)
        for n in range(9):
            self.assertEqual(self.status(Request(base + f"/api/next?k=Wrong{n}")), 403)
        self.assertEqual(self.status(Request(base + "/api/next?k=Right1234")), 429)
        with urlopen(base + "/phone/?k=Right1234", timeout=3) as response:
            self.assertTrue(response.geturl().endswith("/phone/#locked"))
        self.assertEqual(self.status(Request(base + "/login", data=b'{"password":"test"}',
                                             headers={"X-Slideshow": "1"})), 429)
        wrong = {"Authorization": "Basic " + base64.b64encode(b"image:nope").decode()}
        self.assertEqual(self.status(Request(base + "/state", headers=wrong)), 429)

    def test_default_password_is_reported_to_the_admin(self):
        server, base = self.start(DEFAULT_PASSWORD)
        auth = {"Authorization": "Basic " + base64.b64encode(b"image:image").decode()}
        with urlopen(Request(base + "/state", headers=auth)) as response:
            self.assertTrue(json.loads(response.read())["default_password"])

    def test_damaged_files_fall_back_instead_of_stopping(self):
        root = self.lib.root
        (root / "settings.json").write_bytes(b"")
        (root / "screen.json").write_text('{"rotation": 45, "volume": 30}')
        (root / "hidden-pictures.json").write_text('{"not": "a list"}')
        (root / "schedule.json").write_text(json.dumps([
            {"id": "a", "picture": "x.jpg", "after": "slides", "start": 1, "end": 2},
            {"id": "b", "picture": "x.jpg", "after": "slides"}, "junk"]))
        (root / "remote-access.json").write_text('{"key": "abc", "seed": "not hex"}')
        (root / "admin-password").write_bytes(b"")
        lib = Library(root)
        self.assertEqual(lib.settings, DEFAULTS)
        self.assertEqual(lib.screen, {**SCREEN, "volume": 30})
        self.assertEqual(lib.hidden, frozenset())
        self.assertEqual([item["id"] for item in lib.schedule], ["a"])
        password = load_password(root)
        self.assertGreaterEqual(len(password), 12)
        self.assertEqual((root / "admin-password").read_text(), password)
        self.assertEqual(load_password(root), password)
        server = make_server(("127.0.0.1", 0), lib, password)
        server.server_close()
        self.assertEqual(len(server.remote_key), 16)
        self.assertEqual(json.loads((root / "remote-access.json").read_text())["key"], server.remote_key)

    def test_playback_keeps_running_after_an_unexpected_error(self):
        pb = Playback(self.lib)
        calls = []
        def refresh():
            calls.append(1)
            if len(calls) == 1:
                self.lib.wake.set()
                raise RuntimeError("surprise")
            pb.done.set()
        with patch.object(pb, "refresh", side_effect=refresh), self.assertLogs(level="ERROR"):
            pb.run()
        self.assertEqual(len(calls), 2)

    def test_pictures_have_cached_thumbnails(self):
        server, base = self.start()
        auth = {"Authorization": "Basic " + base64.b64encode(b"image:test").decode()}
        (self.lib.images / "photo.jpg").write_bytes(b"full picture")
        def fake_mpv(command, **kwargs):
            folder = next(arg.split("=", 1)[1] for arg in command if arg.startswith("--vo-image-outdir="))
            Path(folder, "00000001.jpg").write_bytes(b"small")
        server.thumbnails.disabled = False
        with patch("app.subprocess.run", side_effect=fake_mpv):
            with urlopen(Request(base + "/state", headers=auth)) as response:
                version = json.loads(response.read())["versions"]["photo.jpg"]
            url = base + "/picture/photo.jpg?size=thumb&v=" + version
            with urlopen(Request(url, headers=auth)) as first:
                self.assertEqual(first.read(), b"full picture")
                self.assertIn("no-cache", first.headers["Cache-Control"])
            for _ in range(100):
                if server.thumbnails.worker is None:
                    break
                time.sleep(0.02)
            with urlopen(Request(url, headers=auth)) as second:
                self.assertEqual(second.read(), b"small")
                self.assertIn("immutable", second.headers["Cache-Control"])
                tag = second.headers["ETag"]
            self.assertEqual(self.status(Request(url, headers={**auth, "If-None-Match": tag})), 304)
            (self.lib.images / "photo.jpg").unlink()
            server.thumbnails.prune()
            self.assertFalse(list(server.thumbnails.folder.glob("*.jpg")))

    def test_idle_connections_do_not_hold_up_requests(self):
        server, base = self.start()
        idle = [socket.create_connection(("127.0.0.1", server.server_port)) for _ in range(5)]
        self.addCleanup(lambda: [s.close() for s in idle])
        time.sleep(0.2)  # let the server accept them: they send nothing, like a browser's spare connection
        began = time.monotonic()
        self.assertEqual(self.raw(server, "GET", "/icon.svg")[0], 200)
        self.assertLess(time.monotonic() - began, 2)

    def test_connections_beyond_the_limit_are_dropped_not_queued(self):
        with patch.object(ControlServer, "CONNECTIONS", 2):
            server, base = self.start()
        idle = [socket.create_connection(("127.0.0.1", server.server_port)) for _ in range(2)]
        time.sleep(0.2)
        extra = socket.create_connection(("127.0.0.1", server.server_port))
        extra.settimeout(3)
        self.assertEqual(extra.recv(1), b"")
        extra.close()
        for connection in idle:
            connection.close()
        code = None
        for _ in range(50):  # the closed connections free their places as soon as the server notices
            try:
                code = self.raw(server, "GET", "/icon.svg")[0]
                break
            except OSError:
                time.sleep(0.1)
        self.assertEqual(code, 200)

    def test_refused_uploads_are_read_through_so_the_page_can_show_why(self):
        server, base = self.start()
        auth = {"Authorization": "Basic " + base64.b64encode(b"image:test").decode(), "X-Slideshow": "1"}
        for name, body, message in [("big.jpg", bytes(33 * 1024**2), "larger than 32 MiB"),
                                    ("empty.jpg", b"", "empty"), ("file.exe", b"data", "Unsupported")]:
            code, _, answer = self.raw(server, "POST", "/upload/images/" + name, body, auth)
            self.assertEqual(code, 400, name)
            self.assertIn(message, json.loads(answer)["error"])
        self.assertFalse(list(self.lib.images.iterdir()))

    def test_upload_settings_and_auth(self):
        server = make_server(("127.0.0.1", 0), self.lib, "test")
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        headers = {"Authorization": "Basic " + base64.b64encode(b"image:test").decode(),
                   "X-Slideshow": "1"}
        def call(path, body=None):
            with urlopen(Request(base + path, data=body, headers=headers), timeout=3) as response:
                return response.read()
        with self.assertRaises(HTTPError) as error:
            urlopen(base + "/state")
        self.assertEqual(error.exception.code, 401)
        error.exception.close()
        self.assertIn(b"BK Pi Slideshow", call("/"))
        from urllib.request import build_opener, HTTPCookieProcessor
        phone = build_opener(HTTPCookieProcessor())
        with self.assertRaises(HTTPError) as short:
            call("/remote-key", b'{"key":"abc"}')
        self.assertEqual(short.exception.code, 400)
        short.exception.close()
        call("/remote-key", b'{"key":"Slideshow42"}')
        with phone.open(base + "/phone/?k=Slideshow42") as response:
            self.assertEqual(response.geturl(), base + "/phone/")
            self.assertIn(b"BK Pi Slideshow", response.read())
        with phone.open(base + "/state") as response:
            state = json.loads(response.read())
            self.assertFalse(state["default_password"])
        # The remote key is a remote control, not the password: the full page asks for the password.
        with phone.open(base + "/?k=Slideshow42") as response:
            self.assertEqual(response.geturl(), base + "/")
        with phone.open(base + "/state") as response:
            self.assertEqual(json.loads(response.read())["role"], "remote")
        def phone_post(path, body):
            return phone.open(Request(base + path, data=body, headers={"X-Slideshow": "1"}))
        for path, body in [("/upload/images/sneaky.jpg", b"x"), ("/settings", b"{}"),
                           ("/screen", b'{"volume":5}'), ("/network/action", b"{}"), ("/remote-key", b'{"random":true}')]:
            with self.assertRaises(HTTPError) as denied:
                phone_post(path, body)
            self.assertEqual(denied.exception.code, 403, path)
            denied.exception.close()
        with phone_post("/screen", b'{"muted":true}') as response:
            self.assertEqual(response.status, 200)
        with phone_post("/show/slides", b"") as response:
            self.assertEqual(response.status, 200)
        self.assertTrue(self.lib.screen["muted"])
        restored = make_server(("127.0.0.1", 0), self.lib, "test")
        try:
            self.assertEqual(restored.remote_key, "Slideshow42")
        finally:
            restored.server_close()
        call("/remote-key", b'{"random":true}')
        with phone.open(base + "/?k=Slideshow42") as response:
            self.assertEqual(response.geturl(), base + "/phone/#wrong-key")
        with self.assertRaises(HTTPError) as expired:
            phone.open(base + "/state")
        self.assertEqual(expired.exception.code, 401)
        expired.exception.close()
        call("/upload/images/first.jpg", b"image bytes")
        call("/upload/music/song.mp3", b"music bytes")
        settings = {"seconds": 20, "shuffle": True, "music": "song.mp3"}
        call("/settings", json.dumps(settings).encode())
        self.assertEqual(Library(self.lib.root).settings, settings)
        self.assertEqual(json.loads(call("/state"))["images"], ["first.jpg"])
        call("/visibility/first.jpg", b"true")
        call("/upload/images/first.jpg", b"replacement")
        self.assertEqual(json.loads(call("/state"))["hidden"], ["first.jpg"])
        self.assertEqual(Library(self.lib.root).hidden, {"first.jpg"})
        call("/delete/first.jpg", b"")
        self.assertFalse(Library(self.lib.root).hidden)
        with urlopen(Request(base+"/remote-key", data=b'{"key":"Another123"}', headers=headers)) as r:
            cookie = r.headers["Set-Cookie"].split(";")[0]
        self.assertTrue(cookie.startswith("bk_session="))
        with urlopen(Request(base+"/settings", data=json.dumps(settings).encode(),
                             headers={"Cookie": cookie, "X-Slideshow": "1"})) as r:
            self.assertEqual(r.status, 200)
        call("/password", json.dumps({"current":"test","password":"replacement"}).encode())
        with self.assertRaises(HTTPError) as denied:
            urlopen(Request(base+"/state", headers={"Cookie":cookie}))
        self.assertEqual(denied.exception.code, 401)
        denied.exception.close()
        headers["Authorization"] = "Basic "+base64.b64encode(b"image:replacement").decode()
        self.assertEqual(json.loads(call("/state"))["images"], [])
        for route in ["/upload/images/..%2Fevil.jpg", "/upload/images/file.exe"]:
            with self.assertRaises(HTTPError) as error:
                call(route, b"test")
            self.assertEqual(error.exception.code, 400)
            error.exception.close()

    @patch("app.subprocess.Popen")
    def test_playlist_refresh_and_optional_music(self, spawn):
        proc = Mock()
        proc.poll.return_value = None
        spawn.return_value = proc
        pb = Playback(self.lib)
        pb.refresh()
        spawn.assert_not_called()
        (self.lib.images / "02.jpg").write_bytes(b"2")
        (self.lib.images / "01.png").write_bytes(b"1")
        (self.lib.music / "song.mp3").write_bytes(b"A")
        self.lib.save({"seconds": 5, "shuffle": False, "music": "song.mp3"})
        pb.refresh()
        args = spawn.call_args_list[0].args[0]
        self.assertIn("--image-display-duration=5", args)
        self.assertIn("--vo=drm", args)
        self.assertEqual(spawn.call_count, 2)
        playlist = (self.lib.root / "slideshow.m3u").read_text(encoding="utf-8")
        self.assertLess(playlist.index("01.png"), playlist.index("02.jpg"))
        pb.refresh()
        self.assertEqual(spawn.call_count, 2)
        (self.lib.images / "03.jpg").write_bytes(b"3")
        pb.refresh()
        self.assertEqual(spawn.call_count, 3)

    @patch("app.subprocess.Popen")
    def test_hidden_pictures_and_manual_display(self, spawn):
        spawn.return_value.poll.return_value = None
        for name in ("visible.jpg", "hidden.png"):
            (self.lib.images / name).write_bytes(b"picture")
        pb = Playback(self.lib)
        self.lib.set_hidden("hidden.png", True)
        pb.refresh()
        playlist = self.lib.root / "slideshow.m3u"
        self.assertNotIn("hidden.png", playlist.read_text())
        self.assertIn("visible.jpg", playlist.read_text())
        self.lib.set_hidden("visible.jpg", True)
        pb.refresh()
        self.assertIsNone(pb.processes["screen"])
        self.lib.mode, self.lib.selected = "selected", "hidden.png"
        pb.refresh()
        self.assertIn("hidden.png", playlist.read_text())
        self.lib.mode = "slides"
        self.lib.set_hidden("visible.jpg", False)
        pb.refresh()
        self.assertIn("visible.jpg", playlist.read_text())
        self.assertNotIn("hidden.png", playlist.read_text())

    @patch("app.subprocess.Popen")
    def test_a_missing_chosen_picture_falls_back_to_the_slideshow(self, spawn):
        spawn.return_value.poll.return_value = None
        for name in ("keep.jpg", "gone.jpg"):
            (self.lib.images / name).write_bytes(b"picture")
        pb = Playback(self.lib)
        playlist = self.lib.root / "slideshow.m3u"
        self.lib.mode, self.lib.selected = "selected", "gone.jpg"
        pb.refresh()
        self.assertIn("gone.jpg", playlist.read_text())
        self.assertNotIn("keep.jpg", playlist.read_text())
        (self.lib.images / "gone.jpg").unlink()  # removed on the Pi, not through the page
        with self.assertLogs(level="WARNING"):
            pb.refresh()
        self.assertEqual((self.lib.mode, self.lib.selected), ("slides", ""))
        self.assertIsNotNone(pb.processes["screen"])
        self.assertIn("keep.jpg", playlist.read_text())
        self.assertIn(f"--image-display-duration={self.lib.settings['seconds']}", spawn.call_args.args[0])
        # A scheduled picture that is gone plays the slideshow for its time slot, and the schedule is left alone.
        now = int(time.time())
        self.lib.schedule = [dict(id="s", picture="gone.jpg", after="slides", start=now - 5, end=now + 60)]
        self.assertEqual(self.lib.current_mode(), "scheduled")
        pb.refresh()
        self.assertIsNotNone(pb.processes["screen"])
        self.assertIn("keep.jpg", playlist.read_text())
        self.assertEqual(self.lib.mode, "slides")
        self.assertEqual(len(self.lib.schedule), 1)

    def test_schedule_lifecycle(self):
        import time
        now = int(time.time())
        (self.lib.images/"scheduled.jpg").write_bytes(b"test")
        for after, expected in [("slides","slides"),("hold","selected")]:
            slot = dict(picture="scheduled.jpg",start=now+3,end=now+9,after=after)
            self.lib.add_slot(slot)
            with self.assertRaises(ValueError):
                self.lib.add_slot(slot)
            loaded = Library(self.lib.root)
            with patch("app.time.time",return_value=now+5):
                self.assertEqual(loaded.current_mode(),"scheduled")
            self.lib.tick_schedule(now+10)
            self.assertEqual(self.lib.mode,expected)
            self.assertFalse(self.lib.schedule)

    def test_recurring_agenda_and_weekday_rollover(self):
        from datetime import datetime
        stamp=lambda value: int(datetime.fromisoformat(value).timestamp())
        day="2030-01-07"  # Monday
        (self.lib.images/"bell.png").write_bytes(b"test")
        item=dict(picture="bell.png",repeat="days",days=[0],times=[
            {"start":"07:00","until":""},{"start":"23:50","until":"00:10"}],after="slides")
        with patch("app.time.time",return_value=stamp(day+"T06:45")):
            self.lib.add_slot(item)
            with self.assertRaises(ValueError):
                self.lib.add_slot(dict(item,repeat="daily",times=[{"start":"00:05","until":"00:15"}]))
        slot=self.lib.agenda()[0]
        self.assertEqual((slot["start"],slot["end"]),(stamp(day+"T07:00"),stamp(day+"T07:00:10")))
        self.lib.tick_schedule(slot["end"])
        self.assertEqual(self.lib.agenda()[0]["end"],stamp("2030-01-08T00:10"))
        self.lib.tick_schedule(stamp("2030-01-08T00:10"))
        self.assertEqual(self.lib.agenda()[0]["start"],stamp("2030-01-14T07:00"))
        self.assertEqual(Library(self.lib.root).agenda(),self.lib.agenda())

    def test_date_with_multiple_times_expires_after_last(self):
        from datetime import datetime
        stamp=lambda value: int(datetime.fromisoformat(value).timestamp())
        (self.lib.images/"event.jpg").write_bytes(b"test")
        with patch("app.time.time",return_value=stamp("2030-02-01T09:00")):
            self.lib.add_slot(dict(picture="event.jpg",repeat="date",date="2030-02-02",after="slides",
                times=[{"start":"08:00","until":"09:00"},{"start":"11:00","until":"12:00"}]))
        self.lib.tick_schedule(stamp("2030-02-02T09:00"))
        self.assertEqual(self.lib.agenda()[0]["start"],stamp("2030-02-02T11:00"))
        self.lib.tick_schedule(stamp("2030-02-02T12:00"))
        self.assertFalse(self.lib.agenda())

    def test_schedule_times_beyond_the_year_2100_are_refused(self):
        (self.lib.images / "a.jpg").write_bytes(b"x")
        now = int(time.time())
        daily = dict(picture="a.jpg", after="slides", repeat="date", times=[{"start": "07:00", "until": ""}])
        for slot in [dict(picture="a.jpg", after="slides", start=10**15, end=10**15 + 60),
                     dict(picture="a.jpg", after="slides", start=now + 60, end=LAST_STAMP + 1),
                     dict(daily, date="9999-12-31"), dict(daily, date="2100-01-01"),
                     dict(daily, date="not a date"), dict(daily, date="")]:
            with self.assertRaises(ValueError):
                self.lib.add_slot(slot)
        self.assertFalse(self.lib.schedule)
        # Normal slots still work, and an absurd entry already on the card is dropped when it is read back.
        self.lib.add_slot(dict(picture="a.jpg", after="slides", start=now + 60, end=now + 120))
        saved = json.loads((self.lib.root / "schedule.json").read_text())
        saved.append(dict(saved[0], id="far", start=10**15, end=10**15 + 60))
        (self.lib.root / "schedule.json").write_text(json.dumps(saved))
        self.assertEqual([item["id"] for item in Library(self.lib.root).schedule], [saved[0]["id"]])
        # With the bad entry gone, the page's data and new slots work.
        self.assertTrue(Library(self.lib.root).agenda())

    @patch("app.subprocess.Popen")
    def test_volume_changes_reach_the_music_without_restarting_it(self, spawn):
        spawn.return_value.poll.return_value = None
        (self.lib.images / "a.jpg").write_bytes(b"1")
        (self.lib.music / "song.mp3").write_bytes(b"A")
        self.lib.save({"seconds": 5, "shuffle": False, "music": "song.mp3"})
        pb = Playback(self.lib)
        with patch.object(self.lib, "player_command") as command:
            pb.refresh()
            self.assertEqual(spawn.call_count, 2)  # the picture player and the music player
            music = spawn.call_args_list[1].args[0]
            self.assertIn(f"--volume={SCREEN['volume']}", music)
            self.assertTrue(any(arg.startswith("--input-ipc-server=") and arg.endswith("music.sock") for arg in music))
            command.assert_not_called()
            self.lib.change_screen({"volume": 35})
            pb.refresh()
            self.assertEqual(spawn.call_count, 2)
            command.assert_called_once_with(["set_property", "volume", 35], "music")
            pb.refresh()
            command.assert_called_once()  # nothing more to send
            # A player that is not listening yet is tried again on the next pass.
            command.reset_mock(side_effect=True)
            command.side_effect = OSError
            self.lib.change_screen({"volume": 40})
            pb.refresh()
            pb.refresh()
            self.assertEqual(command.call_count, 2)
            command.side_effect = None
            pb.refresh()
            pb.refresh()
            self.assertEqual(command.call_count, 3)
            # Muting stops the music; unmuting starts it again at the volume chosen meanwhile.
            self.lib.change_screen({"muted": True})
            pb.refresh()
            self.lib.change_screen({"volume": 10})
            self.lib.change_screen({"muted": False})
            pb.refresh()
            self.assertEqual(spawn.call_count, 3)
            self.assertIn("--volume=10", spawn.call_args.args[0])
            self.assertEqual(command.call_count, 3)

    # ---- what the page is told about the players, and the routes that had no test ----

    def admin_and_phone(self, server):
        from app import apply_remote_key
        apply_remote_key(server, "Right1234", "00" * 32)
        _, headers, _ = self.raw(server, "GET", "/phone/?k=Right1234")
        phone = {"Cookie": headers["Set-Cookie"].split(";")[0], "X-Slideshow": "1"}
        return {**self.sign_in_as_admin(server), "X-Slideshow": "1"}, phone

    def get_json(self, server, path, headers):
        code, _, body = self.raw(server, "GET", path, headers=headers)
        self.assertEqual(code, 200, path)
        return json.loads(body)

    @patch("app.subprocess.Popen")
    def test_a_player_that_stops_or_cannot_start_is_reported(self, spawn):
        (self.lib.images / "a.jpg").write_bytes(b"1")
        proc = Mock()
        proc.poll.return_value = None
        spawn.return_value = proc
        pb = Playback(self.lib)
        pb.refresh()
        self.assertEqual(self.lib.problems(), [])
        proc.poll.return_value, proc.returncode = 1, 1  # mpv ended by itself
        with self.assertLogs(level="WARNING"):
            pb.refresh()
        self.assertEqual(spawn.call_count, 2)  # and was started again
        [problem] = self.lib.problems()
        self.assertIn("picture player stopped", problem)
        self.assertIn("exit code 1", problem)
        with self.assertNoLogs(level="WARNING"):
            pb.refresh()  # the same trouble is told to the log once, not every few seconds
        # mpv missing: the page hears about it, and the error still reaches the playback loop's log.
        self.lib.trouble.clear()
        spawn.side_effect = FileNotFoundError(2, "No such file or directory")
        with self.assertLogs(level="WARNING"), self.assertRaises(OSError):
            Playback(self.lib).refresh()
        [problem] = self.lib.problems()
        self.assertIn("could not start", problem)
        self.assertIn("mpv", problem)
        # A problem that has not come back for a couple of minutes leaves the page.
        self.lib.trouble["screen"] = ("old", time.monotonic() - 500)
        self.assertEqual(self.lib.problems(), [])

    def test_the_page_data_carries_the_player_problems(self):
        server, _ = self.start()
        admin, phone = self.admin_and_phone(server)
        for path in ("/state", "/now"):
            self.assertEqual(self.get_json(server, path, admin)["problems"], [])
        with self.assertLogs(level="WARNING"):
            self.lib.note_trouble("music", "The music player stopped on its own (test).")
        for path in ("/state", "/now"):
            for who in (admin, phone):  # the phone remote shows it too
                self.assertEqual(self.get_json(server, path, who)["problems"], ["The music player stopped on its own (test)."])

    def test_music_can_be_deleted_from_the_page(self):
        server, _ = self.start()
        admin, phone = self.admin_and_phone(server)
        post = lambda path, who=admin: self.raw(server, "POST", path, b"", who)[0]
        for name in ("one.mp3", "two.ogg"):
            (self.lib.music / name).write_bytes(b"A")
        (self.lib.music / "note.txt").write_bytes(b"not music")
        (self.lib.images / "p.jpg").write_bytes(b"x")
        self.lib.save({**DEFAULTS, "music": "one.mp3"})
        self.assertEqual(post("/delete-music/one.mp3", phone), 403)  # the remote key cannot delete
        self.assertEqual(post("/delete-music/two.ogg"), 200)
        self.assertEqual(self.lib.files(self.lib.music, MUSIC), ["one.mp3"])
        self.assertEqual(self.lib.settings["music"], "one.mp3")  # another track was chosen: nothing else changes
        self.assertEqual(post("/delete-music/one.mp3"), 200)  # the chosen track: the music stops
        self.assertEqual(self.lib.files(self.lib.music, MUSIC), [])
        self.assertEqual(self.lib.settings["music"], "")
        self.assertEqual(Library(self.lib.root).settings["music"], "")
        for path in ("/delete-music/one.mp3", "/delete-music/note.txt", "/delete-music/p.jpg",
                     "/delete-music/..%2Fsettings.json", "/delete-music/"):
            self.assertEqual(post(path), 400, path)
        self.assertTrue((self.lib.music / "note.txt").exists() and (self.lib.images / "p.jpg").exists())

    def test_schedule_routes(self):
        server, _ = self.start()
        admin, phone = self.admin_and_phone(server)
        (self.lib.images / "bell.jpg").write_bytes(b"x")
        start = int(time.time()) + 3600
        slot = json.dumps(dict(picture="bell.jpg", start=start, end=start + 60, after="slides")).encode()
        self.assertEqual(self.raw(server, "POST", "/schedule", slot, phone)[0], 403)
        self.assertEqual(self.raw(server, "POST", "/schedule", slot, admin)[0], 200)
        code, _, body = self.raw(server, "POST", "/schedule", slot, admin)  # the same time twice
        self.assertEqual(code, 400)
        self.assertIn("overlaps", json.loads(body)["error"])
        for bad in (b"[]", b"not json", b'{"picture":"missing.jpg","start":1,"end":2,"after":"slides"}'):
            self.assertEqual(self.raw(server, "POST", "/schedule", bad, admin)[0], 400, bad)
        [item] = self.get_json(server, "/agenda", admin)["items"]
        self.assertEqual((item["picture"], item["start"]), ("bell.jpg", start))
        upcoming = self.get_json(server, "/now", phone)["upcoming"]  # the phone remote shows what is next
        self.assertEqual((upcoming["picture"], upcoming["active"]), ("bell.jpg", False))
        self.assertEqual(self.raw(server, "POST", "/cancel-slot/" + item["id"], b"", phone)[0], 403)
        self.assertEqual(self.raw(server, "POST", "/cancel-slot/" + item["id"], b"", admin)[0], 200)
        self.assertEqual(self.get_json(server, "/agenda", admin)["items"], [])
        self.assertEqual(Library(self.lib.root).schedule, [])
        self.assertEqual(self.raw(server, "GET", "/agenda")[0], 401)

    def test_showing_and_hiding_pictures_from_the_page_and_the_phone(self):
        server, _ = self.start()
        admin, phone = self.admin_and_phone(server)
        for name in ("a.jpg", "b.png"):
            (self.lib.images / name).write_bytes(b"x")
        self.assertEqual(self.raw(server, "POST", "/show-picture/b.png", b"", phone)[0], 200)  # the phone may
        self.assertEqual((self.lib.mode, self.lib.selected), ("selected", "b.png"))
        state = self.get_json(server, "/state", phone)
        self.assertEqual((state["mode"], state["hidden"]), ("selected", []))
        for bad in ("/show-picture/missing.jpg", "/show-picture/..%2Fapp.py", "/show-picture/a.txt"):
            self.assertEqual(self.raw(server, "POST", bad, b"", admin)[0], 400, bad)
        self.assertEqual(self.raw(server, "POST", "/visibility/a.jpg", b"true", phone)[0], 403)  # the password is needed
        self.assertEqual(self.raw(server, "POST", "/visibility/a.jpg", b"true", admin)[0], 200)
        self.assertEqual(self.get_json(server, "/state", admin)["hidden"], ["a.jpg"])
        self.assertEqual(self.raw(server, "POST", "/visibility/a.jpg", b"false", admin)[0], 200)
        self.assertEqual(self.get_json(server, "/state", admin)["hidden"], [])
        # While a scheduled picture is on the TV the page may not change what is shown.
        now = int(time.time())
        self.lib.schedule = [dict(id="s", picture="a.jpg", after="slides", start=now - 5, end=now + 600)]
        code, _, body = self.raw(server, "POST", "/show-picture/b.png", b"", admin)
        self.assertEqual(code, 400)
        self.assertIn("schedule", json.loads(body)["error"])

    def test_player_name_route(self):
        server, _ = self.start()
        admin, phone = self.admin_and_phone(server)
        name = lambda: self.get_json(server, "/state", admin)["name"]
        self.assertEqual(self.raw(server, "POST", "/player-name", b'"Hall TV"', phone)[0], 403)
        self.assertEqual(self.raw(server, "POST", "/player-name", b'"  Hall TV "', admin)[0], 200)
        self.assertEqual(name(), "Hall TV")
        self.assertEqual((self.lib.root / "player-name").read_text(), "Hall TV")
        for bad in (b'""', b'"   "', b"12", b'"' + b"x" * 41 + b'"', b'"line\\nbreak"', b"not json"):
            self.assertEqual(self.raw(server, "POST", "/player-name", bad, admin)[0], 400, bad)
        self.assertEqual(name(), "Hall TV")

    def test_wifi_route_and_network_actions(self):
        server, _ = self.start()
        admin, phone = self.admin_and_phone(server)
        self.assertEqual(self.raw(server, "GET", "/wifi")[0], 401)
        self.assertEqual(self.raw(server, "GET", "/wifi", headers=phone)[0], 403)
        with patch("app.wifi_state", side_effect=FileNotFoundError("nmcli")):
            body = self.get_json(server, "/wifi", admin)
        self.assertFalse(body["available"])
        self.assertIn("NetworkManager", body["why"])
        with patch("app.wifi_state", return_value={"available": True, "radio": True, "saved": []}):
            self.assertEqual(self.get_json(server, "/wifi", admin), {"available": True, "radio": True, "saved": []})
        act = lambda request, who=admin: self.raw(server, "POST", "/network/action", json.dumps(request).encode(), who)[0]
        with patch("app.network_action", return_value={"ok": True}) as helper:
            self.assertEqual(act({"action": "wifi-scan", "args": []}), 200)
            self.assertEqual(act({"action": "wifi-scan", "args": []}, phone), 403)
            helper.assert_called_once_with({"action": "wifi-scan", "args": []})
        self.assertEqual(act({"action": "wifi-format-disk", "args": []}), 400)  # only the known actions
        self.assertEqual(act({"action": "wifi-connect", "args": ["only one"]}), 400)  # with the right number of fields
        with patch("app.network_action", side_effect=OSError):
            self.assertEqual(act({"action": "wifi-scan", "args": []}), 503)

    @patch("app.display_outputs", return_value=["auto", "HDMI-A-1", "HDMI-A-2"])
    @patch("app.subprocess.Popen")
    def test_screen_settings_reach_the_picture_player(self, spawn, _outputs):
        spawn.return_value.poll.return_value = None
        (self.lib.images / "a.jpg").write_bytes(b"x")
        pb = Playback(self.lib)
        pb.refresh()
        plain = spawn.call_args.args[0]
        self.assertFalse(any(arg.startswith(("--drm-connector", "--vf=")) for arg in plain))
        self.assertIn("--panscan=0", plain)
        self.assertIn("--keepaspect=yes", plain)
        self.lib.change_screen({"port": "HDMI-A-2"})
        pb.refresh()
        self.assertIn("--drm-connector=HDMI-A-2", spawn.call_args.args[0])
        self.lib.change_screen({"rotation": 90})
        pb.refresh()
        self.assertIn("--vf=lavfi=[transpose=clock]", spawn.call_args.args[0])
        self.lib.change_screen({"rotation": 180})
        self.lib.change_screen({"fit": "fill"})
        pb.refresh()
        self.assertIn("--vf=lavfi=[hflip,vflip]", spawn.call_args.args[0])
        self.assertIn("--panscan=1", spawn.call_args.args[0])
        self.lib.change_screen({"fit": "stretch"})
        pb.refresh()
        self.assertIn("--keepaspect=no", spawn.call_args.args[0])
        self.assertEqual(spawn.call_count, 5)  # every change restarted the player once, no more
        with self.assertRaises(ValueError):
            self.lib.change_screen({"port": "HDMI-A-9"})  # not a connector this Pi has

    # ---- scheduled pictures wait for a clock that can be believed ----

    def test_when_the_clock_can_be_believed(self):
        from app import mark_clock_set
        trusted = lambda: Library(self.lib.root).clock_trusted()
        with patch("app.rtc_present", return_value=False), patch("app.boot_id", return_value="boot-1"):
            for synced, expected in ((True, True), (None, True), (False, False)):
                with patch("app.clock_synced", return_value=synced):
                    self.assertEqual(trusted(), expected, synced)
            with patch("app.clock_synced", return_value=False):
                mark_clock_set(self.lib.root)  # a phone set it during this boot
                self.assertTrue(trusted())  # and a restart of the player keeps that
                with patch("app.boot_id", return_value="boot-2"):
                    self.assertFalse(trusted())  # after a reboot the clock is wrong again
                with patch("app.boot_id", return_value=""):
                    self.assertFalse(trusted())
        with patch("app.clock_synced", return_value=False), patch("app.boot_id", return_value="boot-3"):
            with patch("app.rtc_present", return_value=True):
                self.assertTrue(trusted())  # a clock module keeps the time
            with patch("app.rtc_present", return_value=False):
                self.assertFalse(trusted())

    def test_an_unbelievable_clock_holds_the_schedule_and_it_resumes(self):
        (self.lib.images / "bell.jpg").write_bytes(b"x")
        now = int(time.time())
        due = dict(id="due", picture="bell.jpg", after="slides", start=now - 5, end=now + 60)
        gone = dict(id="gone", picture="bell.jpg", after="slides", start=now - 500, end=now - 400)
        self.lib.schedule = [gone, due]
        with patch("app.clock_synced") as synced, patch("app.rtc_present", return_value=False), \
                patch("app.boot_id", return_value="boot-1"):
            synced.return_value = False
            self.assertIsNone(self.lib.active_slot())
            self.assertEqual(self.lib.current_mode(), "slides")
            with patch.object(self.lib, "save_schedule") as save:
                self.lib.tick_schedule(now + 300)  # nothing expires or moves on a clock nobody trusts
            save.assert_not_called()
            self.assertEqual(self.lib.schedule, [gone, due])
            synced.return_value = True  # internet time arrives
            self.assertEqual(self.lib.current_mode(), "scheduled")
            self.assertEqual(self.lib.active_slot()["id"], "due")
            self.lib.tick_schedule(now + 300)
            self.assertEqual(self.lib.schedule, [])

    @patch("app.subprocess.Popen")
    def test_the_tv_plays_the_slideshow_while_a_scheduled_picture_is_held(self, spawn):
        spawn.return_value.poll.return_value = None
        for name in ("keep.jpg", "bell.jpg"):
            (self.lib.images / name).write_bytes(b"x")
        now = int(time.time())
        self.lib.schedule = [dict(id="s", picture="bell.jpg", after="slides", start=now - 5, end=now + 600)]
        pb = Playback(self.lib)
        playlist = self.lib.root / "slideshow.m3u"
        with patch("app.clock_synced", return_value=False), patch("app.rtc_present", return_value=False), \
                patch("app.boot_id", return_value="boot-1"):
            pb.refresh()
            self.assertIn("keep.jpg", playlist.read_text())  # the normal slideshow
            self.assertIn("bell.jpg", playlist.read_text())
            self.assertIn(f"--image-display-duration={self.lib.settings['seconds']}", spawn.call_args.args[0])
        pb.refresh()  # the clock became trustworthy: the scheduled picture takes over at once
        self.assertNotIn("keep.jpg", playlist.read_text())
        self.assertIn("--image-display-duration=inf", spawn.call_args.args[0])

    def test_setting_the_clock_from_a_device_lets_the_schedule_run(self):
        server, _ = self.start()
        admin, phone = self.admin_and_phone(server)
        (self.lib.images / "bell.jpg").write_bytes(b"x")
        now = int(time.time())
        self.lib.schedule = [dict(id="s", picture="bell.jpg", after="slides", start=now - 5, end=now + 600)]
        trusted = lambda path, who: self.get_json(server, path, who)["clock_trusted"]
        with patch("app.clock_synced", return_value=False), patch("app.rtc_present", return_value=False), \
                patch("app.boot_id", return_value="boot-1"), patch("app.network_action", return_value={"ok": True}):
            for path in ("/state", "/now"):
                self.assertFalse(trusted(path, phone), path)
            upcoming = self.get_json(server, "/now", phone)["upcoming"]
            self.assertEqual(upcoming["active"], False)  # on hold, not "scheduled now"
            self.assertEqual(self.raw(server, "POST", "/clock", b"1893456000", phone)[0], 200)
            for path in ("/state", "/now"):
                self.assertTrue(trusted(path, phone), path)
            self.assertTrue(self.get_json(server, "/now", phone)["upcoming"]["active"])
            self.assertEqual(self.get_json(server, "/state", admin)["mode"], "scheduled")
            # After a reboot made the clock wrong again: "Sync time now" succeeds even when no internet time came,
            # so it trusts nothing by itself; only internet time (or a time given by a device) does.
            act = lambda action, args: self.raw(server, "POST", "/network/action",
                                                json.dumps({"action": action, "args": args}).encode(), admin)[0]
            with patch("app.boot_id", return_value="boot-2"):
                self.assertFalse(trusted("/now", admin))
                self.assertEqual(act("time-sync", []), 200)
                self.assertFalse(trusted("/now", admin))
                self.assertFalse(trusted("/state", admin))
                with patch("app.clock_synced", return_value=True):  # internet time arrived
                    self.assertTrue(trusted("/now", admin))
                # The admin giving the time from this device (the page's "Set the clock to this device") does count.
                self.assertEqual(act("set-time", ["1893456000"]), 200)
                self.assertTrue(trusted("/now", admin))

    def test_the_pi_details_say_why_the_schedule_waits(self):
        from app import pi_details
        for synced, rtc, set_now, text in ((True, False, False, "Set from the internet"),
                                           (False, False, False, "on hold"),
                                           (False, True, False, "clock module"),
                                           (False, False, True, "Set from a device")):
            with patch("app.clock_synced", return_value=synced), patch("app.rtc_present", return_value=rtc), \
                    patch("app.clock_set_this_boot", return_value=set_now):
                self.assertIn(text, pi_details(self.lib.root)["Clock"])
