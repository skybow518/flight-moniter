"""同程旅行机票：m.ly.com H5 + 手机UA + XHR 拦截

同程旅行（17u / ly.com）与智行同源，价格与携程/飞猪存在差异。
H5 入口为 m.ly.com 机票预订页 book1，列表通过 XHR 异步加载。

本模块返回指定航司的**全部航班**（含直达与经停），并提供：
  - 航司过滤：crawler.airlines = ["CZ", "MU", ...]，留空或填 ALL 则不过滤
  - 直达/经停识别：接口 data.fl[] 中带 $dirStop 字段的是经停航班
    （$dirStop = {"key": "经停", "value": "烟台", "time": "1时"}）
  - 中转航班不在 data.fl[] 内（走另一个 connection 接口），本爬虫不会解析
  - 同一物理航班的多家航司共享代码（起降时间相同）只保留最便宜的一条
"""
import os
import re
import json
import urllib.parse
from typing import List, Optional

from core.models import FlightPrice
from .base import BaseCrawler


class TongchengCrawler(BaseCrawler):
    name = "tongcheng"
    use_mobile = True

    # 同程旅行 H5 机票单程预订页（用户提供的真实入口）
    URL_TPL = (
        "https://m.ly.com/ft/touch/book1"
        "?date={date}&childticket=0,0&an=1&cn=0&baby=0"
        "&fromCity={from_name}&toCity={to_name}"
        "&fromcitycode={from_city}&fromCode={from_city}"
        "&tocitycode={to_city}&toCode={to_city}"
        "&acn={to_name}&dcn={from_name}"
        "&refId=&cabin=0&platcode=518&direct=0&thirdMemberId="
        "&fPassType=&nametype=0,0&frompage=HOME&outrefid="
    )

    # 同程机票真实列表接口（book1/flights）。connection/flights 是中转，单列即可
    XHR_KEYS = [
        "flightbffv2/book1/flights",
    ]

    CITY_NAME = {
        "SZX": "深圳", "KMG": "昆明", "PEK": "北京", "BJS": "北京",
        "SHA": "上海", "PVG": "上海", "CAN": "广州", "HGH": "杭州",
        "CTU": "成都", "SIA": "西安", "CKG": "重庆", "NKG": "南京",
        "WUH": "武汉", "CSX": "长沙", "XMN": "厦门", "SYX": "三亚",
        "HAK": "海口", "LJG": "丽江", "DLU": "大理", "JHG": "西双版纳",
        "DIG": "香格里拉", "TCZ": "腾冲", "HRB": "哈尔滨"
    }

    def __init__(self, config: dict, logger):
        super().__init__(config, logger)
        raw = config.get("airlines") or []
        if isinstance(raw, str):
            raw = raw.split(",")
        self.airlines = [a.strip().upper() for a in raw if a and a.strip()]
        if "ALL" in self.airlines:
            self.airlines = []
        self.logger.info("[tongcheng] 航司过滤: %s",
                         ",".join(self.airlines) if self.airlines else "不过滤(全部航司)")

    def login_url(self) -> str:
        return "https://m.ly.com/member/login.html"

    def fetch(self, from_city: str, to_city: str, dates: List[str]) -> List[FlightPrice]:
        results: List[FlightPrice] = []
        with self.browser() as ctx:
            page = self.new_page(ctx)
            for date in dates:
                fc, tc = from_city.upper(), to_city.upper()
                url = self.URL_TPL.format(
                    from_city=fc,
                    to_city=tc,
                    from_name=urllib.parse.quote(self.CITY_NAME.get(fc, from_city)),
                    to_name=urllib.parse.quote(self.CITY_NAME.get(tc, to_city)),
                    date=date,
                )
                self.logger.info("[tongcheng] GET %s", url)
                captured = self.attach_xhr_collector(page, self.XHR_KEYS)
                try:
                    page.goto(url, wait_until="domcontentloaded")
                    page.wait_for_timeout(8000)
                    for _ in range(4):
                        try:
                            page.mouse.wheel(0, 2000)
                        except Exception:
                            pass
                        page.wait_for_timeout(1200)

                    offers = self._offers_from_captured(captured)
                    self._dump_xhr(captured, f"tongcheng_xhr_{date}")
                    if offers:
                        for o in offers:
                            results.append(FlightPrice(
                                platform=self.name,
                                from_city=from_city, to_city=to_city,
                                depart_date=date, price=float(o["price"]),
                                airline=o["airline"],
                                flight_no=o["flight_no"],
                                depart_time=o["depart_time"],
                                arrive_time=o["arrive_time"],
                                is_direct=o["is_direct"],
                                stop_info=o["stop_info"],
                                extra=json.dumps(
                                    {"direct": o["is_direct"], "stop": o["stop_info"]},
                                    ensure_ascii=False),
                            ))
                        n_direct = sum(1 for o in offers if o["is_direct"])
                        direct_min = min((o for o in offers if o["is_direct"]),
                                         key=lambda x: x["price"], default=None)
                        d_txt = (f"最低直达 ¥{direct_min['price']:.0f} "
                                 f"{direct_min['airline']} {direct_min['flight_no']}"
                                 if direct_min else "无直达")
                        self.logger.info(
                            "[tongcheng] %s 共 %d 班（直达 %d / 经停 %d），%s",
                            date, len(offers), n_direct, len(offers) - n_direct, d_txt)
                    else:
                        self.logger.warning("[tongcheng] %s 未解析到价格", date)
                        self._debug_snapshot(page, f"nopx_{date}")
                except Exception as e:
                    self.logger.exception("[tongcheng] %s 抓取异常: %s", date, e)
                self._sleep()
        return results

    def _offers_from_captured(self, captured: list) -> list:
        offers: list = []
        for item in captured:
            offers.extend(self._extract_offers(item.get("text", "")))
        if not offers:
            return []
        if self.airlines:
            offers = [o for o in offers
                      if (o["airline_code"] or "").upper() in self.airlines]
            if not offers:
                self.logger.warning("[tongcheng] 没有匹配航司 %s 的航班",
                                    ",".join(self.airlines))
                return []

        # 同一物理航班的多家航司共享代码（起降时间/经停相同）只保留最便宜的一条
        picked: dict = {}
        for o in sorted(offers, key=lambda x: (x["price"],
                                                0 if x["is_direct"] else 1,
                                                x["flight_no"])):
            key = (o["depart_time"], o["arrive_time"],
                   o["is_direct"], o["stop_info"])
            if key not in picked:
                picked[key] = o
        return list(picked.values())

    @staticmethod
    def _extract_offers(text: str) -> list:
        """解析 book1/flights 接口 JSON 的 data.fl[] 航班列表。

        每个航班返回：价格（lps[].atp 中含税且有票的最低价）、航司代码(ac)、
        航司简称(asn)、航班号(fn)、起降时间(dst/ast)、是否直达、经停信息。
        只采纳有票政策：lps[].brs[].al（余票数）!= 0。
        data.pc[] 是价格日历（含其它日期），必须排除。
        """
        if not text:
            return []
        try:
            obj = json.loads(text)
        except Exception:
            return []

        data = obj.get("data")
        if not isinstance(data, dict):
            return []

        offers: list = []
        fl = data.get("fl")
        if not isinstance(fl, list):
            return []
        for flt in fl:
            if not isinstance(flt, dict):
                continue
            fn = flt.get("fn") or ""
            code = (flt.get("ac") or "").upper()
            if not code:
                m = re.match(r"[A-Z0-9]{2}", fn.upper())
                code = m.group(0) if m else ""
            airline = flt.get("asn") or code

            # 经停标记：$dirStop = {"key": "经停", "value": "烟台", "time": "1时"}
            stop = flt.get("$dirStop")
            is_direct = True
            stop_info = ""
            if isinstance(stop, dict):
                if stop.get("value") or stop.get("key"):
                    is_direct = False
                    stop_info = "经停" + str(stop.get("value") or "")
                    if stop.get("time"):
                        stop_info += str(stop.get("time"))
            elif stop:
                is_direct = False
                stop_info = "经停"

            best = None
            for policy in flt.get("lps") or []:
                if not isinstance(policy, dict):
                    continue
                if not TongchengCrawler._has_ticket(policy.get("brs")):
                    continue
                try:
                    v = int(float(policy.get("atp")))
                except Exception:
                    continue
                if 100 <= v <= 50000 and (best is None or v < best):
                    best = v
            if best is None:
                continue

            offers.append({
                "price": best,
                "airline": airline,
                "airline_code": code,
                "flight_no": fn,
                "depart_time": flt.get("dst") or str(flt.get("dt") or "")[11:16],
                "arrive_time": flt.get("ast") or str(flt.get("at") or "")[11:16],
                "is_direct": is_direct,
                "stop_info": stop_info,
            })
        return offers

    @staticmethod
    def _has_ticket(brs) -> bool:
        """brs[].al 为余票数，-1 表示充足，>0 表示有票，0 表示无票。"""
        if not isinstance(brs, list) or not brs:
            return True  # 无余票信息时不误杀
        for b in brs:
            if isinstance(b, dict):
                al = b.get("al")
                try:
                    if al is None or int(al) != 0:
                        return True
                except Exception:
                    return True
        return False

    def _dump_xhr(self, captured: list, tag: str):
        if not self.debug or not captured:
            return
        os.makedirs(self.debug_dir, exist_ok=True)
        path = os.path.join(self.debug_dir, tag + ".txt")
        try:
            with open(path, "w", encoding="utf-8") as f:
                for i, item in enumerate(captured):
                    f.write(f"\n----- [{i}] {item['url']} -----\n")
                    f.write((item.get("text") or "")[:200000])
                    f.write("\n")
            self.logger.info("[tongcheng] 已保存 XHR: %s", path)
        except Exception:
            pass
