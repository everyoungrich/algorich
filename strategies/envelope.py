import csv
import io
import json
import math
import os
import time
import zipfile
from datetime import datetime, timedelta

import requests

from utils import write_log
from .base import BaseStrategy

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class EnvelopeStrategy(BaseStrategy):
    """
    20D-Envelope: 엔벨로프(20일, 20%) 하단선 분할매수 역추세 전략 — 1단계 관측(가상매매) 전용

    - 유니버스: 최근 6개월 주도주 이력 종목 (1_Scan_Audit_Log 의 등락률10% 통과 종목 재사용)
      ※ 코스피200은 2026-11-15 결정으로 제외 (INCLUDE_KOSPI200=True 로 되돌릴 수 있음)
    - 1차 매수: 당일 저가 <= 하단선(MA20 x 0.80) 터치 시 종목 예산의 40%
    - 2·3차 매수: 직전 매수가 대비 -7% 이하일 때마다 예산의 30%씩 (하루 1단계만)
    - 손절: 3차 매수 후 3차 매수가 대비 -5% → 전량
    - 익절: 평단 대비 +7% → 보유 수량의 50% (1회)
    - 잔량: 평단(본절) 이탈 시 전량 / 20일선 회복 이후 종가가 20일선 아래로 내려오면 전량
      ("W패턴"은 주관적 판단이라 자동화하지 않음)
    - 타이밍: 09:10 근접 종목 선별 → 15:15 체크 → 15:20 매수 (기존 전략과 동일 컨벤션)

    1단계는 실주문을 내지 않는다. 매수/매도는 가상 체결로 기록하며,
    상태는 envelope_state.json, 체결 이력은 envelope_trades.csv 에 남긴다 (봇 재시작에도 유지).
    """
    name = "20D-Envelope"

    MA_PERIOD = 20
    ENV_PCT = 0.20                 # 하단선 = MA20 x (1 - 0.20)
    STAGE_WEIGHTS = (0.40, 0.30, 0.30)
    ADD_DROP = 0.07                # 직전 매수가 대비 -7% → 추가 매수
    STOP_AFTER_FINAL = 0.05        # 3차 매수가 대비 -5% → 손절
    TP_RATE = 0.07                 # 평단 +7% → 50% 익절
    TP_SELL_RATIO = 0.50
    POSITION_PCT = 0.10            # 종목당 예산 = 가상 운용자금의 10%
    MAX_POSITIONS = 10
    MAX_NEW_ENTRIES_PER_DAY = 3
    NEAR_BAND = 0.30               # 09:10 선별: 전일 종가가 하단선 +30% 이내인 종목만 15:15에 재확인
                                   # (주도주는 하루 변동폭이 커서 하한가 한 번에 닿는 경우까지 포함)
    INCLUDE_KOSPI200 = False       # True 면 코스피200 구성종목을 유니버스에 합침
    MIN_PRICE = 1000
    UNIVERSE_MONTHS = 6
    MONITOR_INTERVAL_SEC = 300     # 장중 익절/손절 확인 주기
    COST_PCT = 0.25                # 왕복 수수료·세금 가정(%)

    STATE_PATH = os.path.join(_BASE_DIR, "envelope_state.json")
    TRADES_PATH = os.path.join(_BASE_DIR, "envelope_trades.csv")
    UNIVERSE_CACHE_PATH = os.path.join(_BASE_DIR, "envelope_universe_cache.json")
    KOSPI_MASTER_URL = "https://new.real.download.dws.co.kr/common/master/kospi_code.mst.zip"
    UNIVERSE_CACHE_DAYS = 7

    def __init__(self, broker, gs_manager=None, mode="모의", dry_run=True, capital=10_000_000):
        super().__init__(broker, gs_manager)
        self.mode = mode
        if not dry_run:
            write_log("[20D-Envelope] 실주문은 아직 지원하지 않습니다 → 관측(가상매매) 모드로 동작")
        self.dry_run = True
        self.capital = capital

        self.universe = []           # [{"code","name"}]
        self.shortlist = []          # 09:10 선별 결과
        self.pending_buys = []       # 15:15 체크 → 15:20 실행 대기
        self.new_entries_today = 0
        self._last_monitor = None

        self.has_executed_morning_scan = False
        self.has_executed_entry_check = False
        self.has_executed_entry_buy = False

        self.positions = self._load_state()

    # ── 상태 저장/복원 ──────────────────────────────────────────
    def _load_state(self):
        try:
            with open(self.STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            positions = data.get("positions", {})
            if positions:
                write_log(f"[20D-Envelope] 가상 포지션 {len(positions)}종목 복원")
            return positions
        except FileNotFoundError:
            return {}
        except Exception as e:
            write_log(f"[20D-Envelope] 상태 파일 읽기 실패: {repr(e)}")
            return {}

    def _save_state(self):
        try:
            tmp = self.STATE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                           "positions": self.positions}, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.STATE_PATH)
        except Exception as e:
            write_log(f"[20D-Envelope] 상태 파일 저장 실패: {repr(e)}")

    def _record(self, action, code, name, stage, price, qty, reason, pnl_pct=""):
        """가상 체결 1건을 envelope_trades.csv 에 추가"""
        try:
            is_new = not os.path.exists(self.TRADES_PATH)
            with open(self.TRADES_PATH, "a", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                if is_new:
                    w.writerow(["일시", "종목코드", "종목명", "구분", "단계", "가격", "수량",
                                "금액", "수익률(%)", "사유"])
                w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"), code, name, action, stage,
                            int(price), int(qty), int(price * qty), pnl_pct, reason])
        except Exception as e:
            write_log(f"[20D-Envelope] 체결 이력 기록 실패: {repr(e)}")

    # ── 일일 초기화 ─────────────────────────────────────────────
    def reset_daily_state(self):
        self.has_executed_morning_scan = False
        self.has_executed_entry_check = False
        self.has_executed_entry_buy = False
        self.shortlist = []
        self.pending_buys = []
        self.new_entries_today = 0

    # ── 데이터 변환/지표 ────────────────────────────────────────
    @staticmethod
    def _bars(daily_data):
        """get_daily_prices(최신순) → 오름차순 [{"date","close","low","amt"}]"""
        bars = []
        for d in reversed(daily_data or []):
            try:
                close = float(d.get("stck_clpr", 0) or 0)
                low = float(d.get("stck_lwpr", 0) or 0)
                amt = float(d.get("acml_tr_pbmn", 0) or 0)
            except (TypeError, ValueError):
                continue
            if close > 0:
                bars.append({"date": str(d.get("stck_bsop_date", "")), "close": close,
                             "low": low if low > 0 else close, "amt": amt})
        return bars

    def _ma_and_band(self, bars):
        """반환: (ma20, 하단선) — 데이터 부족 시 (None, None)"""
        if len(bars) < self.MA_PERIOD:
            return None, None
        ma = sum(b["close"] for b in bars[-self.MA_PERIOD:]) / self.MA_PERIOD
        return ma, ma * (1 - self.ENV_PCT)

    # ── 유니버스 ────────────────────────────────────────────────
    def _parse_kospi200(self, raw_bytes):
        """KIS 종목 마스터(kospi_code.mst)에서 코스피200 구성종목 추출.
        형식이 예상과 다르면(종목 수 150~230 범위 밖, 삼성전자 미포함) 빈 목록 반환."""
        members = []
        for line in raw_bytes.decode("cp949", errors="replace").splitlines():
            if len(line) < 250:
                continue
            head, tail = line[:-227], line[-227:]   # 줄바꿈 제외 고정폭 227자 (2026-11-15 실파일로 확인: 201종목)
            code = head[0:9].strip()
            name = head[21:].strip()
            group = tail[0:2]
            k200_flag = tail[18:19]
            if group == "ST" and len(code) == 6 and k200_flag not in ("0", " ", ""):
                members.append({"code": code, "name": name})
        codes = {m["code"] for m in members}
        if not (150 <= len(members) <= 230) or "005930" not in codes:
            write_log(f"[20D-Envelope] 코스피200 마스터 해석 결과 이상 ({len(members)}종목) → 사용 안 함")
            return []
        return members

    def _load_kospi200(self):
        cache = None
        try:
            with open(self.UNIVERSE_CACHE_PATH, "r", encoding="utf-8") as f:
                cache = json.load(f)
            age = datetime.now() - datetime.strptime(cache["date"], "%Y-%m-%d")
            if age <= timedelta(days=self.UNIVERSE_CACHE_DAYS) and cache.get("members"):
                return cache["members"]
        except Exception:
            pass

        try:
            res = requests.get(self.KOSPI_MASTER_URL, timeout=15)
            res.raise_for_status()
            with zipfile.ZipFile(io.BytesIO(res.content)) as zf:
                raw = zf.read(zf.namelist()[0])
            members = self._parse_kospi200(raw)
            if members:
                with open(self.UNIVERSE_CACHE_PATH, "w", encoding="utf-8") as f:
                    json.dump({"date": datetime.now().strftime("%Y-%m-%d"), "members": members},
                              f, ensure_ascii=False)
                return members
        except Exception as e:
            write_log(f"[20D-Envelope] 코스피200 목록 갱신 실패: {repr(e)}")

        if cache and cache.get("members"):
            write_log("[20D-Envelope] 코스피200 목록: 이전 캐시 사용")
            return cache["members"]
        return []

    def load_universe(self):
        merged = {}
        leaders = []
        if self.gs_manager:
            leaders = self.gs_manager.get_ma200_trend_universe(months=self.UNIVERSE_MONTHS)
        for m in leaders:
            code = str(m["code"])
            # 보통주만: 우선주(끝자리 0 아님)·신형 ETF/ETN 코드(영문 포함) 제외
            if len(code) == 6 and code.isdigit() and code.endswith("0"):
                merged[code] = m["name"]
        kospi200 = []
        if self.INCLUDE_KOSPI200:
            kospi200 = self._load_kospi200()
            for m in kospi200:
                merged.setdefault(m["code"], m["name"])
        self.universe = [{"code": c, "name": n} for c, n in merged.items()]
        write_log(f"[20D-Envelope] 유니버스 {len(self.universe)}종목 "
                  f"(최근 {self.UNIVERSE_MONTHS}개월 주도주 이력 {len(leaders)}건 중 보통주"
                  + (f" + 코스피200 {len(kospi200)}" if self.INCLUDE_KOSPI200 else "") + ")")
        if not self.universe:
            write_log("[20D-Envelope] 경고: 주도주 이력을 읽지 못해 오늘은 신규 매수 후보가 없습니다 "
                      "(구글 시트 1_Scan_Audit_Log 연결 확인)")

    # ── 09:10 근접 종목 선별 ────────────────────────────────────
    def morning_scan(self):
        """15:15에 전 종목을 조회하면 다른 전략의 15:20 매수를 지연시키므로,
        아침에 하단선 근처 종목만 추려 둔다."""
        self.load_universe()
        shortlist = []
        for stock in self.universe:
            code, name = stock["code"], stock["name"]
            if code in self.positions:
                continue
            bars = self._bars(self.broker.get_daily_prices(code, count=self.MA_PERIOD + 5))
            ma, lower = self._ma_and_band(bars)
            if ma is None:
                continue
            last = bars[-1]["close"]
            if last < self.MIN_PRICE:
                continue
            if last <= lower * (1 + self.NEAR_BAND):
                shortlist.append({"code": code, "name": name})
                write_log(f"[20D-Envelope 근접] {name}({code}) 종가:{last:,.0f} "
                          f"하단선:{lower:,.0f} (거리 {(last / lower - 1) * 100:+.1f}%)")
            time.sleep(0.1)
        self.shortlist = shortlist
        write_log(f"[20D-Envelope] 근접 종목 선별 완료 → {len(shortlist)}종목 "
                  f"(하단선 +{self.NEAR_BAND * 100:.0f}% 이내)")

    # ── 가상 체결 ───────────────────────────────────────────────
    def _virtual_buy(self, code, name, stage, price, reason):
        pos = self.positions.get(code)
        budget = pos["budget"] if pos else self.capital * self.POSITION_PCT
        qty = math.floor(budget * self.STAGE_WEIGHTS[stage - 1] / price)
        if qty <= 0:
            write_log(f"[20D-Envelope] {name}({code}) {stage}차 매수 수량 0 (예산 부족) → 스킵")
            return False
        today = datetime.now().strftime("%Y-%m-%d")
        if not pos:
            pos = {"name": name, "budget": budget, "entry_date": today, "buys": [],
                   "qty": 0, "avg": 0.0, "stage": 0, "last_buy_price": 0.0,
                   "last_buy_date": "", "tp1_done": False, "ma20_reclaimed": False}
            self.positions[code] = pos
        total_cost = pos["avg"] * pos["qty"] + price * qty
        pos["qty"] += qty
        pos["avg"] = total_cost / pos["qty"]
        pos["stage"] = stage
        pos["last_buy_price"] = price
        pos["last_buy_date"] = today
        pos["buys"].append({"stage": stage, "date": today, "price": price, "qty": qty})
        write_log(f"[20D-Envelope 가상매수] {name}({code}) {stage}차 {qty}주 @ {price:,.0f} "
                  f"→ 평단 {pos['avg']:,.0f} / 보유 {pos['qty']}주 ({reason})")
        self._record("매수", code, name, stage, price, qty, reason)
        self._save_state()
        return True

    def _virtual_sell(self, code, qty, price, reason):
        pos = self.positions[code]
        qty = min(qty, pos["qty"])
        if qty <= 0:
            return
        pnl = (price / pos["avg"] - 1) * 100 - self.COST_PCT
        write_log(f"[20D-Envelope 가상매도] {pos['name']}({code}) {qty}주 @ {price:,.0f} "
                  f"수익률 {pnl:+.2f}% ({reason})")
        self._record("매도", code, pos["name"], pos["stage"], price, qty, reason, round(pnl, 2))
        pos["qty"] -= qty
        if pos["qty"] <= 0:
            self.positions.pop(code, None)
        self._save_state()

    # ── 청산/추가매수 판정 ──────────────────────────────────────
    def _apply_rules(self, code, price, ma20=None, allow_add=False):
        """보유 종목 1개에 규칙 적용. ma20은 종가 체크(15:15)에서만 전달."""
        pos = self.positions.get(code)
        if not pos or price <= 0:
            return
        final_stage = len(self.STAGE_WEIGHTS)

        if not pos["tp1_done"]:
            # 손절: 마지막(3차) 매수 후 그 매수가 대비 -5%
            if pos["stage"] >= final_stage and price <= pos["last_buy_price"] * (1 - self.STOP_AFTER_FINAL):
                self._virtual_sell(code, pos["qty"], price, "ENV_STOP")
                return
            # 익절: 평단 +7% → 50%
            if price >= pos["avg"] * (1 + self.TP_RATE):
                sell_qty = math.floor(pos["qty"] * self.TP_SELL_RATIO)
                if sell_qty <= 0:          # 1주 보유 등 → 전량
                    self._virtual_sell(code, pos["qty"], price, "ENV_TP1")
                    return
                self._virtual_sell(code, sell_qty, price, "ENV_TP1")
                if code in self.positions:
                    self.positions[code]["tp1_done"] = True
                    self._save_state()
                return
            # 추가 매수: 직전 매수가 대비 -7% (하루 1단계, 15:15 체크에서만)
            today = datetime.now().strftime("%Y-%m-%d")
            if (allow_add and pos["stage"] < final_stage and pos["last_buy_date"] != today
                    and price <= pos["last_buy_price"] * (1 - self.ADD_DROP)):
                self.pending_buys.append({"code": code, "name": pos["name"],
                                          "stage": pos["stage"] + 1, "price": price,
                                          "reason": f"ENV_BUY_{pos['stage'] + 1}"})
            return

        # 1차 익절 이후 잔량 관리
        if price <= pos["avg"]:
            self._virtual_sell(code, pos["qty"], price, "ENV_EXIT_BREAKEVEN")
            return
        if ma20 is not None:
            if price >= ma20:
                if not pos["ma20_reclaimed"]:
                    pos["ma20_reclaimed"] = True
                    self._save_state()
                    write_log(f"[20D-Envelope] {pos['name']}({code}) 20일선 회복 "
                              f"({price:,.0f} >= {ma20:,.0f}) → 20일선 이탈 시까지 보유")
            elif pos["ma20_reclaimed"]:
                self._virtual_sell(code, pos["qty"], price, "ENV_EXIT_MA20")

    def _today_bars(self, code, count):
        """오늘 봉이 포함된 일봉만 반환 (휴장일·조회 실패 시 None → 아무 것도 하지 않음)"""
        bars = self._bars(self.broker.get_daily_prices(code, count=count))
        if not bars or bars[-1]["date"] != datetime.now().strftime("%Y%m%d"):
            return None
        return bars

    # ── 장중 모니터링 (5분 주기) ────────────────────────────────
    def monitor(self):
        for code in list(self.positions.keys()):
            bars = self._today_bars(code, 1)
            if bars:
                self._apply_rules(code, bars[-1]["close"])
            time.sleep(0.1)

    # ── 15:15 체크 ──────────────────────────────────────────────
    def run_entry_check(self):
        self.pending_buys = []

        # (1) 보유 종목: 청산 + 추가 매수 판정
        for code in list(self.positions.keys()):
            bars = self._today_bars(code, self.MA_PERIOD + 5)
            if bars:
                ma, _ = self._ma_and_band(bars)
                self._apply_rules(code, bars[-1]["close"], ma20=ma, allow_add=True)
            time.sleep(0.1)

        # (2) 신규 1차 매수 후보: 근접 종목 중 오늘 저가가 하단선 터치
        slots = min(self.MAX_NEW_ENTRIES_PER_DAY - self.new_entries_today,
                    self.MAX_POSITIONS - len(self.positions))
        touched = []
        for stock in self.shortlist:
            code, name = stock["code"], stock["name"]
            if code in self.positions:
                continue
            bars = self._today_bars(code, self.MA_PERIOD + 5)
            if not bars:
                continue
            ma, lower = self._ma_and_band(bars)
            if ma is None:
                continue
            today = bars[-1]
            if today["low"] <= lower and today["close"] >= self.MIN_PRICE:
                write_log(f"[20D-Envelope 터치] {name}({code}) 저가:{today['low']:,.0f} <= "
                          f"하단선:{lower:,.0f} (MA20:{ma:,.0f}, 현재가:{today['close']:,.0f})")
                touched.append({"code": code, "name": name, "stage": 1, "price": today["close"],
                                "amt": today["amt"], "reason": "ENV_BUY_1"})
            time.sleep(0.1)

        touched.sort(key=lambda c: c["amt"], reverse=True)
        if len(touched) > max(slots, 0):
            write_log(f"[20D-Envelope] 터치 {len(touched)}종목 중 {max(slots, 0)}종목만 채택 "
                      f"(거래대금 상위, 1일 {self.MAX_NEW_ENTRIES_PER_DAY}종목·최대 {self.MAX_POSITIONS}종목 보유)")
        self.pending_buys.extend(touched[:max(slots, 0)])
        write_log(f"[20D-Envelope] 15:15 체크 완료 → 매수 대기 {len(self.pending_buys)}건 "
                  f"(보유 {len(self.positions)}종목)")

    # ── 15:20 매수 실행 (가상) ──────────────────────────────────
    def execute_buy(self):
        if not self.pending_buys:
            write_log("[20D-Envelope] 15:20 매수 대상 없음")
            return
        for cand in self.pending_buys:
            ok = self._virtual_buy(cand["code"], cand["name"], cand["stage"],
                                   cand["price"], cand["reason"])
            if ok and cand["stage"] == 1:
                self.new_entries_today += 1
        self.pending_buys = []

    # ── 메인 틱 ─────────────────────────────────────────────────
    def tick(self, now):
        if now.hour == 0 and now.minute == 0 and now.second < 5:
            self.reset_daily_state()

        if now.weekday() >= 5:
            return

        hm = now.hour * 100 + now.minute

        # 09:10~15:00 (1회) — 유니버스 로드 + 하단선 근접 종목 선별
        if 910 <= hm < 1500 and not self.has_executed_morning_scan:
            write_log(f"[@20D-Envelope] 근접 종목 선별 시작 ({now.strftime('%H:%M:%S')})")
            self.has_executed_morning_scan = True
            self.morning_scan()
            return

        # 09:00~15:14 — 5분마다 보유 종목 익절/손절 확인
        if 900 <= hm < 1515 and self.positions:
            if (self._last_monitor is None
                    or (now - self._last_monitor).total_seconds() >= self.MONITOR_INTERVAL_SEC):
                self._last_monitor = now
                self.monitor()

        # 15:15~15:29 (1회) — 청산/추가매수/신규 후보 체크
        # (다른 전략의 15:15 작업이 길어져 늦게 도착해도 놓치지 않도록 창을 넓게 둔다)
        if 1515 <= hm < 1530 and not self.has_executed_entry_check:
            write_log(f"[@20D-Envelope] 15:15 체크 시작 ({now.strftime('%H:%M:%S')})")
            self.has_executed_entry_check = True
            self.run_entry_check()

        # 15:20~15:29 (1회) — 매수 실행 (체크가 끝난 뒤에만)
        if 1520 <= hm < 1530 and self.has_executed_entry_check and not self.has_executed_entry_buy:
            write_log(f"[@20D-Envelope] 15:20 매수 실행 ({now.strftime('%H:%M:%S')})")
            self.has_executed_entry_buy = True
            self.execute_buy()
