"""
scores/leader_score.py — AlgoRich Leader Score v1.0 (Phase 1)

기술적 데이터만으로 주도주 강도를 0~100점으로 정량화합니다.
Phase 2(테마), Phase 3(뉴스)은 별도 구현 예정 — 해당 항목은 현재 0점 고정.

점수 구성:
  항목 1. 신고가 강도   (최대 25점) — 52주 신고가 돌파 폭
  항목 2. 거래대금 폭발 (최대 25점) — 거래량비 + 거래대금 절대 규모
  항목 3. 가격 모멘텀   (최대 20점) — 당일 등락률
  항목 4. 기관 수급     (최대 15점) — 기관 순매수대금(백만원)
  항목 5. 테마 강도     (최대 10점) — Phase 2 예정, 현재 0
  항목 6. 뉴스 강도     (최대  5점) — Phase 3 예정, 현재 0

등급 기준:
  SS-Class : 80점 이상  (초강력 주도주)
  S-Class  : 60~79점    (주도주)
  A-Class  : 40~59점    (관심종목)
  B-Class  : 20~39점    (참고용)
  탈락      : 20점 미만
"""

import pandas as pd


def calculate_leader_score(
    daily_df: pd.DataFrame,
    vol_inrt: float,
    prdy_ctrt: float,
    amt_100m: float,
    inst_net_pbmn: float = None,   # 기관 순매수대금(백만원), None 허용
) -> dict:
    """
    Parameters
    ----------
    daily_df      : 일봉 DataFrame (최소 250행, 컬럼: hgpr, clpr, acml_vol 등)
                    행 순서는 오름차순 (iloc[-1] = 당일)
    vol_inrt      : 거래량 전일비 (%) — 예: 300.0 = 전일 대비 3배
    prdy_ctrt     : 당일 등락률 (%) — 예: 15.3
    amt_100m      : 당일 거래대금 (억원) — 예: 3500
    inst_net_pbmn : 기관 순매수대금 (백만원, 양수=순매수) — 없으면 None

    Returns
    -------
    dict:
        score     : int   (0~100)
        grade     : str   ("SS-Class" | "S-Class" | "A-Class" | "B-Class" | "탈락")
        breakdown : dict  각 항목별 점수
    """
    s = {}

    # ── 항목 1: 신고가 강도 (최대 25점) ─────────────────────────────────────
    # 기준: 당일 고가가 직전 249일 고가 최대값을 얼마나 초과했는가
    try:
        curr_high  = float(daily_df["hgpr"].iloc[-1])
        prior_high = float(daily_df["hgpr"].iloc[:-1].max())
        exceed_pct = ((curr_high - prior_high) / prior_high * 100
                      if prior_high > 0 else 0)
        base_pts = 10  # 신고가 달성 자체 기본점
        if exceed_pct >= 5.0:
            extra = 15
        elif exceed_pct >= 3.0:
            extra = 10
        elif exceed_pct >= 1.0:
            extra = 5
        else:
            extra = 0
        s["new_high"] = min(base_pts + extra, 25)
    except Exception:
        s["new_high"] = 10  # 데이터 오류 시 기본점만 부여

    # ── 항목 2: 거래대금 폭발 (최대 25점) ────────────────────────────────────
    # 거래량비 기여 (최대 17점) + 거래대금 절대 규모 기여 (최대 8점)
    if vol_inrt >= 1000:
        vol_pts = 17
    elif vol_inrt >= 800:
        vol_pts = 14
    elif vol_inrt >= 500:
        vol_pts = 11
    elif vol_inrt >= 300:
        vol_pts = 8
    else:
        vol_pts = 5   # 200~299% (최소 조건 충족)

    if amt_100m >= 5000:
        amt_pts = 8
    elif amt_100m >= 2000:
        amt_pts = 6
    elif amt_100m >= 500:
        amt_pts = 4
    elif amt_100m >= 100:
        amt_pts = 2
    else:
        amt_pts = 0

    s["vol_exp"] = min(vol_pts + amt_pts, 25)

    # ── 항목 3: 가격 모멘텀 (최대 20점) ─────────────────────────────────────
    if prdy_ctrt >= 30.0:
        mom = 20
    elif prdy_ctrt >= 25.0:
        mom = 17
    elif prdy_ctrt >= 20.0:
        mom = 14
    elif prdy_ctrt >= 15.0:
        mom = 11
    elif prdy_ctrt >= 10.0:
        mom = 8
    else:
        mom = 0
    s["price_mom"] = mom

    # ── 항목 4: 기관 수급 (최대 15점) ────────────────────────────────────────
    if inst_net_pbmn is None:
        s["inst_flow"] = 0         # 데이터 없음 → 0점 (감점 아님)
    elif inst_net_pbmn >= 10_000:  # 100억 이상
        s["inst_flow"] = 15
    elif inst_net_pbmn >= 5_000:   # 50억 이상
        s["inst_flow"] = 12
    elif inst_net_pbmn >= 1_000:   # 10억 이상
        s["inst_flow"] = 8
    elif inst_net_pbmn >= 0:       # 소폭 순매수 또는 중립
        s["inst_flow"] = 3
    else:                          # 기관 순매도
        s["inst_flow"] = 0

    # ── 항목 5: 테마 강도 (Phase 2 예정) ─────────────────────────────────────
    s["theme"] = 0

    # ── 항목 6: 뉴스 강도 (Phase 3 예정) ─────────────────────────────────────
    s["news"] = 0

    # ── 합산 및 등급 산정 ─────────────────────────────────────────────────────
    total = sum(s.values())
    total = max(0, min(100, total))  # 0~100 범위 클램핑

    if total >= 80:
        grade = "SS-Class"
    elif total >= 60:
        grade = "S-Class"
    elif total >= 40:
        grade = "A-Class"
    elif total >= 20:
        grade = "B-Class"
    else:
        grade = "탈락"

    return {
        "score":     total,
        "grade":     grade,
        "breakdown": s,
    }


def format_score_log(code: str, name: str, result: dict) -> str:
    """write_log() 용 포맷 문자열 반환."""
    bd = result["breakdown"]
    return (
        f"[Leader Score] {name}({code}) "
        f"{result['score']}점 ({result['grade']}) | "
        f"신고가:{bd['new_high']} 거래대금:{bd['vol_exp']} "
        f"모멘텀:{bd['price_mom']} 수급:{bd['inst_flow']}"
    )
