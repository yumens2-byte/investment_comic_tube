# YouTube 운영 브릿지 — 재생목록 · 썸네일 · CTA 댓글 · 주간 Analytics

`scripts/youtube_ops_bridge.py` · `.github/workflows/youtube_ops_bridge.yml` (스테이징: `docs/youtube_ops_bridge.workflow.yml`)

기존 운영 코드(`src/publisher.py`, `scripts/bullbear_publish.py`, `scripts/collect_performance.py`,
`scripts/issue_youtube_token.py`)를 **한 줄도 수정하지 않고**, 이미 올라간 영상과 앞으로의 시리즈 영상에
"기초 체력" 세팅을 채우는 **수동 전용(workflow_dispatch)** 신규 브릿지다. 새 Secret 은 없다.

## 1. 배경 — 무엇이 막혀 있었고, 무엇이 실제 원인인가

| 항목 | 확인된 사실 | 근거 |
|---|---|---|
| 현재 `YOUTUBE_REFRESH_TOKEN` 스코프 | 이미 `youtube.force-ssl` **보유** (upload 단독이 아님) | 12-17~12-19 Ep.80~82 실행 로그 `playlist_added ... EDT_UNIVERSE_INVEST_AREA99`, 12-20 `YouTube Performance Collector`(live) 81행 수집 성공 |
| 썸네일 403 | **스코프 문제가 아니다.** `thumbnails.set` 은 `youtube.upload` 만으로도 허용된다. 원문 `The authenticated user doesn't have permissions to upload and set custom video thumbnails.` → **채널 휴대전화 인증(youtube.com/verify) 미완료** | Ep.82 run `50332357444` 로그, Google `thumbnails.set` 문서, `src/publisher.py` CAST 주석 |
| 주간 Analytics | `yt-analytics.readonly` 는 **Analytics API 전용** 스코프다. 현재 보유 여부 미확인(호출 코드가 없었다). `scripts/issue_youtube_token.py` v1.2.0 은 이 스코프를 이미 요청한다 | `scripts/issue_youtube_token.py` SCOPES |
| 재생목록 | 일간 코믹 라인만 기존 재생목록 `EDT_UNIVERSE_INVEST_AREA99` 에 자동 추가된다. 황소 vs 곰 브릿지는 재생목록·썸네일을 건드리지 않는다 | `src/publisher.py::add_to_playlist`, `scripts/bullbear_publish.py` |

→ 마스터가 PC 에서 할 일은 두 갈래다. ① **채널 휴대전화 인증**(썸네일 403 해소, 필수) ②
**토큰 재발급**(`yt-analytics.readonly` 취득, 주간 Analytics 에 필요).

## 2. 재생목록 4종 설계

| 슬러그 | 재생목록 제목 (`PLAYLISTS[slug].title`) | 담는 영상 | 공개 | 운영 규칙 |
|---|---|---|---|---|
| `bullbear` | `🐂 황소 vs 곰 \| 미장 데일리 쇼츠` | 황소 vs 곰 미장 데일리 쇼츠 (화~토 09:00 KST, 17~18초) | 공개 | 새 편이 공개되면 `sync --series bullbear` 로 추가 |
| `marketbrief` | `📈 70초 데일리 시황 \| 오늘 미장 3줄` | 70초 데일리 시황 숏츠 (45~60초 세로) | 공개 | 파일럿 승인 후 라인 가동 시부터 추가 |
| `marketcomic` | `EDT_UNIVERSE_INVEST_AREA99` | EDT 투자코믹 일간 롱폼/쇼츠 (10:17 KST 라인) | 공개 | **기존 제목 유지** — `src/publisher.py` 의 `PLAYLIST_TITLE` 이 제목으로 찾으므로 이름을 바꾸면 새 재생목록이 생긴다 |
| `longform` | `📊 롱폼 분석 \| 미장 깊이보기` | 미국장 롱폼 분석 영상 (첫 롱폼 제작 시) | 공개 | 롱폼 1편 공개 전까지 빈 재생목록으로 두어도 무방 |

재생목록 설명(생성 시 자동 입력)은 `PLAYLISTS[slug]["description"]` 에 있으며 모두
`※ 투자 판단의 근거가 아닙니다.` 로 끝난다. 제목은 **정확 일치** 로 찾는다(부분 일치 아님).

## 3. 설명란 · 고정댓글 CTA 표준 문안

브릿지의 `CTA_PRESETS` 와 같은 문안이다. `{playlist_url}` 에는 `playlists`/`add-to-playlist` 실행 결과의
`https://www.youtube.com/playlist?list=…` 를 채운다. URL 이 없으면 재생목록 **이름**으로 안내한다.

### 황소 vs 곰 (`bullbear`)

- **고정댓글**
  ```
  🐂 황소가 오늘 미장을 이겼습니다.
  다음 편은 내일 아침 9시! 구독하고 내일 결과를 가장 먼저 확인하세요.
  ▶ 전편 모아보기: {playlist_url}
  ```
- **설명란 하단**
  ```
  ▶ 황소 vs 곰 시리즈 전편 보기: {playlist_url}
  ⏰ 매일 아침 9시(KST) 새 전투 공개 · 구독하고 놓치지 마세요
  ※ 투자 판단의 근거가 아닙니다.
  ```

### 70초 데일리 시황 (`marketbrief`)

- **고정댓글**
  ```
  오늘 미장 3줄 요약 끝! 내일 아침도 70초로 만나요.
  구독하면 내일 시황도 바로 알려드립니다.
  ▶ 지난 시황 모아보기: {playlist_url}
  ```
- **설명란 하단**
  ```
  ▶ 70초 데일리 시황 전편 보기: {playlist_url}
  ⏰ 매일 아침 70초 · 구독하고 오늘 미장을 놓치지 마세요
  ※ 투자 판단의 근거가 아닙니다.
  ```

### 시장 코믹스 (`marketcomic`)

- **고정댓글**
  ```
  오늘의 시장 히어로, 어떠셨나요? 내일 편도 기대해 주세요.
  구독하고 전편을 재생목록에서 이어 보세요.
  ▶ 전편 모아보기: {playlist_url}
  ```
- **설명란 하단**
  ```
  ▶ EDT 투자코믹 전편 보기: {playlist_url}
  ⏰ 매일 오전 10시 17분(KST) 새 편 공개 · 구독하고 놓치지 마세요
  ※ 투자 판단의 근거가 아닙니다.
  ```

### 롱폼 분석 (`longform`)

- **고정댓글**
  ```
  끝까지 봐 주셔서 감사합니다.
  구독하고 다음 분석 영상도 가장 먼저 받아 보세요.
  ▶ 분석 시리즈 전편 보기: {playlist_url}
  ```
- **설명란 하단**
  ```
  ▶ 미장 깊이보기 전편 보기: {playlist_url}
  ⏰ 구독하면 다음 분석 영상을 가장 먼저 받아 봅니다
  ※ 투자 판단의 근거가 아닙니다.
  ```

### 썸네일 템플릿 (16:9 · 1280×720 · JPEG)

| 파일 | 용도 |
|---|---|
| `docs/thumbnails/thumb_bullbear_1280x720.jpg` | 황소 vs 곰 시리즈 (문안 예시: `황소 vs 곰` / `오늘 미장, 누가 이겼나?`) |
| `docs/thumbnails/thumb_bullbear_template_1280x720.jpg` | 같은 그림의 **텍스트 없는 베이스** |
| `docs/thumbnails/thumb_marketbrief_1280x720.jpg` | 70초 데일리 시황 (문안 예시: `오늘 미장, 3줄 요약`) |
| `docs/thumbnails/thumb_marketbrief_template_1280x720.jpg` | 같은 그림의 **텍스트 없는 베이스** |

두 템플릿 모두 YouTube 요구 규격(1280×720, 2MB 이하, JPEG/PNG)을 통과한다.

## 4. 브릿지 사용법 (workflow_dispatch 전용)

```bash
# 1) 토큰 스코프·채널 인증 상태 읽기 전용 점검 (토큰 보유 스코프를 tokeninfo 로 그대로 출력)
gh workflow run youtube_ops_bridge.yml -f action=probe

# 2) 재생목록 4종 생성(멱등) — 먼저 dry_run 으로 확인
gh workflow run youtube_ops_bridge.yml -f action=playlists -f dry_run=true
gh workflow run youtube_ops_bridge.yml -f action=playlists

# 3) 시리즈 일괄 적용: 재생목록 추가 → 썸네일 → (선택) CTA 댓글
gh workflow run youtube_ops_bridge.yml -f action=sync -f series=bullbear \
  -f video_ids=myAJuz_5g_s,y6FptMuTbWE,adUv3Obsjxs \
  -f thumbnail=docs/thumbnails/thumb_bullbear_1280x720.jpg -f with_comment=true -f dry_run=true
gh workflow run youtube_ops_bridge.yml -f action=sync -f series=bullbear \
  -f video_ids=myAJuz_5g_s,y6FptMuTbWE,adUv3Obsjxs \
  -f thumbnail=docs/thumbnails/thumb_bullbear_1280x720.jpg -f with_comment=true

# 4) 주간 Analytics 리포트 (기본: 어제 KST 기준 직전 7일)
gh workflow run youtube_ops_bridge.yml -f action=analytics -f days=7
```

| action | 하는 일 | 스코프 | 멱등/안전 |
|---|---|---|---|
| `probe` | `tokeninfo` 로 실제 부여 스코프 · `channels.list(part=status)` 의 `longUploadsStatus` · 업로드 재생목록 ID · 채널 통계 | read | 쓰기 없음 |
| `playlists` | 4종 재생목록을 제목 일치로 찾고 없으면 `playlists.insert` | force-ssl | 이미 있으면 `exists` |
| `add-to-playlist` | 영상 → 시리즈 재생목록 (`playlistItems.insert`) | force-ssl | 이미 있으면 `already` |
| `set-thumbnail` | 영상 커스텀 썸네일 (`thumbnails.set`) — 16:9·1280×720↑·2MB↓·JPEG/PNG 검증 | force-ssl (+채널 인증) | 403 원인별 안내 |
| `comment` | 시리즈 표준 CTA 댓글 (`commentThreads.insert`) — 직접 문안 `comment_text` 도 가능 | force-ssl | 같은 문안 있으면 `already` |
| `sync` | 위 세 가지를 한 번에 | force-ssl (+채널 인증) | 각 단계 멱등 |
| `analytics` | YouTube Analytics API v2 주간 리포트 (합계·일별·상위 영상·채널 누적) | **yt-analytics.readonly** | 읽기 전용 |

### 종료 코드

| 코드 | 의미 | 대응 |
|---|---|---|
| 0 | 성공 | step summary·아티팩트 확인 |
| 2 | 입력·검증 차단 (잘못된 video_id·썸네일 규격·댓글 비활성 등) | 메시지의 항목 수정 |
| 4 | **권한·동의 필요** — 스코프 부족(재발급 필요) 또는 **채널 휴대전화 인증 필요** | `scripts/issue_youtube_token.py` 재발급 또는 `https://www.youtube.com/verify` |
| 1 | 기타 오류 | 로그 확인 |

### 알아둘 한계

- **댓글 고정(pin)은 YouTube Data API 가 지원하지 않는다.** `comment`/`sync` 는 최상위 댓글만 만든다 —
  고정은 YouTube Studio 앱에서 1탭이 필요하다.
- **썸네일은 채널 휴대전화 인증 없이는 403** 이다. 토큰을 재발급해도 해소되지 않는다.
- **`yt-analytics.readonly`** 는 Analytics API 전용 스코프다. 없으면 `analytics` 가 exit 4 로 끝나며
  `scripts/issue_youtube_token.py` 재발급 안내가 나온다.
- Analytics 집계는 보통 24~72시간 지연된다. 당일(KST)은 기간에서 제외한다.
- `marketcomic` 은 기존 재생목록 제목 `EDT_UNIVERSE_INVEST_AREA99` 를 그대로 쓴다(일간 라인 호환).

## 5. 활성화 절차

GitHub App 연결에 `workflows` 권한이 없어 워크플로 파일은 PR 에서
`docs/youtube_ops_bridge.workflow.yml` 로 스테이징된다(황소 vs 곰 브릿지 PR #32 와 같은 방식).
관리자가 이 파일을 `.github/workflows/youtube_ops_bridge.yml` 로 이동(내용 그대로)하면 활성화된다.

권장 순서: ① 채널 휴대전화 인증 → ② (Analytics 쓸 거면) 토큰 재발급·Secret 교체 →
③ 워크플로 활성화 → ④ `probe` → ⑤ `playlists`(dry_run → live) → ⑥ `sync`(dry_run → live, 시리즈별) →
⑦ `analytics` 첫 리포트 확인.
