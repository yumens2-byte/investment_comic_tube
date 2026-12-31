# `ryan_music` — RYAN RYU | EDT 세계관·음악 전용 자동화 패키지

기존 `'투자히어로 EDTUnivers'` 운영 코드(`main.py`, `src/*`, `scripts/*`, `.github/workflows/*`)를 **단 1줄도 수정하지 않고** 독립적으로 확장한 `RYAN RYU | EDT 세계관·음악` 전용 자동화 모듈입니다.

## 1. 완전 격리 원칙

| 격리 항목 | 기존 채널 (`투자히어로 EDTUnivers`) | 신규 패키지 (`RYAN RYU \| EDT 세계관·음악`) |
|---|---|---|
| 코드 경로 | `main.py`, `src/`, `scripts/` | `ryan_music/` + `tests/test_ryan_music.py` |
| OAuth Refresh Token | `YOUTUBE_REFRESH_TOKEN` | **`RYAN_YOUTUBE_REFRESH_TOKEN` 전용** (폴백 금지) |
| 산출물·원장 경로 | `artifacts/bullbear/`, Supabase | `artifacts/ryan_music/ledger.json` |
| 워크플로 concurrency | `bullbear-*`, `youtube-ops-bridge` | `ryan-music-shorts`, `ryan-music-ops-bridge` |

- `ryan_music/youtube_client.py`는 `RYAN_YOUTUBE_REFRESH_TOKEN`이 없을 때 기존 `YOUTUBE_REFRESH_TOKEN`으로 폴백하지 않고 즉시 `exit 4`로 차단합니다. 따라서 다른 채널로 오발행될 위험이 구조적으로 없습니다.

## 2. 포함 기능

1. **10곡 음원 카탈로그 (`ryan_music/catalog.json`)**
   - 부캐 `EDT UNIVERSE 26y` 8곡 + 본캐 `RECOMPILE` 2곡의 Drive ID, 32분 플리 챕터, 커버 키, 쇼츠 훅·제목·태그 프리셋 내장.
2. **Music-to-Shorts 자동 클리퍼 & 예약 발행기 (`python -m ryan_music.publish_shorts`)**
   - RMS 에너지 피크 자동 탐지 → 24초 하이라이트 추출 → 2-pass EBU R128 `-14.0 LUFS / -1.5 dBTP` 마스터링 → `1080×1920 30fps` 베이스 반응형 글로우 + 32밴드 FFT 스펙트럼 + YouTube Shorts 세이프존 합성.
   - 안전장치: 기본값 `dry_run`(외부 호출 0회), `--live` 시 `privacyStatus=private` + 미래 `publishAt` 강제, 중복 원장 차단, 업로드 중 예외 시 `unknown` 기록(재업로드 금지).
3. **전용 YouTube Ops Bridge (`python -m ryan_music.ops_bridge`)**
   - `probe` / `playlists` (5종 멱등 생성) / `add-to-playlist` / `comment` / `sync` / `analytics` (주간 성과 수집).

## 3. 로컬 실행 예시

```bash
# 1) 단위·통합 회귀 테스트 (기존 CI tests.yml 에서도 자동 실행됨)
python -m unittest tests/test_ryan_music.py -v

# 2) 로컬 파일로 9:16 쇼츠 dry-run 렌더링 (YouTube 호출 0회)
python -m ryan_music.publish_shorts \
  --track recompile \
  --audio-file /path/to/recompile.mp3 \
  --cover-file /path/to/cover_main_dev_3000.jpg \
  --publish-at 2027-01-20T13:00:00Z

# 3) RYAN RYU 채널 토큰/인증 상태 읽기 전용 점검
export RYAN_YOUTUBE_REFRESH_TOKEN='...'
python -m ryan_music.ops_bridge --action probe

# 4) 재생목록 5종 dry-run 점검 후 실제 생성
python -m ryan_music.ops_bridge --action playlists --dry-run
python -m ryan_music.ops_bridge --action playlists
```

## 4. GitHub Actions 활성화 절차

1. **전용 Secret 등록** (Repository Settings → Secrets → Actions):
   - 필수: `RYAN_YOUTUBE_REFRESH_TOKEN` (`RYAN RYU | EDT 세계관·음악` 채널로 동의 발급, `youtube.force-ssl` + `yt-analytics.readonly` 스코프 권장)
   - 선택: `RYAN_YOUTUBE_CLIENT_ID`, `RYAN_YOUTUBE_CLIENT_SECRET` (미등록 시 같은 Google Cloud OAuth 앱의 `YOUTUBE_CLIENT_ID` / `YOUTUBE_CLIENT_SECRET` 재사용)
2. **워크플로 활성화** (PR #32/#34와 동일한 스테이징 승격):
   ```bash
   git mv ryan_music/workflows/ryan_music_shorts.workflow.yml .github/workflows/ryan_music_shorts.yml
   git mv ryan_music/workflows/ryan_music_ops_bridge.workflow.yml .github/workflows/ryan_music_ops_bridge.yml
   ```
3. **1차 검증**: `ryan-music-ops-bridge`에서 `action=probe` → `action=playlists` (`dry_run=true` → `false`) 순으로 확인.

## 5. 3-Tier 캐논 캐릭터 MV 확장 (`mv_generator.py`)

기존 YouTube 확정 레퍼런스(`assets/refs/ref_edt_rcl07b.png`, `ref_fg01_v3.png`, `ref_lev01.png` 및 `src/cast/_canon_data.json`)를 **읽기 전용**으로 참조하고, 본캐 개발자 레퍼런스(`ryan_music/refs/ref_main_dev.png`)를 더해 곡 분위기에 맞는 4컷 캐릭터 영상을 생성합니다.

- **Tier 1 (`--tier 2.5d`, 약 \$0.27/편)**: 4컷 9:16 키프레임 → FFmpeg 2.5D Ken Burns(줌/팬) + 컷 전환 비트 플래시 + 세이프존 자막·스펙트럼 + `-14 LUFS`
- **Tier 2 (`--tier i2v`, 약 \$1.71/편)**: 4컷 키프레임 → `fal_client` i2v 4컷 × 6초
- **Tier 3 (`--tier loop`, 약 \$0.43/곡)**: 3분/32분 플레이리스트용 16:9 6초 심리스 루프
- **캐논 락 린터 (`mood_storyboard.py`)**: EDT 미등장 컷의 `D emblem` 차단, LEV-01 수인/기계갑주 금지, FG-01 단발/포니테일 금지, 화면 텍스트·립싱크 금지 강제.
- **비용 가드 (`CostGuard`)**: `RYAN_MV_RUN_CAP_USD`(기본 `\$2.50`), `RYAN_MV_MONTH_CAP_USD`(기본 `\$15.00`) 초과 시 유료 API 호출 전 차단.

```bash
# 스토리보드·캐논 린트·예상 비용 점검 (유료 호출 0회)
python -m ryan_music.mv_generator --track rise_up_edt --tier 2.5d

# 로컬 키프레임 4장으로 2.5D 캐릭터 쇼츠 MV 렌더링 ($0 API)
python -m ryan_music.mv_generator \
  --track rise_up_edt --tier 2.5d \
  --audio-file /path/to/rise_up_edt.mp4 \
  --keyframes-dir /path/to/cut1_to_cut4_dir
```

## 6. 롤백

기존 파일을 수정하지 않았으므로 아래 한 줄로 완전히 제거됩니다:

```bash
rm -rf ryan_music tests/test_ryan_music.py tests/test_ryan_music_mv.py artifacts/ryan_music
```
