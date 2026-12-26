import importlib.util
import io
import os
import re
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

REPO_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_DIR / "iptv-check.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("iptv_check", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeResp:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self.status = status

    def read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestDiagnoseFix(unittest.TestCase):
    def test_no_hardcoded_2000_timestamp_or_old_gateway(self):
        src = SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertNotIn("20000101000000", src, "must not hardcode year-2000 playseek timestamp")
        self.assertNotIn("10.187.224.1", src, "must not hardcode stale gateway 10.187.224.1")

    def test_build_diagnose_playseek_uses_utc8_last_2h_to_1h(self):
        mod = _load_module()
        self.assertTrue(hasattr(mod, "build_diagnose_playseek"), "missing build_diagnose_playseek helper")
        # 2026-12-26 10:15:30 UTC == 2026-12-26 18:15:30 UTC+8
        fixed_utc = datetime(2026, 12, 26, 10, 15, 30, tzinfo=timezone.utc)
        got = mod.build_diagnose_playseek(fixed_utc)
        self.assertEqual(got, "20261226161530-20261226171530")

    def test_diagnose_requests_dynamic_playseek_and_prints_watchdog_hint_on_503(self):
        mod = _load_module()
        m3u_bytes = (
            '#EXTM3U\n'
            '#EXTINF:-1 catchup="default" catchup-source="http://10.10.2.6:5140/CCTV/CCTV1/catchup?playseek=${(b)yyyyMMddHHmmss}-${(e)yyyyMMddHHmmss}",CCTV1\n'
            'http://10.10.2.6:5140/CCTV/CCTV1\n'
        ).encode("utf-8")

        requested_urls = []

        def fake_urlopen(req, timeout=5):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            requested_urls.append(url)
            if url.endswith("/playlist.m3u"):
                return _FakeResp(m3u_bytes, status=200)
            if "/CCTV/CCTV1/catchup?playseek=" in url:
                raise mod.urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)
            return _FakeResp(b"#EXTM3U\n", status=200)

        buf = io.StringIO()
        with patch.dict(os.environ, {"PROXY_URL": "http://10.10.2.6:5140"}, clear=False), \
             patch.object(mod, "load_config", return_value={}), \
             patch.object(mod.urllib.request, "urlopen", side_effect=fake_urlopen), \
             redirect_stdout(buf):
            rc = mod.main(["--diagnose"])

        self.assertEqual(rc, 0)
        out = buf.getvalue()
        catchup_urls = [u for u in requested_urls if "/CCTV/CCTV1/catchup?playseek=" in u]
        self.assertEqual(len(catchup_urls), 1)
        m = re.search(r"playseek=(\d{14})-(\d{14})$", catchup_urls[0])
        self.assertIsNotNone(m, f"unexpected catchup URL: {catchup_urls[0]}")
        tz8 = timezone(timedelta(hours=8))
        now8 = datetime.now(tz8)
        start_dt = datetime.strptime(m.group(1), "%Y%m%d%H%M%S").replace(tzinfo=tz8)
        end_dt = datetime.strptime(m.group(2), "%Y%m%d%H%M%S").replace(tzinfo=tz8)
        self.assertEqual(end_dt - start_dt, timedelta(hours=1))
        self.assertLess(abs((now8 - start_dt).total_seconds() - 7200), 120)
        self.assertIn("iptv-route-watchdog.sh", out)
        self.assertNotIn("10.187.224.1", out)


if __name__ == "__main__":
    unittest.main()
