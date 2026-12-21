"""低价提醒 + 微信推送（直达优先；多日期汇总为一条消息）

规则：
  - 每天按价格取前 3 便宜航班（含直达与经停）；
  - 若前 3 里含经停航班，再补 1 个最便宜的直达航班（直达备选）；
  - 首次运行推送一次每日清单；
  - 之后每轮按"日期+航班号"对比上次已推送价格：单趟航班降价或涨价达到阈值就推一条汇总；
  - 中转航班不会被爬虫解析，这里也不处理。
"""
import logging
from datetime import datetime
from typing import List, Optional

from .models import FlightPrice, Route

_WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def _is_direct(p: FlightPrice) -> bool:
    return bool(getattr(p, "is_direct", True))


class Alerter:
    def __init__(self, logger: logging.Logger, notifier=None, storage=None,
                 push_drop_min: float = 30, push_rise_min: float = 50):
        """
        notifier:        推送器（None 表示不推送）
        storage:         用于读写 alert_state（记录上次已推送的航班价格）
        push_drop_min:   单趟航班较上次降价 ≥ 此值 才推送
        push_rise_min:   单趟航班较上次涨价 ≥ 此值 才推送
        """
        self.logger = logger
        self.notifier = notifier
        self.storage = storage
        self.push_drop_min = push_drop_min
        self.push_rise_min = push_rise_min

    def check_and_alert(self, route: Route, prices: List[FlightPrice]):
        if not prices:
            return
        by_date: dict = {}
        for p in prices:
            by_date.setdefault(p.depart_date, []).append(p)

        days = []  # [(date, shortlist)]
        for date in sorted(by_date):
            shortlist = self._daily_shortlist(by_date[date])
            days.append((date, shortlist))
            self._log_daily(route, date, shortlist)

        self._handle_changes(route, days)

    # ---------- 选航班：每天前3 + 直达兜底 ----------
    @staticmethod
    def _rank_key(p: FlightPrice):
        # 价格优先；同价时直达排前面
        return (p.price,
                0 if _is_direct(p) else 1,
                p.depart_time or "99:99",
                p.flight_no or "")

    @classmethod
    def _daily_shortlist(cls, prices: List[FlightPrice]) -> List[FlightPrice]:
        """每天按价格取前 3；若前 3 含经停航班，再补 1 个最便宜的直达航班。"""
        ranked = sorted(prices, key=cls._rank_key)
        top = ranked[:3]
        if any(not _is_direct(p) for p in top):
            in_top = {id(p) for p in top}
            extra = next((p for p in ranked
                          if _is_direct(p) and id(p) not in in_top), None)
            if extra is not None:
                top = top + [extra]
        return top

    def _log_daily(self, route: Route, date: str, shortlist: List[FlightPrice]):
        parts = []
        for i, p in enumerate(shortlist, 1):
            tag = "直达" if _is_direct(p) else (p.stop_info or "经停")
            parts.append(f"{i}.{p.flight_no} {p.airline} ¥{p.price:.0f} "
                         f"{p.depart_time}→{p.arrive_time} {tag}")
        self.logger.info("[每日] %s→%s %s: %s",
                         route.from_name, route.to_name, date, " | ".join(parts))

    # ---------- 变动监测 + 推送 ----------
    @staticmethod
    def _state_key(route: Route, date: str, p: FlightPrice) -> str:
        return (f"{route.from_code}-{route.to_code}-{date}-"
                f"{p.flight_no or p.airline or 'NA'}")

    def _handle_changes(self, route: Route, days: list):
        table = []    # [(date, [(p, last, changed), ...])]
        pending = []  # [(state_key, price)]
        for date, shortlist in days:
            rows = []
            for p in shortlist:
                key = self._state_key(route, date, p)
                last = self.storage.get_alert_state(key) if self.storage else None
                should_push, reason = self._should_push(p.price, last)
                rows.append((p, last, should_push))
                if should_push:
                    pending.append((key, p.price))
                    self.logger.warning(
                        "[变动] %s→%s %s %s %s ¥%.0f (上次¥%s) -> 推送(%s)",
                        route.from_name, route.to_name, date,
                        p.airline, p.flight_no, p.price,
                        f"{last:.0f}" if last is not None else "-", reason)
                else:
                    self.logger.info(
                        "[监测] %s→%s %s %s %s ¥%.0f (上次¥%.0f) -> 跳过(%s)",
                        route.from_name, route.to_name, date,
                        p.airline, p.flight_no, p.price, last, reason)
            table.append((date, rows))

        if not pending or not self.notifier:
            return
        first_round = all(last is None for _, rows in table for _, last, _ in rows)
        ok = self._push_summary(route, table, first_round)
        if ok and self.storage:
            for key, price in pending:
                self.storage.set_alert_state(key, price)

    def _should_push(self, cur: float, last: Optional[float]):
        if last is None:
            return True, "首次"
        diff = cur - last
        if diff <= -self.push_drop_min:
            return True, f"降¥{-diff:.0f}"
        if diff >= self.push_rise_min:
            return True, f"涨¥{diff:.0f}"
        return False, f"波动¥{diff:+.0f}(<阈值)"

    # ---------- 消息构造 ----------
    @staticmethod
    def _weekday(date: str) -> str:
        try:
            return _WEEKDAYS[datetime.strptime(date, "%Y-%m-%d").weekday()]
        except Exception:
            return ""

    def _push_summary(self, route: Route, table: list, first_round: bool) -> bool:
        all_rows = [(p, last, ch) for _, rows in table for p, last, ch in rows]
        directs = [p for p, _, _ in all_rows if _is_direct(p)]
        pool = directs if directs else [p for p, _, _ in all_rows]
        cheapest = min(pool, key=lambda p: p.price)

        changed = [(p, last) for p, last, ch in all_rows if ch]
        down = sum(1 for p, last in changed if last is not None and p.price < last)
        up = sum(1 for p, last in changed if last is not None and p.price > last)
        new = sum(1 for p, last in changed if last is None)

        if first_round:
            title = (f"✈️ {route.from_name}→{route.to_name} 每日前3低价 "
                     f"最低直达¥{cheapest.price:.0f}")
        else:
            bits = []
            if down:
                bits.append(f"{down}降")
            if up:
                bits.append(f"{up}涨")
            if new:
                bits.append(f"{new}新")
            emoji = "📉" if down >= up else "📈"
            title = (f"{emoji} {route.from_name}→{route.to_name} "
                     f"{' '.join(bits)} 最低直达¥{cheapest.price:.0f}")

        lines = [
            "## 每日航班价格（直达优先）",
            "",
            f"**{route.from_name}（{route.from_code}）→ "
            f"{route.to_name}（{route.to_code}）**",
            "",
        ]
        for date, rows in table:
            wd = self._weekday(date)
            lines.append(f"### {date[5:]}{(' ' + wd) if wd else ''}")
            has_stop_top3 = any(not _is_direct(p) for p, _, _ in rows[:3])
            for i, (p, last, ch) in enumerate(rows, 1):
                tag = "直达" if _is_direct(p) else (p.stop_info or "经停")
                price_txt = (f"**¥{p.price:.0f}**"
                             if (ch and not first_round) else f"¥{p.price:.0f}")
                line = (f"{i}. {p.flight_no} {p.airline} {price_txt} "
                        f"{p.depart_time}→{p.arrive_time} · {tag}")
                if _is_direct(p) and p.price == cheapest.price:
                    line += " ⭐"
                if ch:
                    if last is not None:
                        diff = p.price - last
                        if diff < 0:
                            line += f"（较上次↓¥{-diff:.0f}）"
                        elif diff > 0:
                            line += f"（较上次↑¥{diff:.0f}）"
                    elif not first_round:
                        line += "（新上榜）"
                if has_stop_top3 and i == 4:
                    line += "（直达备选）"
                lines.append(line)
            lines.append("")

        if route.alert_threshold and route.alert_threshold > 0:
            lines.append(f"目标价：¥{route.alert_threshold:.0f} · ⭐ = 当前最低直达")
        else:
            lines.append("⭐ = 当前最低直达")
        view_url = self._build_view_url(route, cheapest.depart_date, cheapest.platform)
        lines.append(f"[👉 查看详情]({view_url})")
        return self.notifier.send(title, "\n".join(lines))

    def _build_view_url(self, route: Route, date: str, platform: str) -> str:
        if platform == "ctrip":
            return (
                "https://m.ctrip.com/html5/flight/taro/first?from=inner"
                "&tripType=ONE_WAY"
                f"&dcity={route.from_code}&acity={route.to_code}&ddate={date}"
            )
        if platform == "tongcheng":
            return (
                "https://m.ly.com/ft/touch/book1"
                f"?date={date}&an=1&cn=0&baby=0"
                f"&fromcitycode={route.from_code}&fromCode={route.from_code}"
                f"&tocitycode={route.to_code}&toCode={route.to_code}"
                "&cabin=0&platcode=518&frompage=HOME"
            )
        if platform == "qunar":
            return (
                "https://touch.qunar.com/ncs/page/flightlist"
                f"?depCity={route.from_name}&arrCity={route.to_name}"
                f"&goDate={date}&from=touch_index_search"
                "&child=0&baby=0&cabinType=0"
            )
        if platform == "tuniu":
            return (
                "https://m.tuniu.com/flight/domestic/new/"
                f"{route.from_code}_{route.to_code}_OW_1_0_0"
                f"?deptDate={date}&isGo=0"
            )
        # fliggy 默认走飞猪 H5
        return (
            "https://outfliggys.m.taobao.com/app/trip/rx-flight-eco/pages/listing"
            f"?depCityCode={route.from_code}&arrCityCode={route.to_code}"
            f"&leaveDate={date}&adultPassengerNum=1&searchType=1"
        )
