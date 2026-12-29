"""scripts/bullbear_publish.py — 업로드 API 오류 상세 로깅 단위 테스트.

실제 네트워크·YouTube 호출 없음. googleapiclient 의 HttpError/ResumableUploadError 실제 클래스를
가짜 resp 로 만들어 검증한다. 기존 동작(exit 3, unknown 원장, 재업로드 금지)은 그대로인지도 함께 본다.
"""
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import bullbear_publish as bb

try:
    from googleapiclient.errors import HttpError, ResumableUploadError
except ImportError:  # pragma: no cover
    HttpError = ResumableUploadError = None

NOW = datetime(2026, 12, 16, 23, 0, tzinfo=timezone.utc)  # 2026-12-17 08:00 KST
VIDEO_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"x" * 2048
VIDEO_SHA = hashlib.sha256(VIDEO_BYTES).hexdigest()


class _FakeResp:
    def __init__(self, status=403, reason="Forbidden"):
        self.status = status
        self.reason = reason


def _meta(**overrides):
    meta = {
        "title": "테스트 제목",
        "description": "테스트 설명",
        "tags": ["미국증시"],
        "publish_at": "2026-12-17T00:00:00Z",
        "sha256": VIDEO_SHA,
        "size": len(VIDEO_BYTES),
        "run_date": "2026-12-17",
    }
    meta.update(overrides)
    return meta


def _quota_error_body(message="The user has exceeded the number of videos they may upload."):
    return json.dumps(
        {
            "error": {
                "code": 403,
                "message": message,
                "errors": [
                    {
                        "message": message,
                        "domain": "youtube.quota",
                        "reason": "uploadLimitExceeded",
                    }
                ],
            }
        }
    ).encode("utf-8")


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

    def get(self, url, **kwargs):
        return self._responses.pop(0)


class _FakeRequest:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc

    def next_chunk(self):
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


class ExtractApiErrorDetailTest(unittest.TestCase):
    @unittest.skipIf(ResumableUploadError is None, "googleapiclient 미설치")
    def test_resumable_upload_error_json_reason_and_message(self):
        exc = ResumableUploadError(_FakeResp(403), _quota_error_body())
        detail = bb.extract_api_error_detail(exc)
        self.assertIn("HTTP 403", detail)
        self.assertIn("reason=uploadLimitExceeded", detail)
        self.assertIn("message=The user has exceeded the number of videos they may upload.", detail)

    @unittest.skipIf(HttpError is None, "googleapiclient 미설치")
    def test_http_error_uses_status_code_fallback_and_non_json_body_prefix(self):
        body = b"<html>\xff\xfe upstream failure " + b"z" * 600
        exc = HttpError(_FakeResp(500), body)
        # resp.status 가 없는 구현(status_code 만 있는 경우)도 처리한다
        exc.resp = type("R", (), {"status_code": 500})()
        detail = bb.extract_api_error_detail(exc)
        self.assertIn("HTTP 500", detail)
        self.assertIn("body=<html>", detail)
        body_part = detail.split("body=", 1)[1]
        self.assertLessEqual(len(body_part), bb.MAX_ERROR_BODY_CHARS)
        self.assertNotIn("\xff", detail)
        # 원문 400자 뒤의 내용은 잘린다
        self.assertLess(detail.count("z"), bb.MAX_ERROR_BODY_CHARS)

    def test_json_without_reason_or_message_falls_back_to_body_prefix(self):
        class _Err(Exception):
            resp = _FakeResp(400)
            content = b'{"unexpected": "structure"}'

        detail = bb.extract_api_error_detail(_Err())
        self.assertIn("HTTP 400", detail)
        self.assertIn("body=", detail)
        self.assertIn("unexpected", detail)

    def test_json_message_without_errors_list_still_reported(self):
        class _Err(Exception):
            resp = _FakeResp(403)
            content = json.dumps({"error": {"code": 403, "message": "quota exhausted"}}).encode()

        detail = bb.extract_api_error_detail(_Err())
        self.assertIn("HTTP 403", detail)
        self.assertIn("message=quota exhausted", detail)
        self.assertNotIn("reason=", detail)

    def test_secrets_are_masked(self):
        secret_message = (
            "Authorization: Bearer ya29.A0ARrdaM-secretBearerValue1234567890 "
            '"access_token": "acc_secret_123", refresh_token=ref_secret_456, '
            "client_secret=cli_secret_789 "
            "longtok=" + "Q" * 32
        )
        exc_type = ResumableUploadError or Exception
        if ResumableUploadError is not None:
            exc = ResumableUploadError(_FakeResp(403), _quota_error_body(secret_message))
        else:  # pragma: no cover
            class _Err(Exception):
                resp = _FakeResp(403)
                content = _quota_error_body(secret_message)

            exc = _Err()
        detail = bb.extract_api_error_detail(exc)
        for secret in (
            "ya29.A0ARrdaM-secretBearerValue1234567890",
            "acc_secret_123",
            "ref_secret_456",
            "cli_secret_789",
            "Q" * 32,
        ):
            self.assertNotIn(secret, detail, msg=secret)
        self.assertIn("[REDACTED]", detail)
        self.assertIn("uploadLimitExceeded", detail)

    def test_sanitize_error_text_keeps_normal_text(self):
        text = "HTTP 403 quotaExceeded: The user has exceeded the number of videos."
        self.assertEqual(bb.sanitize_error_text(text), text)
        self.assertEqual(bb.sanitize_error_text("Bearer abcdefghijklmnop"), "Bearer [REDACTED]")
        self.assertIn("access_token=[REDACTED]", bb.sanitize_error_text("access_token=abc"))

    def test_extraction_failure_never_raises(self):
        class _Exploding(Exception):
            resp = _FakeResp(403)

            @property
            def content(self):
                raise RuntimeError("content property exploded")

        self.assertEqual(bb.extract_api_error_detail(_Exploding()), "")
        self.assertEqual(bb.extract_api_error_detail(RuntimeError("plain")), "")


class UploadErrorLoggingFlowTest(unittest.TestCase):
    def _body(self):
        return bb.build_insert_body(bb.validate_meta(_meta(), now=NOW))

    def _run_publish(self, ledger_path, youtube, session=None):
        return bb.publish(
            file_id="mp4FileId",
            meta_json=json.dumps(_meta()),
            ledger_path=ledger_path,
            youtube_service=youtube,
            session=session or _FakeSession([_FakeStreamResponse([VIDEO_BYTES])]),
            now=NOW,
            media_factory=lambda p: object(),
        )

    @unittest.skipIf(ResumableUploadError is None, "googleapiclient 미설치")
    def test_upload_scheduled_appends_detail_and_keeps_original_message(self):
        exc = ResumableUploadError(_FakeResp(403), _quota_error_body())
        youtube = _FakeYouTube(_FakeRequest(exc=exc))
        with self.assertRaises(bb.UploadOutcomeUnknown) as ctx:
            bb.upload_scheduled(youtube, "x.mp4", self._body(), media_factory=lambda p: object())
        message = str(ctx.exception)
        self.assertIn(
            "업로드 착수 후 예외(ResumableUploadError) — 결과 불명, 재업로드 금지. YouTube Studio 확인 필요",
            message,
        )
        self.assertIn("HTTP 403", message)
        self.assertIn("reason=uploadLimitExceeded", message)

    @unittest.skipIf(ResumableUploadError is None, "googleapiclient 미설치")
    def test_publish_unknown_ledger_and_reupload_guard_unchanged_with_detail(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.json"
            exc = ResumableUploadError(_FakeResp(403), _quota_error_body())
            youtube = _FakeYouTube(_FakeRequest(exc=exc))
            with self.assertRaises(bb.UploadOutcomeUnknown) as ctx:
                self._run_publish(ledger_path, youtube)
            self.assertIn("reason=uploadLimitExceeded", str(ctx.exception))
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertEqual(ledger["2026-12-17"]["status"], "unknown")
            self.assertEqual(ledger["2026-12-17"]["error"], "UploadOutcomeUnknown")
            self.assertIsNone(ledger["2026-12-17"]["video_id"])

            # 재실행은 즉시 중복 차단 — 재업로드 금지 가드는 그대로
            youtube2 = _FakeYouTube(_FakeRequest({"id": "VID2"}))
            with self.assertRaises(bb.DuplicatePublish):
                self._run_publish(ledger_path, youtube2)
            self.assertEqual(youtube2.videos().insert_calls, [])

    @unittest.skipIf(ResumableUploadError is None, "googleapiclient 미설치")
    def test_main_prints_detail_and_returns_exit_unknown(self):
        exc = ResumableUploadError(_FakeResp(403), _quota_error_body())
        youtube = _FakeYouTube(_FakeRequest(exc=exc))
        with self.assertRaises(bb.UploadOutcomeUnknown) as ctx:
            bb.upload_scheduled(youtube, "x.mp4", self._body(), media_factory=lambda p: object())
        buf = io.StringIO()
        with patch.object(bb, "publish", side_effect=ctx.exception):
            with redirect_stdout(io.StringIO()), redirect_stderr(buf):
                code = bb.main(["--file-id", "abc"])
        self.assertEqual(code, bb.EXIT_UNKNOWN)
        err = buf.getvalue()
        self.assertIn("[bullbear-bridge] 업로드 결과 불명:", err)
        self.assertIn("reason=uploadLimitExceeded", err)

    def test_extraction_failure_does_not_break_unknown_flow(self):
        class _Exploding(Exception):
            resp = _FakeResp(403)

            @property
            def content(self):
                raise RuntimeError("boom")

        youtube = _FakeYouTube(_FakeRequest(exc=_Exploding()))
        with self.assertRaises(bb.UploadOutcomeUnknown) as ctx:
            bb.upload_scheduled(youtube, "x.mp4", self._body(), media_factory=lambda p: object())
        message = str(ctx.exception)
        self.assertIn("업로드 착수 후 예외(_Exploding) — 결과 불명, 재업로드 금지", message)
        self.assertNotIn("API 오류:", message)
        self.assertIsInstance(ctx.exception.__cause__, _Exploding)

    def test_main_generic_error_includes_api_detail_and_masks_secrets(self):
        class _ApiErr(Exception):
            resp = _FakeResp(400)
            content = _quota_error_body("bad request access_token=leak_me_1234")

        buf = io.StringIO()
        with patch.object(bb, "publish", side_effect=_ApiErr("outer")):
            with redirect_stdout(io.StringIO()), redirect_stderr(buf):
                code = bb.main(["--file-id", "abc"])
        self.assertEqual(code, bb.EXIT_ERROR)
        err = buf.getvalue()
        self.assertIn("HTTP 400", err)
        self.assertIn("reason=uploadLimitExceeded", err)
        self.assertNotIn("leak_me_1234", err)
        self.assertIn("[REDACTED]", err)


if __name__ == "__main__":
    unittest.main()
