"""시장 데이터 → 빌런/테마 판정 (복합 스코어 방식).

기존 문제:
  절대 임계값(TNX>4.5, VIX>25) 방식은 금리 환경이 고착되면 빌런이 고정된다.
  실제로 Ep.103~110 여덟 편이 전부 Debt Titan 으로 나와 매 회차가 같은 영상이 됐다.

개선:
  세 축(금리압력 / 변동성 / 모멘텀)을 각각 점수화하고 최고점 축이 빌런을 결정한다.
  점수는 20일 이동평균 대비 편차(dev_pct)를 우선 사용하므로, 절대 수준이 높게
  유지되더라도 '지금 이 축이 상대적으로 튀는가'로 판정된다.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

VILLAIN_DEBT_TITAN = "Debt Titan"
VILLAIN_CHAOS_REAPER = "Chaos Reaper"
VILLAIN_BULL_BRUTE = "Bull Brute"

THEMES = {
    VILLAIN_DEBT_TITAN: "긴축의 심화와 방어선 사수",
    VILLAIN_CHAOS_REAPER: "변동성 폭발과 시장의 광기",
    VILLAIN_BULL_BRUTE: "유동성 장세와 돌파 매수",
}


def _get(market_data: dict, key: str, field: str) -> float | None:
    metric = market_data.get(key) or {}
    value = metric.get(field)
    return float(value) if isinstance(value, (int, float)) else None


def _rate_pressure_score(market_data: dict) -> float:
    """금리 압력. 10년물이 이평 위로 튈수록, 달러가 강할수록 높다."""
    score = 0.0
    tnx_dev = _get(market_data, "TNX", "dev_pct")
    if tnx_dev is not None:
        score += tnx_dev * 2.0
    else:
        # 이평 미확보 시에만 절대 수준으로 보조 판정
        tnx_close = _get(market_data, "TNX", "close")
        if tnx_close is not None and tnx_close > 4.5:
            score += (tnx_close - 4.5) * 10.0

    dxy_dev = _get(market_data, "DXY", "dev_pct")
    if dxy_dev is not None:
        score += dxy_dev * 1.0
    return score


def _volatility_score(market_data: dict) -> float:
    """변동성. VIX 절대 수준과 이평 대비 급등, 당일 VIX 스파이크를 함께 본다."""
    score = 0.0
    vix_close = _get(market_data, "VIX", "close")
    if vix_close is not None:
        # VIX 20 을 중립으로 두고 초과분을 가중
        score += (vix_close - 20.0) * 1.5

    vix_dev = _get(market_data, "VIX", "dev_pct")
    if vix_dev is not None:
        score += vix_dev * 0.8

    vix_change = _get(market_data, "VIX", "change_pct")
    if vix_change is not None and vix_change >= 3.0:
        score += vix_change * 0.6

    # 지수 급락은 변동성 축으로 흡수한다
    for key in ("NASDAQ", "SPX"):
        change = _get(market_data, key, "change_pct")
        if change is not None and change < 0:
            score += abs(change) * 2.0
    return score


def _momentum_score(market_data: dict) -> float:
    """상승 모멘텀. 지수 상승과 이평 상회 정도.

    당일 양대 지수(NASDAQ·SPX)가 모두 하락한 날(예: Ep.86 VIX +4.12%, 나스닥 -0.38%)에는
    20일 이평 상회 편차(dev_pct)만으로 Bull Brute('돌파 매수')가 선정되지 않도록 감쇠한다.
    """
    nasdaq_chg = _get(market_data, "NASDAQ", "change_pct")
    spx_chg = _get(market_data, "SPX", "change_pct")
    both_red = (
        nasdaq_chg is not None and spx_chg is not None and nasdaq_chg < 0 and spx_chg < 0
    )
    dev_weight = 0.35 if both_red else 1.0

    score = 0.0
    for key in ("NASDAQ", "SPX"):
        change = _get(market_data, key, "change_pct")
        if change is not None and change > 0:
            score += change * 2.5
        dev = _get(market_data, key, "dev_pct")
        if dev is not None and dev > 0:
            score += dev * dev_weight
    return score


def select_theme(villain: str, market_data: dict) -> str:
    """빌런과 당일 시장 방향을 조합해 모순 없는 세부 테마(9종)를 고른다."""
    tnx_chg = _get(market_data, "TNX", "change_pct")
    dxy_chg = _get(market_data, "DXY", "change_pct")
    vix_close = _get(market_data, "VIX", "close")
    nasdaq_chg = _get(market_data, "NASDAQ", "change_pct")
    spx_chg = _get(market_data, "SPX", "change_pct")

    if villain == VILLAIN_DEBT_TITAN:
        if (tnx_chg is not None and tnx_chg > 0) and (spx_chg is not None and spx_chg < 0):
            return "고금리 압박과 방어선 시험"
        if dxy_chg is not None and dxy_chg >= 0.3:
            return "강달러 공세와 긴축 경계"
        return THEMES[VILLAIN_DEBT_TITAN]

    if villain == VILLAIN_CHAOS_REAPER:
        if vix_close is not None and vix_close >= 25.0:
            return "공포지수 급등과 변동성 경보"
        if (nasdaq_chg is not None and nasdaq_chg <= -1.5) or (spx_chg is not None and spx_chg <= -1.5):
            return "지수 급락과 리스크 점검"
        return THEMES[VILLAIN_CHAOS_REAPER]

    if villain == VILLAIN_BULL_BRUTE:
        if (nasdaq_chg is not None and nasdaq_chg < 0) and (spx_chg is not None and spx_chg < 0):
            return "고점 숨 고르기와 추격 경계"
        if (nasdaq_chg is not None and nasdaq_chg >= 1.5) or (spx_chg is not None and spx_chg >= 1.5):
            return "강세 랠리와 과열 경계"
        return THEMES[VILLAIN_BULL_BRUTE]

    return THEMES.get(villain, "시장 흐름과 리스크 점검")


# 같은 빌런이 이 횟수 이상 연속되면 2순위 빌런으로 강제 전환한다.
# 5일 운영 실측: Debt Titan 4/5 회 -- 시장 판정은 정확했지만 시리즈가 단조로워졌다.
MAX_VILLAIN_STREAK = 3


def select_villain(market_data: dict, prev_state: dict | None = None) -> tuple[str, str, dict]:
    """빌런, 테마, 축별 점수를 반환한다.

    점수 하한을 0 으로 둔다. 변동성 축은 VIX 20 을 중립으로 잡아 저변동성장에서
    기본 -7~-13 점을 안고 시작했고, 그 결과 Chaos Reaper 가 구조적으로 절대
    이길 수 없었다(5일간 전부 음수). 음수는 '이 축이 아니다' 이지 '벌점' 이 아니므로
    0 으로 자르는 편이 세 축을 공정하게 비교한다.
    """
    scores = {
        VILLAIN_DEBT_TITAN: round(max(0.0, _rate_pressure_score(market_data)), 2),
        VILLAIN_CHAOS_REAPER: round(max(0.0, _volatility_score(market_data)), 2),
        VILLAIN_BULL_BRUTE: round(max(0.0, _momentum_score(market_data)), 2),
    }
    ranked = sorted(scores, key=lambda k: scores[k], reverse=True)
    villain = ranked[0]
    rotated_from = None

    prev = prev_state or {}
    prev_villain = prev.get("villain")
    prev_streak = (prev.get("story_state") or {}).get("villain_streak")
    if (
        prev_villain == villain
        and isinstance(prev_streak, int)
        and prev_streak >= MAX_VILLAIN_STREAK
        and len(ranked) > 1
    ):
        # 시장이 계속 같은 국면이어도 시리즈는 국면을 바꿔야 한다.
        rotated_from = villain
        villain = ranked[1]

    theme = select_theme(villain, market_data)
    logger.info(
        "villain_scored villain=%s theme=%s scores=%s rotated_from=%s",
        villain, theme, scores, rotated_from,
    )
    return villain, theme, scores
