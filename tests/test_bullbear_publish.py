"""황소 vs 곰 브릿지(scripts/bullbear_publish.py · bullbear_publish.yml) 단위 테스트.

실행 없음 — 다운로드·YouTube·시계는 전부 가짜 객체로 대체한다.
unittest discover 와 pytest 양쪽에서 수집되도록 unittest.TestCase 로 작성한다.
"""
import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import bullbear_publish as bb

try:  # tests.yml 의 unittest 단계에는 pyyaml 이 없을 수 있다
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

ROOT = Path(__file__).resolve().parents[1]
# 정본 경로가 우선. GitHub App 연결에 workflows 권한이 없어 초기 PR 에서는
# docs/bullbear_publish.workflow.yml 로 스테이징한다(관리자가 .github/workflows 로 이동).
WORKFLOW_CANDIDATES = [
    ROOT / ".github" / "workflows" / "bullbear_publish.yml",
    ROOT / "docs" / "bullbear_publish.workflow.yml",
]
WORKFLOW = next((p for p in WORKFLOW_CANDIDATES if p.exists()), WORKFLOW_CANDIDATES[0])
NOW = datetime(2026, 12, 16, 23, 0, tzinfo=timezone.utc)  # 2026-12-17 08:00 KST
VIDEO_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"x" * 2048
VIDEO_SHA = hashlib.sha256(VIDEO_BYTES).hexdigest()


def _meta(**overrides):
    meta = {
        "title": "어제 미장, 황소가 이겼습니다 #Shorts",
        "description": "테스트 설명",
        "tags": ["미국증시", "쇼츠"],
        "publish_at": "2026-12-17T00:00:00Z",
        "sha256": VIDEO_SHA,
        "size": len(VIDEO_BYTES),
        "run_date": "2026-12-17",
    }
    meta.update(overrides)
    return meta


class _FakeStreamResponse:
    def __init__(self, chunks, *, status_code=200, headers=None):
        self._chunks = list(chunks)
        self.status_code = status_code
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, chunk_size=1024):
        for chunk in self._chunks:
            yield chunk


class _FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        resp = self._responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


class _FakeRequest:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.chunks = 0

    def next_chunk(self):
        self.chunks += 1
        if self.exc is not None:
            raise self.exc
        return None, self.response


class _FakeVideos:
    def __init__(self, request):
        self.request = request
        self.insert_calls = []

    def insert(self, **kwargs):
        self.insert_calls.append(kwargs)
        return self.request


class _FakeYouTube:
    def __init__(self, request):
        self._videos = _FakeVideos(request)

    def videos(self):
        return self._videos


def _ok_session():
    return _FakeSession([_FakeStreamResponse([VIDEO_BYTES[:100], VIDEO_BYTES[100:]])])


class UrlAndMetaTest(unittest.TestCase):
    def test_drive_download_url_and_validation(self):
        url = bb.drive_download_url("1KTU1ahSBaYBj4a7AOW9BHizp0_P4yvI3")
        self.assertEqual(
            url,
            "https://drive.google.com/uc?export=download&confirm=t&id=1KTU1ahSBaYBj4a7AOW9BHizp0_P4yvI3",
        )
        with self.assertRaises(bb.BridgeError):
            bb.drive_download_url("bad id/../x")

    def test_resolve_video_url_requires_exactly_one(self):
        self.assertEqual(bb.resolve_video_url(mp4_url="https://example.com/a.mp4"), "https://example.com/a.mp4")
        with self.assertRaises(bb.BridgeError):
            bb.resolve_video_url()
        with self.assertRaises(bb.BridgeError):
            bb.resolve_video_url(file_id="abc", mp4_url="https://example.com/a.mp4")
        with self.assertRaises(bb.BridgeError):
            bb.resolve_video_url(mp4_url="http://example.com/a.mp4")

    def test_parse_publish_at_normalizes_to_utc(self):
        dt = bb.parse_publish_at("2026-12-17T09:00:00+09:00")
        self.assertEqual(dt, datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(bb.parse_publish_at("2026-12-17T00:00:00Z"), dt)
        for bad in (None, "", "2026-12-17 00:00:00", "2026-12-17T00:00:00", "tomorrow"):
            with self.assertRaises(bb.BridgeError, msg=repr(bad)):
                bb.parse_publish_at(bad)

    def test_validate_meta_ok_and_run_date_from_publish_at_kst(self):
        meta = bb.validate_meta(_meta(run_date=None), now=NOW)
        self.assertEqual(meta["publish_at"], "2026-12-17T00:00:00Z")
        self.assertEqual(meta["run_date"], "2026-12-17")
        self.assertEqual(meta["category_id"], "27")
        # 2026-12-16T23:30Z = 2026-12-17 08:30 KST → 공개일 12-17
        meta2 = bb.validate_meta(_meta(run_date=None, publish_at="2026-12-16T23:30:00Z"), now=NOW)
        self.assertEqual(meta2["run_date"], "2026-12-17")
        self.assertEqual(meta2["publish_at"], "2026-12-16T23:30:00Z")

    def test_validate_meta_blocks_missing_publish_at_and_past_and_public(self):
        with self.assertRaises(bb.BridgeError) as ctx:
            bb.validate_meta(_meta(publish_at=None), now=NOW)
        self.assertIn("publishAt", str(ctx.exception).replace("publish_at", "publishAt"))
        with self.assertRaises(bb.BridgeError):
            bb.validate_meta(_meta(publish_at="2026-12-16T22:59:59Z"), now=NOW)
        for privacy in ("public", "unlisted"):
            with self.assertRaises(bb.BridgeError):
                bb.validate_meta(_meta(privacy=privacy), now=NOW)
        self.assertEqual(bb.validate_meta(_meta(privacy="private"), now=NOW)["run_date"], "2026-12-17")

    def test_validate_meta_blocks_missing_sha_title_and_bad_tags(self):
        with self.assertRaises(bb.BridgeError):
            bb.validate_meta(_meta(sha256=""), now=NOW)
        with self.assertRaises(bb.BridgeError):
            bb.validate_meta(_meta(sha256="abc"), now=NOW)
        with self.assertRaises(bb.BridgeError):
            bb.validate_meta(_meta(title=""), now=NOW)
        with self.assertRaises(bb.BridgeError):
            bb.validate_meta(_meta(title="가" * 101), now=NOW)
        with self.assertRaises(bb.BridgeError):
            bb.validate_meta(_meta(tags="not-a-list"), now=NOW)
        with self.assertRaises(bb.BridgeError):
            bb.validate_meta(_meta(size=bb.MAX_BYTES + 1), now=NOW)

    def test_resolve_meta_json_and_meta_id(self):
        meta = bb.resolve_meta(meta_json=json.dumps(_meta()))
        self.assertEqual(meta["title"], _meta()["title"])
        with self.assertRaises(bb.BridgeError):
            bb.resolve_meta(meta_json="{not json")
        with self.assertRaises(bb.BridgeError):
            bb.resolve_meta(meta_json="[]")
        with self.assertRaises(bb.BridgeError):
            bb.resolve_meta()
        with self.assertRaises(bb.BridgeError):
            bb.resolve_meta(meta_json="{}", meta_id="abc")
        resp = type("R", (), {"status_code": 200, "text": json.dumps(_meta())})()
        session = _FakeSession([resp])
        meta2 = bb.resolve_meta(meta_id="metaFileId", session=session)
        self.assertEqual(meta2["run_date"], "2026-12-17")
        self.assertIn("id=metaFileId", session.calls[0][0])


class DownloadTest(unittest.TestCase):
    def test_download_media_returns_sha_and_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "a.mp4"
            info = bb.download_media("https://example.com/a.mp4", dest, session=_ok_session())
            self.assertEqual(info["sha256"], VIDEO_SHA)
            self.assertEqual(info["size"], len(VIDEO_BYTES))
            self.assertEqual(dest.read_bytes(), VIDEO_BYTES)

    def test_download_media_blocks_html_and_oversize_and_http_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "a.mp4"
            html = _FakeSession([_FakeStreamResponse([b"<html>"], headers={"Content-Type": "text/html; charset=utf-8"})])
            with self.assertRaises(bb.BridgeError):
                bb.download_media("https://example.com/a", dest, session=html)
            big = _FakeSession([_FakeStreamResponse([b"x" * 600, b"y" * 600])])
            with self.assertRaises(bb.BridgeError):
                bb.download_media("https://example.com/a", dest, session=big, max_bytes=1000)
            err = _FakeSession([_FakeStreamResponse([], status_code=404)])
            with self.assertRaises(bb.BridgeError):
                bb.download_media("https://example.com/a", dest, session=err)
            declared = _FakeSession([_FakeStreamResponse([b"x"], headers={"Content-Length": str(bb.MAX_BYTES + 1)})])
            with self.assertRaises(bb.BridgeError):
                bb.download_media("https://example.com/a", dest, session=declared)


class UploadBodyTest(unittest.TestCase):
    def test_build_insert_body_sets_private_and_publish_at(self):
        meta = bb.validate_meta(_meta(), now=NOW)
        body = bb.build_insert_body(meta)
        self.assertEqual(body["status"]["privacyStatus"], "private")
        self.assertEqual(body["status"]["publishAt"], "2026-12-17T00:00:00Z")
        self.assertFalse(body["status"]["selfDeclaredMadeForKids"])
        self.assertEqual(body["snippet"]["title"], meta["title"])
        self.assertEqual(body["snippet"]["categoryId"], "27")
        with self.assertRaises(bb.BridgeError):
            bb.build_insert_body({**meta, "publish_at": None})

    def test_upload_scheduled_requires_publish_at_and_private(self):
        youtube = _FakeYouTube(_FakeRequest({"id": "VID"}))
        with self.assertRaises(bb.BridgeError):
            bb.upload_scheduled(youtube, "x.mp4", {"snippet": {}, "status": {"privacyStatus": "private"}},
                                media_factory=lambda p: object())
        with self.assertRaises(bb.BridgeError):
            bb.upload_scheduled(youtube, "x.mp4",
                                {"snippet": {}, "status": {"privacyStatus": "public", "publishAt": "2026-12-17T00:00:00Z"}},
                                media_factory=lambda p: object())
        self.assertEqual(youtube.videos().insert_calls, [])

    def test_upload_scheduled_success_returns_video_id(self):
        request = _FakeRequest({"id": "VID123"})
        youtube = _FakeYouTube(request)
        body = bb.build_insert_body(bb.validate_meta(_meta(), now=NOW))
        video_id = bb.upload_scheduled(youtube, "x.mp4", body, media_factory=lambda p: "MEDIA")
        self.assertEqual(video_id, "VID123")
        call = youtube.videos().insert_calls[0]
        self.assertEqual(call["part"], "snippet,status")
        self.assertEqual(call["media_body"], "MEDIA")

    def test_upload_scheduled_exception_or_missing_id_is_unknown(self):
        youtube = _FakeYouTube(_FakeRequest(exc=RuntimeError("timeout")))
        body = bb.build_insert_body(bb.validate_meta(_meta(), now=NOW))
        with self.assertRaises(bb.UploadOutcomeUnknown):
            bb.upload_scheduled(youtube, "x.mp4", body, media_factory=lambda p: object())
        youtube2 = _FakeYouTube(_FakeRequest({"kind": "youtube#video"}))
        with self.assertRaises(bb.UploadOutcomeUnknown):
            bb.upload_scheduled(youtube2, "x.mp4", body, media_factory=lambda p: object())


class PublishFlowTest(unittest.TestCase):
    def _run(self, *, ledger_path, youtube=None, session=None, meta=None, dry_run=False):
        return bb.publish(
            file_id="mp4FileId",
            meta_json=json.dumps(meta or _meta()),
            ledger_path=ledger_path,
            dry_run=dry_run,
            youtube_service=youtube,
            session=session or _ok_session(),
            now=NOW,
            media_factory=lambda p: object(),
        )

    def test_publish_uploads_and_records_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "artifacts/bullbear/ledger.json"
            youtube = _FakeYouTube(_FakeRequest({"id": "VID999"}))
            result = self._run(ledger_path=ledger_path, youtube=youtube)
            self.assertEqual(result["status"], "uploaded")
            self.assertEqual(result["video_id"], "VID999")
            self.assertEqual(result["publish_at"], "2026-12-17T00:00:00Z")
            body = youtube.videos().insert_calls[0]["body"]
            self.assertEqual(body["status"]["privacyStatus"], "private")
            self.assertEqual(body["status"]["publishAt"], "2026-12-17T00:00:00Z")
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertEqual(ledger["2026-12-17"]["status"], "uploaded")
            self.assertEqual(ledger["2026-12-17"]["video_id"], "VID999")

            # 같은 날 두 번째 실행은 다운로드조차 하지 않고 즉시 차단
            session2 = _ok_session()
            with self.assertRaises(bb.DuplicatePublish):
                self._run(ledger_path=ledger_path, youtube=_FakeYouTube(_FakeRequest({"id": "NOPE"})),
                          session=session2)
            self.assertEqual(session2.calls, [])

    def test_publish_hash_mismatch_blocks_before_upload_and_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            youtube = _FakeYouTube(_FakeRequest({"id": "VID"}))
            with self.assertRaises(bb.BridgeError):
                self._run(ledger_path=ledger_path, youtube=youtube,
                          meta=_meta(sha256="0" * 64, size=None))
            self.assertEqual(youtube.videos().insert_calls, [])
            self.assertFalse(ledger_path.exists())

    def test_publish_size_mismatch_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            with self.assertRaises(bb.BridgeError):
                self._run(ledger_path=ledger_path, youtube=_FakeYouTube(_FakeRequest({"id": "VID"})),
                          meta=_meta(size=len(VIDEO_BYTES) + 1))

    def test_publish_unknown_outcome_blocks_reupload(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            youtube = _FakeYouTube(_FakeRequest(exc=RuntimeError("connection reset")))
            with self.assertRaises(bb.UploadOutcomeUnknown):
                self._run(ledger_path=ledger_path, youtube=youtube)
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertEqual(ledger["2026-12-17"]["status"], "unknown")
            self.assertIsNone(ledger["2026-12-17"]["video_id"])
            # 재실행은 즉시 중복 차단 — 재업로드 금지
            youtube2 = _FakeYouTube(_FakeRequest({"id": "VID2"}))
            with self.assertRaises(bb.DuplicatePublish):
                self._run(ledger_path=ledger_path, youtube=youtube2)
            self.assertEqual(youtube2.videos().insert_calls, [])

    def test_publish_dry_run_downloads_validates_but_never_uploads_or_writes_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            youtube = _FakeYouTube(_FakeRequest({"id": "VID"}))
            result = self._run(ledger_path=ledger_path, youtube=youtube, dry_run=True)
            self.assertEqual(result["status"], "dry_run")
            self.assertEqual(result["sha256"], VIDEO_SHA)
            self.assertEqual(youtube.videos().insert_calls, [])
            self.assertFalse(ledger_path.exists())

    def test_publish_blocked_when_publish_at_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            youtube = _FakeYouTube(_FakeRequest({"id": "VID"}))
            with self.assertRaises(bb.BridgeError):
                self._run(ledger_path=ledger_path, youtube=youtube, meta=_meta(publish_at=""), )
            self.assertEqual(youtube.videos().insert_calls, [])
            self.assertFalse(ledger_path.exists())


class ReuploadTagTest(unittest.TestCase):
    """reupload_tag — 같은 공개일 재업로드를 원장 키 분리로만 허용한다."""

    EXISTING = {
        "2026-12-17": {
            "status": "uploaded",
            "video_id": "WRvf9vb67XI",
            "publish_at": "2026-12-17T00:00:00Z",
            "sha256": "0" * 64,
        }
    }

    def _run(self, ledger_path, meta, youtube, *, session=None, dry_run=False):
        return bb.publish(
            file_id="mp4FileId",
            meta_json=json.dumps(meta),
            ledger_path=ledger_path,
            dry_run=dry_run,
            youtube_service=youtube,
            session=session or _ok_session(),
            now=NOW,
            media_factory=lambda p: object(),
        )

    def _ledger(self, tmp):
        path = Path(tmp) / "artifacts/bullbear/ledger.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.EXISTING, ensure_ascii=False), encoding="utf-8")
        return path

    def test_validate_meta_builds_ledger_key(self):
        plain = bb.validate_meta(_meta(), now=NOW)
        self.assertIsNone(plain["reupload_tag"])
        self.assertEqual(plain["ledger_key"], "2026-12-17")
        tagged = bb.validate_meta(_meta(reupload_tag="v3"), now=NOW)
        self.assertEqual(tagged["reupload_tag"], "v3")
        self.assertEqual(tagged["ledger_key"], "2026-12-17#v3")
        self.assertEqual(tagged["run_date"], "2026-12-17")
        self.assertEqual(bb.validate_meta(_meta(reupload_tag="a_B-9"), now=NOW)["ledger_key"], "2026-12-17#a_B-9")
        for bad in ("v3!", "가나다", "x" * 17, "a b", "v3#v4"):
            with self.assertRaises(bb.BridgeError, msg=repr(bad)):
                bb.validate_meta(_meta(reupload_tag=bad), now=NOW)

    def test_tag_allows_upload_when_run_date_already_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = self._ledger(tmp)
            youtube = _FakeYouTube(_FakeRequest({"id": "V3VID"}))
            result = self._run(ledger_path, _meta(reupload_tag="v3"), youtube)
            self.assertEqual(result["status"], "uploaded")
            self.assertEqual(result["video_id"], "V3VID")
            self.assertEqual(result["run_date"], "2026-12-17")
            self.assertEqual(result["ledger_key"], "2026-12-17#v3")
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            # 기존 run_date 기록은 그대로 보존된다
            self.assertEqual(ledger["2026-12-17"]["video_id"], "WRvf9vb67XI")
            self.assertEqual(ledger["2026-12-17#v3"]["status"], "uploaded")
            self.assertEqual(ledger["2026-12-17#v3"]["video_id"], "V3VID")

    def test_same_tag_twice_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = self._ledger(tmp)
            self._run(ledger_path, _meta(reupload_tag="v3"), _FakeYouTube(_FakeRequest({"id": "V3VID"})))
            youtube2 = _FakeYouTube(_FakeRequest({"id": "NOPE"}))
            with self.assertRaises(bb.DuplicatePublish):
                self._run(ledger_path, _meta(reupload_tag="v3"), youtube2)
            self.assertEqual(youtube2.videos().insert_calls, [])

    def test_without_tag_still_blocked_before_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = self._ledger(tmp)
            session = _ok_session()
            youtube = _FakeYouTube(_FakeRequest({"id": "NOPE"}))
            with self.assertRaises(bb.DuplicatePublish):
                self._run(ledger_path, _meta(), youtube, session=session)
            self.assertEqual(session.calls, [])
            self.assertEqual(youtube.videos().insert_calls, [])
            self.assertEqual(json.loads(ledger_path.read_text(encoding="utf-8")), self.EXISTING)

    def test_tag_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = self._ledger(tmp)
            result = self._run(
                ledger_path, _meta(reupload_tag="v3"), _FakeYouTube(_FakeRequest({"id": "VID"})), dry_run=True
            )
            self.assertEqual(result["status"], "dry_run")
            self.assertEqual(result["ledger_key"], "2026-12-17#v3")
            self.assertEqual(json.loads(ledger_path.read_text(encoding="utf-8")), self.EXISTING)


class CliAndOutputsTest(unittest.TestCase):
    def test_write_github_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.txt"
            summary = Path(tmp) / "summary.md"
            env = {"GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary)}
            bb._write_github_outputs(
                {"status": "uploaded", "video_id": "VID999", "publish_at": "2026-12-17T00:00:00Z",
                 "run_date": "2026-12-17", "title": "제목"},
                env=env,
            )
            lines = out.read_text(encoding="utf-8").splitlines()
            self.assertIn("video_id=VID999", lines)
            self.assertIn("publish_at=2026-12-17T00:00:00Z", lines)
            self.assertIn("status=uploaded", lines)
            self.assertIn("youtube.com/watch?v=VID999", summary.read_text(encoding="utf-8"))

    def test_main_exit_codes(self):
        buf_out, buf_err = io.StringIO(), io.StringIO()
        for exc, code in (
            (bb.UploadOutcomeUnknown("x"), bb.EXIT_UNKNOWN),
            (bb.DuplicatePublish("x"), bb.EXIT_BLOCKED),
            (bb.BridgeError("x"), bb.EXIT_BLOCKED),
            (RuntimeError("x"), bb.EXIT_ERROR),
        ):
            with patch.object(bb, "publish", side_effect=exc):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    self.assertEqual(bb.main(["--file-id", "abc"]), code)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.txt"
            with patch.object(bb, "publish", return_value={"status": "dry_run", "run_date": "2026-12-17"}):
                with patch.dict(os.environ, {"GITHUB_OUTPUT": str(out)}, clear=False):
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(bb.main(["--file-id", "abc"]), bb.EXIT_OK)
            self.assertIn("status=dry_run", out.read_text(encoding="utf-8"))


class WorkflowContractTest(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_workflow_file_has_no_automatic_triggers(self):
        # workflow_dispatch 전용 — schedule/push/pull_request 트리거 금지
        for forbidden in ("\n  schedule:", "\n  push:", "\n  pull_request:", "\n  repository_dispatch:"):
            self.assertNotIn(forbidden, self.text)
        self.assertIn("workflow_dispatch:", self.text)

    @unittest.skipIf(yaml is None, "pyyaml 미설치 — 구조 검증은 건너뛴다")
    def test_workflow_contract(self):
        wf = yaml.safe_load(self.text)
        on = wf.get("on", wf.get(True))
        self.assertEqual(list(on.keys()), ["workflow_dispatch"])
        inputs = on["workflow_dispatch"]["inputs"]
        for key in ("file_id", "mp4_url", "meta_id", "meta_json", "dry_run"):
            self.assertIn(key, inputs)
        self.assertEqual(wf["permissions"], {"contents": "read"})
        self.assertEqual(wf["concurrency"], {"group": "bullbear-publish", "cancel-in-progress": False})
        job = wf["jobs"]["publish"]
        self.assertEqual(job["timeout-minutes"], 20)
        uses = [s.get("uses", "") for s in job["steps"]]
        self.assertTrue(uses[0].startswith("actions/checkout@"))
        self.assertTrue(any(u.startswith("actions/cache/restore@") for u in uses))
        self.assertTrue(any(u.startswith("actions/cache/save@") for u in uses))
        run_idx = next(i for i, s in enumerate(job["steps"]) if "run" in s and "bullbear_publish.py" in s["run"])
        restore_idx = next(i for i, u in enumerate(uses) if u.startswith("actions/cache/restore@"))
        save_step = next(s for s in job["steps"] if s.get("uses", "").startswith("actions/cache/save@"))
        self.assertLess(restore_idx, run_idx)
        self.assertEqual(save_step.get("if"), "always() && hashFiles('artifacts/bullbear/ledger.json') != ''")
        env = job["steps"][run_idx]["env"]
        self.assertEqual(env["YOUTUBE_REFRESH_TOKEN"], "${{ secrets.YOUTUBE_REFRESH_TOKEN }}")
        for key in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "BULLBEAR_FILE_ID", "BULLBEAR_MP4_URL",
                    "BULLBEAR_META_ID", "BULLBEAR_META_JSON", "BULLBEAR_DRY_RUN"):
            self.assertIn(key, env)
        self.assertIn("scripts/bullbear_publish.py", job["steps"][run_idx]["run"])


if __name__ == "__main__":
    unittest.main()
