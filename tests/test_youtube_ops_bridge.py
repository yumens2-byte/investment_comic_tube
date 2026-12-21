"""YouTube 운영 브릿지(scripts/youtube_ops_bridge.py · youtube_ops_bridge.workflow.yml) 단위 테스트.

실행 없음 — YouTube/YouTube Analytics API 는 전부 가짜 객체로 대체한다.
unittest discover 와 pytest 양쪽에서 수집되도록 unittest.TestCase 로 작성한다.
"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

from scripts import youtube_ops_bridge as yb

try:  # tests.yml 의 unittest 단계에는 pyyaml 이 없을 수 있다
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

ROOT = Path(__file__).resolve().parents[1]
# 정본 경로가 우선. GitHub App 연결에 workflows 권한이 없어 초기 PR 에서는
# docs/youtube_ops_bridge.workflow.yml 로 스테이징한다(관리자가 .github/workflows 로 이동).
WORKFLOW_CANDIDATES = [
    ROOT / ".github" / "workflows" / "youtube_ops_bridge.yml",
    ROOT / "docs" / "youtube_ops_bridge.workflow.yml",
]
WORKFLOW = next((p for p in WORKFLOW_CANDIDATES if p.exists()), WORKFLOW_CANDIDATES[0])


class _HttpErrorLike(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body}")
        self.status_code = status
        self.content = body.encode("utf-8")


class _Exec:
    def __init__(self, result=None, exc=None):
        self._result = result
        self._exc = exc

    def execute(self):
        if self._exc is not None:
            raise self._exc
        return self._result


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


class _Playlists:
    def __init__(self, yt):
        self.yt = yt

    def list(self, **kwargs):
        items = [{"id": p["id"], "snippet": {"title": p["title"]}} for p in self.yt.playlists_state]
        return _Exec({"items": items})

    def insert(self, part, body):
        self.yt.playlist_inserts.append(body)
        new_id = f"PL{self.yt.next_id}"
        self.yt.next_id += 1
        self.yt.playlists_state.append({"id": new_id, "title": body["snippet"]["title"]})
        return _Exec({"id": new_id})


class _PlaylistItems:
    def __init__(self, yt):
        self.yt = yt

    def list(self, part, playlistId, videoId, maxResults):
        hit = [x for x in self.yt.playlist_items if x == (playlistId, videoId)]
        return _Exec({"items": [{"id": "PLI"} for _ in hit]})

    def insert(self, part, body):
        snip = body["snippet"]
        pair = (snip["playlistId"], snip["resourceId"]["videoId"])
        self.yt.playlist_items.append(pair)
        self.yt.playlist_item_inserts.append(body)
        return _Exec({"id": "PLI-new"})


class _Thumbnails:
    def __init__(self, yt):
        self.yt = yt

    def set(self, videoId, media_body):
        if self.yt.thumbnail_error is not None:
            return _Exec(exc=self.yt.thumbnail_error)
        self.yt.thumbnail_calls.append(videoId)
        return _Exec({"items": [{"default": {"url": "x"}}]})


class _CommentThreads:
    def __init__(self, yt):
        self.yt = yt

    def list(self, **kwargs):
        vid = kwargs["videoId"]
        items = [{"snippet": {"topLevelComment": {"snippet": {"textOriginal": t}}}}
                 for t in self.yt.comments.get(vid, [])]
        return _Exec({"items": items})

    def insert(self, part, body):
        if self.yt.comment_error is not None:
            return _Exec(exc=self.yt.comment_error)
        snip = body["snippet"]
        vid = snip["videoId"]
        text = snip["topLevelComment"]["snippet"]["textOriginal"]
        self.yt.comments.setdefault(vid, []).append(text)
        self.yt.comment_inserts.append((vid, text))
        return _Exec({"snippet": {"topLevelComment": {"id": f"CMT{len(self.yt.comment_inserts)}"}}})


class _Channels:
    def __init__(self, yt):
        self.yt = yt

    def list(self, **kwargs):
        return _Exec({"items": [self.yt.channel]})


class _Videos:
    def __init__(self, yt):
        self.yt = yt

    def list(self, part, id):
        items = []
        for vid in id.split(","):
            if vid in self.yt.video_titles:
                items.append({"id": vid, "snippet": {"title": self.yt.video_titles[vid]}})
        return _Exec({"items": items})


class FakeYouTube:
    def __init__(self, *, playlists=None, channel=None, video_titles=None):
        self.playlists_state = list(playlists or [])
        self.next_id = 100
        self.playlist_inserts = []
        self.playlist_items = []
        self.playlist_item_inserts = []
        self.thumbnail_calls = []
        self.thumbnail_error = None
        self.comments = {}
        self.comment_inserts = []
        self.comment_error = None
        self.channel = channel or {
            "id": "UCxxxxABCDEFGH",
            "snippet": {"title": "투자히어로 EDTUnivers"},
            "status": {"longUploadsStatus": "eligible", "privacyStatus": "public", "isLinked": True},
            "contentDetails": {"relatedPlaylists": {"uploads": "UUxxxx"}},
            "statistics": {"subscriberCount": "3", "viewCount": "1000", "videoCount": "82"},
        }
        self.video_titles = video_titles or {}

    def playlists(self):
        return _Playlists(self)

    def playlistItems(self):
        return _PlaylistItems(self)

    def thumbnails(self):
        return _Thumbnails(self)

    def commentThreads(self):
        return _CommentThreads(self)

    def channels(self):
        return _Channels(self)

    def videos(self):
        return _Videos(self)


class _Reports:
    def __init__(self, analytics):
        self.analytics = analytics

    def query(self, **kwargs):
        if self.analytics.error is not None:
            return _Exec(exc=self.analytics.error)
        self.analytics.queries.append(kwargs)
        if "dimensions" not in kwargs:
            return _Exec({
                "columnHeaders": [{"name": n} for n in yb.ANALYTICS_TOTAL_METRICS.split(",")],
                "rows": [[1234, 56.7, 22.5, 64.2, 4, 1, 30, 5, 2]],
            })
        if kwargs.get("dimensions") == "day":
            return _Exec({
                "columnHeaders": [{"name": n} for n in ("day",) + tuple(yb.ANALYTICS_DAILY_METRICS.split(","))],
                "rows": [["2026-12-14", 500, 20.0, 2, 0], ["2026-12-15", 734, 36.7, 2, 1]],
            })
        return _Exec({
            "columnHeaders": [{"name": n} for n in ("video",) + tuple(yb.ANALYTICS_VIDEO_METRICS.split(","))],
            "rows": [["VID_A", 900, 40.1, 70.5, 3, 0], ["VID_B", 334, 16.6, 55.0, 1, 1]],
        })


class FakeAnalytics:
    def __init__(self, error=None):
        self.error = error
        self.queries = []

    def reports(self):
        return _Reports(self)


class _Creds:
    def __init__(self, token="ya29.FAKE"):
        self.token = token
        self.scopes = None


def _make_jpeg(path: Path, size=(1280, 720)):
    from PIL import Image

    Image.new("RGB", size, (10, 20, 30)).save(path, "JPEG", quality=85)
    return path


SCENES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.force-ssl " \
         "https://www.googleapis.com/auth/yt-analytics.readonly"


class ConfigAndCopyTest(unittest.TestCase):
    def test_four_playlists_and_marketcomic_title_matches_publisher(self):
        self.assertEqual(list(yb.PLAYLISTS.keys()), ["bullbear", "marketbrief", "marketcomic", "longform"])
        for slug, spec in yb.PLAYLISTS.items():
            self.assertTrue(spec["title"].strip())
            self.assertLessEqual(len(spec["title"]), 150)
            self.assertEqual(spec["privacy"], "public")
            self.assertIn("투자 판단의 근거가 아닙니다", spec["description"])
        from src.publisher import PLAYLIST_TITLE

        self.assertEqual(yb.PLAYLISTS["marketcomic"]["title"], PLAYLIST_TITLE)

    def test_cta_copy_contains_subscribe_and_playlist_cta(self):
        for slug in yb.PLAYLISTS:
            text = yb.build_comment_text(slug, "https://www.youtube.com/playlist?list=PL1")
            self.assertIn("https://www.youtube.com/playlist?list=PL1", text)
            self.assertIn("구독", text)
            no_url = yb.build_comment_text(slug, None)
            self.assertNotIn("{playlist_url}", no_url)
            self.assertIn(yb.PLAYLISTS[slug]["title"], no_url)
            footer = yb.build_description_footer(slug, "https://www.youtube.com/playlist?list=PL1")
            self.assertIn("구독", footer)
            self.assertIn("투자 판단의 근거가 아닙니다", footer)

    def test_validate_slug_and_video_ids(self):
        with self.assertRaises(yb.OpsError):
            yb.validate_slug("unknown")
        self.assertEqual(yb.parse_video_ids("abcDEF12345, abcDEF12345 ,xyzXYZ67890"), ["abcDEF12345", "xyzXYZ67890"])
        for bad in ("", "  ", "ab", "has space", "abc/def", None):
            with self.assertRaises(yb.OpsError, msg=repr(bad)):
                yb.parse_video_ids(bad)


class ProbeTest(unittest.TestCase):
    def test_fetch_token_scopes_and_interpretation(self):
        session = _FakeSession(_FakeResponse(200, {"scope": SCENES}))
        self.assertEqual(len(yb.fetch_token_scopes("tok", session=session)), 3)
        self.assertEqual(session.calls[0][0], yb.TOKENINFO_URL)
        self.assertEqual(session.calls[0][1]["params"], {"access_token": "tok"})
        with self.assertRaises(yb.OpsError):
            yb.fetch_token_scopes("tok", session=_FakeSession(_FakeResponse(400, {})))
        self.assertIn("verified", yb.interpret_channel_status("allowed"))
        self.assertIn("youtube.com/verify", yb.interpret_channel_status("eligible"))
        self.assertIn("disallowed", yb.interpret_channel_status("disallowed"))
        self.assertIn("unknown", yb.interpret_channel_status(None))

    def test_probe_reads_scopes_and_long_uploads_status(self):
        yt = FakeYouTube()
        creds = _Creds()
        session = _FakeSession(_FakeResponse(200, {"scope": SCENES}))
        result = yb.probe(yt, creds, tokeninfo_session=session)
        self.assertEqual(result["channel"]["title"], "투자히어로 EDTUnivers")
        self.assertEqual(result["channel"]["long_uploads_status"], "eligible")
        self.assertIn("not_verified", result["channel"]["long_uploads_verdict"])
        self.assertEqual(result["channel"]["uploads_playlist_id"], "UUxxxx")
        self.assertTrue(all(result["capabilities"].values()))
        self.assertNotIn("UCxxxxABCDEFGH", json.dumps(result))  # 채널 ID 마스킹
        lines = yb.probe_summary_lines(result)
        self.assertTrue(any("yt-analytics.readonly" in ln and "✅" in ln for ln in lines))

    def test_probe_flags_missing_analytics_scope(self):
        yt = FakeYouTube()
        session = _FakeSession(_FakeResponse(200, {"scope": SCENES.replace(yb.SCOPE_ANALYTICS, "")}))
        result = yb.probe(yt, _Creds(), tokeninfo_session=session)
        self.assertTrue(result["capabilities"]["force_ssl__playlist_thumbnail_comment_read"])
        self.assertFalse(result["capabilities"]["analytics_readonly__weekly_report"])


class PlaylistAndItemTest(unittest.TestCase):
    def test_ensure_all_playlists_creates_missing_and_is_idempotent(self):
        yt = FakeYouTube(playlists=[{"id": "PL-EXIST", "title": "EDT_UNIVERSE_INVEST_AREA99"}])
        rows = yb.ensure_all_playlists(yt)
        status = {r["slug"]: r["status"] for r in rows}
        self.assertEqual(status, {"bullbear": "created", "marketbrief": "created",
                                  "marketcomic": "exists", "longform": "created"})
        self.assertEqual(len(yt.playlist_inserts), 3)
        by_slug = {r["slug"]: r for r in rows}
        self.assertEqual(by_slug["marketcomic"]["id"], "PL-EXIST")
        self.assertEqual(by_slug["marketcomic"]["url"], "https://www.youtube.com/playlist?list=PL-EXIST")
        rows2 = yb.ensure_all_playlists(yt)
        self.assertTrue(all(r["status"] == "exists" for r in rows2))
        self.assertEqual(len(yt.playlist_inserts), 3)

    def test_playlists_dry_run_writes_nothing(self):
        yt = FakeYouTube()
        rows = yb.ensure_all_playlists(yt, dry_run=True)
        self.assertTrue(all(r["status"] == "would_create" and r["id"] is None for r in rows))
        self.assertEqual(yt.playlist_inserts, [])

    def test_add_video_to_playlist_idempotent(self):
        yt = FakeYouTube(playlists=[{"id": "PL1", "title": yb.PLAYLISTS["bullbear"]["title"]}])
        self.assertEqual(yb.add_video_to_playlist(yt, "PL1", "VID1"), "added")
        self.assertEqual(yb.add_video_to_playlist(yt, "PL1", "VID1"), "already")
        self.assertEqual(yb.add_video_to_playlist(yt, "PL1", "VID2", dry_run=True), "would_add")
        self.assertEqual(len(yt.playlist_item_inserts), 1)
        body = yt.playlist_item_inserts[0]
        self.assertEqual(body["snippet"]["resourceId"], {"kind": "youtube#video", "videoId": "VID1"})


class ThumbnailTest(unittest.TestCase):
    def test_validate_thumbnail_file_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = _make_jpeg(Path(tmp) / "ok.jpg")
            self.assertEqual(yb.validate_thumbnail_file(good), good)
            small = _make_jpeg(Path(tmp) / "small.jpg", (640, 360))
            with self.assertRaises(yb.OpsError):
                yb.validate_thumbnail_file(small)
            wide = _make_jpeg(Path(tmp) / "wide.jpg", (1280, 800))
            with self.assertRaises(yb.OpsError):
                yb.validate_thumbnail_file(wide)
            big = Path(tmp) / "big.jpg"
            big.write_bytes(b"\xff\xd8\xff" + b"0" * (yb.MAX_THUMBNAIL_BYTES + 10))
            with self.assertRaises(yb.OpsError):
                yb.validate_thumbnail_file(big)
            with self.assertRaises(yb.OpsError):
                yb.validate_thumbnail_file(Path(tmp) / "missing.png")

    def test_set_thumbnail_success_dry_run_and_channel_verification_403(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = _make_jpeg(Path(tmp) / "thumb.jpg")
            yt = FakeYouTube()
            res = yb.set_thumbnail(yt, "VID1", img, media_factory=lambda *a, **k: object())
            self.assertEqual(res["status"], "set")
            self.assertEqual(yt.thumbnail_calls, ["VID1"])
            yt2 = FakeYouTube()
            res = yb.set_thumbnail(yt2, "VID1", img, media_factory=lambda *a, **k: object(), dry_run=True)
            self.assertEqual(res["status"], "would_set")
            self.assertEqual(yt2.thumbnail_calls, [])
            yt3 = FakeYouTube()
            yt3.thumbnail_error = _HttpErrorLike(
                403, '{"error": {"errors": [{"reason": "forbidden", "message": '
                     '"The authenticated user doesn\'t have permissions to upload and set custom video thumbnails."}]}}'
            )
            with self.assertRaises(yb.PermissionRequired) as ctx:
                yb.set_thumbnail(yt3, "VID1", img, media_factory=lambda *a, **k: object())
            self.assertIn("youtube.com/verify", str(ctx.exception))
            self.assertIn("휴대전화 인증", str(ctx.exception))

    def test_download_thumbnail_rejects_http_and_oversize(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(yb.OpsError):
                yb.download_thumbnail("http://example.com/a.jpg", tmp)
            big = type("R", (), {"status_code": 200, "content": b"x" * (yb.MAX_THUMBNAIL_BYTES + 1)})()
            with self.assertRaises(yb.OpsError):
                yb.download_thumbnail("https://example.com/a.jpg", tmp,
                                      session=_FakeSession(big))
            ok = type("R", (), {"status_code": 200, "content": b"\xff\xd8\xff"})()
            p = yb.download_thumbnail("https://example.com/a.jpg?x=1", tmp, session=_FakeSession(ok))
            self.assertEqual(p.name, "thumbnail.jpg")


class CommentTest(unittest.TestCase):
    def test_insert_comment_dedupes_whitespace_and_reports_pin_note(self):
        yt = FakeYouTube()
        text = "오늘 미장 3줄 요약!\n구독하고 내일도 만나요."
        res = yb.insert_comment(yt, "VID1", text)
        self.assertEqual(res["status"], "inserted")
        self.assertIn("고정", res["pin_note"])
        again = yb.insert_comment(yt, "VID1", "오늘  미장 3줄 요약!\n구독하고 내일도 만나요.")
        self.assertEqual(again["status"], "already")
        self.assertEqual(len(yt.comment_inserts), 1)
        dry = yb.insert_comment(yt, "VID2", text, dry_run=True)
        self.assertEqual(dry["status"], "would_comment")
        self.assertNotIn("VID2", yt.comments)

    def test_insert_comment_errors(self):
        yt = FakeYouTube()
        with self.assertRaises(yb.OpsError):
            yb.insert_comment(yt, "VID1", "   ")
        yt.comment_error = _HttpErrorLike(403, '{"error": {"errors": [{"reason": "commentsDisabled"}]}}')
        with self.assertRaises(yb.OpsError) as ctx:
            yb.insert_comment(yt, "VID1", "hello")
        self.assertIn("댓글이 비활성화", str(ctx.exception))


class SyncTest(unittest.TestCase):
    def test_sync_series_end_to_end_and_rerun_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = _make_jpeg(Path(tmp) / "thumb.jpg")
            yt = FakeYouTube(playlists=[{"id": "PL-M", "title": "EDT_UNIVERSE_INVEST_AREA99"}])
            res = yb.sync_series(yt, series="bullbear", video_ids=["VID1", "VID2"], thumbnail_path=img,
                                 with_comment=True, dry_run=False, media_factory=lambda *a, **k: object())
            self.assertEqual(res["playlist"]["status"], "created")
            url = res["playlist"]["url"]
            self.assertEqual([r["playlist"] for r in res["rows"]], ["added", "added"])
            self.assertEqual([r["thumbnail"] for r in res["rows"]], ["set", "set"])
            self.assertEqual([r["comment"]["status"] for r in res["rows"]], ["inserted", "inserted"])
            self.assertEqual(yt.thumbnail_calls, ["VID1", "VID2"])
            self.assertTrue(all(url in text for _, text in yt.comment_inserts))
            res2 = yb.sync_series(yt, series="bullbear", video_ids=["VID1"], with_comment=True,
                                  media_factory=lambda *a, **k: object())
            self.assertEqual(res2["rows"][0]["playlist"], "already")
            self.assertEqual(res2["rows"][0]["comment"]["status"], "already")
            self.assertEqual(len(yt.comment_inserts), 2)

    def test_sync_attaches_partial_rows_on_permission_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = _make_jpeg(Path(tmp) / "thumb.jpg")
            yt = FakeYouTube(playlists=[{"id": "PL1", "title": yb.PLAYLISTS["bullbear"]["title"]}])
            yt.thumbnail_error = _HttpErrorLike(
                403, '{"error": {"errors": [{"reason": "forbidden", "message": '
                     '"The authenticated user doesn\'t have permissions to upload and set custom video thumbnails."}]}}'
            )
            with self.assertRaises(yb.PermissionRequired) as ctx:
                yb.sync_series(yt, series="bullbear", video_ids=["VID1", "VID2"], thumbnail_path=img,
                               media_factory=lambda *a, **k: object())
            self.assertEqual(getattr(ctx.exception, "partial_rows", []), [])


class AnalyticsTest(unittest.TestCase):
    def test_resolve_window_defaults_to_last_complete_7_days_kst(self):
        self.assertEqual(yb.resolve_window(days=7, today_kst=date(2026, 12, 21)), ("2026-12-14", "2026-12-20"))
        self.assertEqual(yb.resolve_window(days=1, today_kst=date(2026, 12, 21)), ("2026-12-20", "2026-12-20"))
        self.assertEqual(yb.resolve_window(start_date="2026-12-01", end_date="2026-12-07",
                                           today_kst=date(2026, 12, 21)), ("2026-12-01", "2026-12-07"))
        for kwargs in ({"days": 0}, {"days": 366}, {"start_date": "2026-12-01"},
                       {"start_date": "2026-12-08", "end_date": "2026-12-01"},
                       {"start_date": "2026-12-21", "end_date": "2026-12-22"}):
            with self.assertRaises(yb.OpsError, msg=repr(kwargs)):
                yb.resolve_window(today_kst=date(2026, 12, 21), **kwargs)

    def test_collect_weekly_analytics_structure_and_summary(self):
        yt = FakeYouTube(video_titles={"VID_A": "황소 vs 곰 #05", "VID_B": "70초 시황 #02"})
        an = FakeAnalytics()
        result = yb.collect_weekly_analytics(an, yt, days=7, today_kst=date(2026, 12, 21))
        self.assertEqual(result["start_date"], "2026-12-14")
        self.assertEqual(result["end_date"], "2026-12-20")
        self.assertEqual(result["totals"]["views"], 1234)
        self.assertEqual(len(result["daily"]), 2)
        self.assertEqual(result["top_videos"][0]["title"], "황소 vs 곰 #05")
        self.assertEqual(result["channel_statistics"]["subscriberCount"], "3")
        self.assertEqual(len(an.queries), 3)
        self.assertEqual(an.queries[0]["ids"], "channel==MINE")
        lines = yb.analytics_summary_lines(result)
        joined = "\n".join(lines)
        self.assertIn("2026-12-14 ~ 2026-12-20", joined)
        self.assertIn("1,234", joined)
        self.assertIn("64.2%", joined)
        self.assertIn("+3", joined)
        self.assertIn("황소 vs 곰 #05", joined)
        self.assertIn("2026-12-15", joined)

    def test_analytics_scope_error_maps_to_permission_required(self):
        an = FakeAnalytics(error=_HttpErrorLike(403, "Request had insufficient authentication scopes."))
        with self.assertRaises(yb.PermissionRequired) as ctx:
            yb.collect_weekly_analytics(an, FakeYouTube(), today_kst=date(2026, 12, 21))
        self.assertIn("issue_youtube_token.py", str(ctx.exception))

    def test_analytics_zero_views_message(self):
        lines = yb.analytics_summary_lines({
            "start_date": "2026-12-14", "end_date": "2026-12-20", "days": 7,
            "totals": {"views": 0}, "daily": [], "top_videos": [], "channel_statistics": {},
        })
        self.assertTrue(any("조회수 0" in ln for ln in lines))


class RunAndCliTest(unittest.TestCase):
    def test_run_playlists_writes_artifact_summary_and_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            yt = FakeYouTube(playlists=[{"id": "PL-M", "title": "EDT_UNIVERSE_INVEST_AREA99"}])
            out = Path(tmp) / "out.txt"
            summary = Path(tmp) / "summary.md"
            args = yb.build_parser().parse_args(["playlists"])
            env = {"GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary), "YOUTUBE_OPS_ARTIFACT_DIR": tmp}
            with patch.dict(os.environ, env, clear=False), redirect_stdout(io.StringIO()):
                code, lines = yb.run(args, youtube=yt, artifact_dir=Path(tmp))
            self.assertEqual(code, yb.EXIT_OK)
            data = json.loads((Path(tmp) / "playlists.json").read_text(encoding="utf-8"))
            self.assertEqual(len(data["playlists"]), 4)
            self.assertIn("bullbear_playlist_url=https://www.youtube.com/playlist?list=", out.read_text(encoding="utf-8"))
            self.assertIn("marketcomic", "\n".join(lines))

    def test_main_writes_step_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            with patch.object(yb, "run", return_value=(yb.EXIT_OK, ["### 제목", "- 내용"])):
                with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}, clear=False):
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(yb.main(["probe"]), yb.EXIT_OK)
            self.assertIn("### 제목", summary.read_text(encoding="utf-8"))

    def test_run_analytics_uses_window_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            yt = FakeYouTube(video_titles={})
            an = FakeAnalytics()
            args = yb.build_parser().parse_args(["analytics", "--days", "7"])
            with patch.object(yb, "resolve_window", return_value=("2026-12-14", "2026-12-20")):
                code, lines = yb.run(args, youtube=yt, analytics=an, artifact_dir=Path(tmp))
            self.assertEqual(code, yb.EXIT_OK)
            self.assertTrue((Path(tmp) / "analytics_weekly.json").exists())
            self.assertTrue(any("Analytics" in ln for ln in lines))
    def test_main_exit_codes(self):
        buf_out, buf_err = io.StringIO(), io.StringIO()
        for exc, code in (
            (yb.PermissionRequired("x"), yb.EXIT_PERMISSION),
            (yb.OpsError("x"), yb.EXIT_BLOCKED),
            (RuntimeError("x"), yb.EXIT_ERROR),
        ):
            with patch.object(yb, "run", side_effect=exc):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    self.assertEqual(yb.main(["probe"]), code)
        with patch.object(yb, "run", return_value=(yb.EXIT_OK, ["ok"])):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(yb.main(["probe"]), yb.EXIT_OK)


class WorkflowContractTest(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_workflow_file_has_no_automatic_triggers(self):
        for forbidden in ("\n  schedule:", "\n  push:", "\n  pull_request:", "\n  repository_dispatch:"):
            self.assertNotIn(forbidden, self.text)
        self.assertIn("workflow_dispatch:", self.text)

    @unittest.skipIf(yaml is None, "pyyaml 미설치 — 구조 검증은 건너뛴다")
    def test_workflow_contract(self):
        wf = yaml.safe_load(self.text)
        on = wf.get("on", wf.get(True))
        self.assertEqual(list(on.keys()), ["workflow_dispatch"])
        inputs = on["workflow_dispatch"]["inputs"]
        for key in ("action", "series", "video_ids", "thumbnail", "playlist_url", "comment_text",
                    "with_comment", "days", "start_date", "end_date", "dry_run"):
            self.assertIn(key, inputs)
        self.assertEqual(inputs["action"]["options"],
                         ["probe", "playlists", "add-to-playlist", "set-thumbnail", "comment", "sync", "analytics"])
        self.assertEqual(sorted(inputs["series"]["options"]), sorted(yb.PLAYLISTS.keys()))
        self.assertEqual(wf["permissions"], {"contents": "read"})
        self.assertEqual(wf["concurrency"], {"group": "youtube-ops-bridge", "cancel-in-progress": False})
        job = wf["jobs"]["run"]
        self.assertEqual(job["timeout-minutes"], 15)
        uses = [s.get("uses", "") for s in job["steps"]]
        self.assertTrue(uses[0].startswith("actions/checkout@"))
        self.assertTrue(any(u.startswith("actions/upload-artifact@") for u in uses))
        idx = next(i for i, s in enumerate(job["steps"]) if "run" in s and "youtube_ops_bridge.py" in s["run"])
        env = job["steps"][idx]["env"]
        self.assertEqual(env["YOUTUBE_REFRESH_TOKEN"], "${{ secrets.YOUTUBE_REFRESH_TOKEN }}")
        for key in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "INPUT_ACTION", "INPUT_DRY_RUN",
                    "INPUT_VIDEO_IDS", "INPUT_THUMBNAIL", "INPUT_WITH_COMMENT"):
            self.assertIn(key, env)
        self.assertIn("scripts/youtube_ops_bridge.py", job["steps"][idx]["run"])
        up = next(s for s in job["steps"] if s.get("uses", "").startswith("actions/upload-artifact@"))
        self.assertEqual(up["with"]["path"], "artifacts/youtube_ops/")


if __name__ == "__main__":
    unittest.main()
