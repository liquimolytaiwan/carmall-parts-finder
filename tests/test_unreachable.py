"""Run: python3 tests/test_unreachable.py  (stdlib only; local sockets, no internet).

What happens when CarMall can't be reached: carmall.get's retry/backoff and error
classification, finder_build.run keeping the previous data.json, and freshness deciding
when kept data is too old."""
import contextlib
import datetime as dt
import io
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import build_all  # noqa: E402
import carmall  # noqa: E402
import finder_build  # noqa: E402
import freshness  # noqa: E402


class FakeServer:
    """Plain-HTTP server answering each connection from a script of behaviours:
    "rst" (reset the connection), an int status code, or "ok" (200 with a JSON body)."""

    def __init__(self, script):
        self.script, self.hits = list(script), 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            act = self.script[min(self.hits, len(self.script) - 1)]
            self.hits += 1
            c.recv(65536)
            if act == "rst":
                c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            elif act == "ok":
                body = b'{"ok": true}'
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                          + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            else:
                c.sendall(f"HTTP/1.1 {act} X\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
            c.close()

    def close(self):
        self.sock.close()


class GetTest(unittest.TestCase):
    def setUp(self):
        self.saved = (carmall.PACE, carmall.BACKOFF_FIRST, carmall.BACKOFF_CAP, carmall.MIN_ATTEMPT,
                      carmall.RETRY_BUDGET, carmall.REQUEST_TIMEOUT, carmall.FETCH_BASE)
        carmall.PACE, carmall.BACKOFF_FIRST, carmall.BACKOFF_CAP = 0, 0.05, 0.2
        carmall.MIN_ATTEMPT, carmall.RETRY_BUDGET, carmall.REQUEST_TIMEOUT = 0.01, 1.0, 2
        carmall._deadline[0] = None
        self.servers = []

    def tearDown(self):
        (carmall.PACE, carmall.BACKOFF_FIRST, carmall.BACKOFF_CAP, carmall.MIN_ATTEMPT,
         carmall.RETRY_BUDGET, carmall.REQUEST_TIMEOUT, carmall.FETCH_BASE) = self.saved
        carmall._deadline[0] = None
        os.environ.pop("CARMALL_RETRY_DEADLINE", None)
        for s in self.servers:
            s.close()

    def serve(self, *script):
        s = FakeServer(script)
        self.servers.append(s)
        carmall.FETCH_BASE = s.url
        return s

    def test_resets_then_success_is_retried(self):
        s = self.serve("rst", "rst", 503, "ok")
        self.assertEqual(json.loads(carmall.get(carmall.SITE + "/x.json")), {"ok": True})
        self.assertEqual(s.hits, 4)

    def test_always_reset_raises_unreachable_within_budget(self):
        s = self.serve("rst")
        t = time.time()
        with self.assertRaises(carmall.Unreachable):
            carmall.get(carmall.SITE + "/x.json")
        self.assertLess(time.time() - t, carmall.RETRY_BUDGET + 0.5)
        self.assertGreater(s.hits, 1)
        # Unreachable is a FetchError, so callers that don't distinguish still refuse.
        self.assertTrue(issubclass(carmall.Unreachable, carmall.FetchError))

    def test_budget_is_shared_so_later_urls_dont_restart_it(self):
        self.serve("rst")
        t = time.time()
        for path in ("/a.json", "/b.json", "/c.json"):
            with self.assertRaises(carmall.Unreachable):
                carmall.get(carmall.SITE + path)
        # Three URLs together stay within one budget, not three.
        self.assertLess(time.time() - t, carmall.RETRY_BUDGET + 0.5)

    def test_deadline_from_env_is_shared_across_processes(self):
        os.environ["CARMALL_RETRY_DEADLINE"] = str(time.time() - 1)   # another build spent it
        s = self.serve("rst", "ok")
        with self.assertRaises(carmall.Unreachable):
            carmall.get(carmall.SITE + "/x.json")
        self.assertEqual(s.hits, 1)

    def test_404_is_final_and_not_unreachable(self):
        s = self.serve(404, "ok")
        with self.assertRaises(carmall.NotFound):
            carmall.get(carmall.SITE + "/x.json")
        self.assertEqual(s.hits, 1)

    def test_other_4xx_is_a_data_error_not_retried(self):
        s = self.serve(403, "ok")
        with self.assertRaises(carmall.FetchError) as cm:
            carmall.get(carmall.SITE + "/x.json")
        self.assertNotIsInstance(cm.exception, carmall.Unreachable)
        self.assertEqual(s.hits, 1)

    def test_own_budget_does_not_touch_shared_one(self):
        self.serve("rst")
        with self.assertRaises(carmall.Unreachable):
            carmall.get(carmall.SITE + "/x.json", budget=0.2)
        self.assertIsNone(carmall._deadline[0])


def built(generated):
    return {"generated": generated, "stats": {"rows": 1}, "products": [], "brands": []}


class RunTest(unittest.TestCase):
    def setUp(self):
        # These tests run inside the scheduled workflow: keep their ::warning:: lines and
        # job-summary text out of the real run's log annotations and summary.
        self.env = {k: os.environ.pop(k) for k in ("GITHUB_STEP_SUMMARY",) if k in os.environ}
        self.quiet = contextlib.ExitStack()
        self.quiet.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.quiet.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.tmp = tempfile.TemporaryDirectory()
        self.saved_roots = (finder_build.ROOT, freshness.ROOT)
        finder_build.ROOT = freshness.ROOT = self.tmp.name
        os.makedirs(os.path.join(self.tmp.name, "pads"))
        self.out = os.path.join(self.tmp.name, "pads", "data.json")

    def tearDown(self):
        finder_build.ROOT, freshness.ROOT = self.saved_roots
        self.tmp.cleanup()
        self.quiet.close()
        os.environ.update(self.env)

    @staticmethod
    def down(previous):
        raise carmall.Unreachable("reset (retry budget spent)")

    def test_unreachable_keeps_previous_byte_for_byte_and_exits_4(self):
        raw = json.dumps(built("2026-12-21T04:00:00Z"), indent=1)
        with open(self.out, "w") as f:
            f.write(raw)
        self.assertEqual(finder_build.run("pads/data.json", self.down), finder_build.UNREACHABLE)
        with open(self.out) as f:
            self.assertEqual(f.read(), raw)

    def test_unreachable_without_previous_refuses(self):
        self.assertEqual(finder_build.run("pads/data.json", self.down), 1)
        self.assertFalse(os.path.exists(self.out))

    def test_data_error_still_refuses(self):
        with open(self.out, "w") as f:
            json.dump(built("2026-12-21T04:00:00Z"), f)

        def gone(previous):
            raise carmall.NotFound("404 x")
        self.assertEqual(finder_build.run("pads/data.json", gone), 1)


class MidBuildDropTest(unittest.TestCase):
    """CarMall drops after some product pages were already read."""

    def setUp(self):
        import build_filters
        self.build = build_filters.build
        self.cat = [{"id": 1, "full_handle": "h1", "url": "/products/h1"},
                    {"id": 2, "full_handle": "h2", "url": "/products/h2"}]

    def fetch(self, first_body):
        def fetch(url):
            if "/categories/" in url:
                return json.dumps(self.cat if "page=1" in url else [])
            if "/products/h1" in url:
                return json.dumps({"id": 1, "handle": "h1", "url": "/products/h1", "title": "A 空氣芯",
                                   "body_html": first_body,
                                   "variants": [{"id": 10, "sku": "CP-1", "price": 1, "available": True}]})
            raise carmall.Unreachable("reset (retry budget spent)")
        return fetch

    def test_drop_with_no_problem_so_far_is_unreachable(self):
        with self.assertRaises(carmall.Unreachable):
            self.build(fetch=self.fetch("<table><tr><td>品牌</td><td>車款</td><td>年份</td></tr>"
                                        "<tr><td>YAMAHA</td><td>YZF-R7</td><td>2021-</td></tr></table>"))

    def test_drop_after_a_problem_refuses_with_the_problem_kept(self):
        with self.assertRaises(finder_build.BuildRefused) as cm:
            self.build(fetch=self.fetch("<table><tr><td>品牌</td><td>車款</td><td>年份</td></tr>"
                                        "<tr><td>YAMAHA</td><td></td><td>2021-</td></tr></table>"))
        report = cm.exception.report
        self.assertTrue(any(l.startswith("PROBLEM") for l in report), report)
        self.assertTrue(report[-1].startswith("REFUSE"))


class FreshnessTest(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 22, 4, 0, tzinfo=dt.timezone.utc)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = freshness.ROOT
        freshness.ROOT = self.tmp.name

    def tearDown(self):
        freshness.ROOT = self.saved
        self.tmp.cleanup()

    def write(self, finder, generated):
        os.makedirs(os.path.join(self.tmp.name, finder), exist_ok=True)
        with open(os.path.join(self.tmp.name, finder, "data.json"), "w") as f:
            json.dump(built(generated), f)

    def test_nothing_stale(self):
        self.assertEqual(freshness.outputs([], self.NOW), {"stale": "false", "too_old": "false"})

    def test_kept_within_48h_is_not_too_old(self):
        self.write("pads", "2026-12-21T04:00:00Z")        # 24h
        o = freshness.outputs(["pads"], self.NOW)
        self.assertEqual((o["stale"], o["too_old"], o["stale_hours"]), ("true", "false", "24.0"))
        self.assertEqual(o["last_success"], "2026-12-21 12:00（台灣）")

    def test_kept_past_48h_is_too_old_and_named(self):
        self.write("pads", "2026-12-21T04:00:00Z")
        self.write("tires", "2026-12-19T16:00:00Z")       # 60h
        self.write("filters", "2026-12-19T22:00:00Z")     # 54h
        o = freshness.outputs(["pads", "tires", "filters"], self.NOW)
        self.assertEqual((o["too_old"], o["stale_hours"]), ("true", "60.0"))
        self.assertEqual(o["too_old_detail"],
                         "輪胎（2026-12-20 00:00（台灣），60 小時前）、空氣芯（2026-12-20 06:00（台灣），54 小時前）")

    def test_unknown_age_counts_as_too_old(self):
        self.write("pads", "not a date")
        o = freshness.outputs(["pads", "filters"], self.NOW)    # filters has no data.json at all
        self.assertEqual((o["too_old"], o["stale_hours"], o["last_success"]), ("true", "unknown", "不明"))


class BuildAllTest(unittest.TestCase):
    def test_worst(self):
        self.assertEqual(build_all.worst([0, 0, 0]), 0)
        self.assertEqual(build_all.worst([0, 4, 0]), 0)    # kept previous: freshness decides
        self.assertEqual(build_all.worst([3, 0, 4]), 3)
        self.assertEqual(build_all.worst([3, 1, 0]), 1)
        self.assertEqual(build_all.worst([0, 2, 0]), 1)    # a crash is never "fine"

    def test_keep_previous_then_outputs(self):
        with tempfile.TemporaryDirectory() as tmp, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            saved = (freshness.ROOT, build_all.RESULT, os.environ.pop("GITHUB_STEP_SUMMARY", None))
            freshness.ROOT, build_all.RESULT = tmp, os.path.join(tmp, "result.json")
            try:
                for f in ("filters", "pads"):            # tires has no previous data.json
                    os.makedirs(os.path.join(tmp, f))
                    with open(os.path.join(tmp, f, "data.json"), "w") as fh:
                        json.dump(built("2026-12-21T04:00:00Z"), fh)
                self.assertEqual(build_all.main(["--keep-previous", "down"]), 0)
                with open(build_all.RESULT) as fh:
                    self.assertEqual(json.load(fh), {"rc": 1, "stale": ["filters", "pads"]})
                out.seek(0); out.truncate(0)
                build_all.main(["--outputs"])
                lines = out.getvalue().splitlines()
            finally:
                freshness.ROOT, build_all.RESULT = saved[0], saved[1]
                if saved[2] is not None:
                    os.environ["GITHUB_STEP_SUMMARY"] = saved[2]
        self.assertIn("rc=1", lines)
        self.assertIn("stale=true", lines)

    def run_build(self, codes, previous=()):
        """build_all --no-fallback with each build's exit code faked; -> (exit, calls, result)."""
        calls, seq = [], list(codes)

        def call(cmd, env):
            calls.append((os.path.basename(cmd[1]), env.get("CARMALL_NO_FALLBACK")))
            return seq.pop(0)
        with tempfile.TemporaryDirectory() as tmp, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            saved = (build_all.subprocess.call, build_all.RESULT, freshness.ROOT,
                     os.environ.pop("GITHUB_STEP_SUMMARY", None))
            build_all.subprocess.call, build_all.RESULT, freshness.ROOT = call, os.path.join(tmp, "r.json"), tmp
            for f in previous:
                os.makedirs(os.path.join(tmp, f))
                with open(os.path.join(tmp, f, "data.json"), "w") as fh:
                    json.dump(built("2026-12-21T04:00:00Z"), fh)
            try:
                rc = build_all.main(["--no-fallback"])
                result = json.load(open(build_all.RESULT)) if os.path.exists(build_all.RESULT) else None
            finally:
                build_all.subprocess.call, build_all.RESULT, freshness.ROOT = saved[:3]
                if saved[3] is not None:
                    os.environ["GITHUB_STEP_SUMMARY"] = saved[3]
        return rc, calls, result, out.getvalue()

    def test_no_fallback_all_reached(self):
        rc, calls, result, _ = self.run_build([0, 3, 0])
        self.assertEqual(rc, 0)
        self.assertEqual(result, {"rc": 3, "stale": []})
        self.assertEqual([c[1] for c in calls], ["1", "1", "1"])

    def test_no_fallback_unreachable_hands_over_at_once(self):
        rc, calls, result, out = self.run_build([0, 4, 0])
        self.assertEqual(rc, build_all.EXIT_UNREACHABLE)
        self.assertEqual(len(calls), 2)                       # tires never started
        self.assertIsNone(result)                             # nothing handed on
        self.assertNotIn("::warning", out)

    def test_no_fallback_unreachable_after_a_data_problem_finishes_red(self):
        rc, calls, result, out = self.run_build([3, 4, 4], previous=("pads", "tires"))
        self.assertEqual(rc, 0)
        self.assertEqual(result, {"rc": 3, "stale": ["pads", "tires"]})
        self.assertIn("::warning title=來令片", out)           # the warning the hand-over skipped
        self.assertEqual(calls[2], ("build_tires.py", None))  # rest ran in fallback mode

    def test_unreachable_after_a_data_problem_without_previous_refuses(self):
        rc, _, result, _ = self.run_build([3, 4, 0])
        self.assertEqual(result, {"rc": 1, "stale": []})

    def test_bad_arguments(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(build_all.main(["--no-fallback", "x"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=1)
