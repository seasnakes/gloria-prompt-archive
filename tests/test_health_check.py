import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
import unittest
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
TZ = ZoneInfo("Asia/Shanghai")


def load_health_check():
    spec = importlib.util.spec_from_file_location("health_check", ROOT / "scripts" / "health-check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hc = load_health_check()


class HealthCheckTests(unittest.TestCase):
    def test_extract_iframe_url_and_version_id(self):
        html = (
            '<div class="toy-shell-stage">'
            '<iframe src="https://www.bilibilitoy.com/toy/gloria/42481513136128-v175705/index.html"></iframe>'
            "</div>"
        )
        url = hc.extract_iframe_url_from_html(html)
        self.assertEqual(
            url, "https://www.bilibilitoy.com/toy/gloria/42481513136128-v175705/index.html"
        )
        self.assertEqual(hc.extract_version_id_from_path("/toy/gloria/42481513136128-v175705/index.html"), 175705)

    def test_superseded_failure_is_treated_as_historical(self):
        now = datetime(2027, 1, 1, 9, 0, tzinfo=TZ)
        runs = [
            {
                "id": 200,
                "run_number": 20,
                "event": "schedule",
                "status": "completed",
                "conclusion": "success",
                "created_at": "2026-12-31T20:00:00Z",
                "updated_at": "2026-12-31T20:15:00Z",
                "html_url": "https://github.com/seasnakes/gloria-prompt-archive/actions/runs/200",
            },
            {
                "id": 199,
                "run_number": 19,
                "event": "schedule",
                "status": "completed",
                "conclusion": "failure",
                "created_at": "2026-12-31T14:00:00Z",
                "updated_at": "2026-12-31T14:10:00Z",
                "html_url": "https://github.com/seasnakes/gloria-prompt-archive/actions/runs/199",
            },
        ]
        res = hc.evaluate_workflow_runs("pages.yml", runs, now)
        self.assertTrue(res["ok"])
        self.assertIsNone(res["unrecoveredFailure"])

    def test_unrecovered_failure_and_stale_sync_are_flagged(self):
        now = datetime(2027, 1, 2, 9, 0, tzinfo=TZ)
        runs = [
            {
                "id": 201,
                "run_number": 21,
                "event": "schedule",
                "status": "completed",
                "conclusion": "failure",
                "created_at": "2027-01-01T20:00:00Z",
                "updated_at": "2027-01-01T20:10:00Z",
                "html_url": "https://github.com/seasnakes/gloria-prompt-archive/actions/runs/201",
            },
            {
                "id": 198,
                "run_number": 18,
                "event": "schedule",
                "status": "completed",
                "conclusion": "success",
                "created_at": "2026-12-31T20:00:00Z",
                "updated_at": "2026-12-31T20:15:00Z",
                "html_url": "https://github.com/seasnakes/gloria-prompt-archive/actions/runs/198",
            },
        ]
        res = hc.evaluate_workflow_runs("pages.yml", runs, now)
        self.assertFalse(res["ok"])
        self.assertEqual(res["unrecoveredFailure"]["runNumber"], 21)
        self.assertTrue(any("超过 24 小时" in msg for msg in res["issues"]))

    def test_catalog_media_thresholds_and_no_url_leak(self):
        now = datetime(2027, 1, 1, 9, 0, tzinfo=TZ)
        secret_cover = "https://internal-api-drive-stream.feishu.cn/space/api/box/stream/download/all/SECRET_TOKEN_XYZ"
        catalog = {
            "count": 10,
            "updatedAt": (now - timedelta(hours=5)).isoformat(),
            "mediaExpiresAt": (now + timedelta(hours=19)).isoformat(),
            "items": [{"id": f"id{i}", "cover": secret_cover} for i in range(10)],
        }
        ok_res = hc.evaluate_catalog_media(
            catalog,
            referer="https://www.bilibilitoy.com/toy/gloria/v1/index.html",
            now=now,
            cover_verifier=lambda u, r: {"status": 200, "contentType": "image/jpeg", "ok": True},
        )
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["coversPassed"], 6)
        self.assertNotIn("SECRET_TOKEN_XYZ", str(ok_res))

        expiring = dict(catalog, mediaExpiresAt=(now + timedelta(hours=6)).isoformat())
        warn_res = hc.evaluate_catalog_media(
            expiring,
            referer="https://www.bilibilitoy.com/toy/gloria/v1/index.html",
            now=now,
            cover_verifier=lambda u, r: {"status": 200, "contentType": "image/jpeg", "ok": True},
        )
        self.assertFalse(warn_res["ok"])
        self.assertTrue(any("不足 10 小时" in msg for msg in warn_res["issues"]))

    def test_markdown_report_separates_bilibili_and_pages_and_redacts_secrets(self):
        result = {
            "ok": False,
            "checkedAt": "2027-01-01 09:00:00",
            "workflows": {},
            "toy": {
                "status": "published",
                "versionId": 175705,
                "submitTime": "2027-01-01 04:14:34",
                "publishedAt": "2027-01-01 04:15:15",
            },
            "bilibiliBrowser": {"ok": False, "verified": False},
            "bilibiliMedia": None,
            "pagesMedia": {
                "ok": True,
                "count": 8964,
                "coversPassed": 6,
                "coversTotal": 6,
                "mediaExpiresAt": "2027-01-02 04:12:55",
                "remainingHours": 19.2,
            },
            "issues": ["B 站正式入口触发登录门禁（__TOY_LOGIN_GATE__）"],
        }
        report = hc.build_markdown_report(result, "seasnakes/gloria-prompt-archive")
        self.assertIn("未直接核验", report)
        self.assertIn("不替代 B 站正式页", report)
        self.assertIn("https://www.bilibili.com/toy/gloria/index.html", report)
        self.assertNotIn("internal-api-drive-stream", report)


if __name__ == "__main__":
    unittest.main()
