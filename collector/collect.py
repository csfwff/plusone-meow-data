#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
喜加一喵 · 采集端（M1 范围：Steam / Epic / Keylol）

设计约束（来自规格 v0.6 §6）：
- 每个源独立超时与降级，单源异常不阻塞整体；
- Steam 的 -100% 判据必须是 `discount_percent == 100 且 final == 0`；
- Epic 的免费判据必须是 `totalPrice.discountPrice == 0` **且**处于促销时间窗内，
  绝不能用 `discountPercentage`（有折扣百分比为 0 但价格已归零的样本）；
- Epic 的 URL 只能从 `offerMappings[0].pageSlug` 取：`productSlug` 是 null，
  `urlSlug` 是裸 hex 不是 URL 段；
- Keylol 只是线索源，必须回查 appdetails 才能升级 confidence。

用法：
    python collect.py --out data            # 正常产出 data/freebies.json + data/version.json
    python collect.py --out data --dry-run  # 只打印，不写文件
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

try:
    import requests
except ImportError:  # pragma: no cover
    print("需要 requests：pip install -r requirements.txt", file=sys.stderr)
    raise

# Windows 控制台默认 GBK，遇到「¥」会直接抛 UnicodeEncodeError；统一改成 UTF-8。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}

RETENTION_DAYS = 7
TIMEOUT = 10
RETRIES = 2


# ---------------------------------------------------------------- 基础设施


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_epoch(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def get_json(session: requests.Session, url: str, **kwargs) -> Optional[Any]:
    """带超时与有限重试的 GET。失败返回 None，绝不让单个源炸掉整轮。"""
    last_error: Optional[Exception] = None
    for attempt in range(RETRIES + 1):
        try:
            resp = session.get(url, headers=HEADERS, timeout=TIMEOUT, **kwargs)
            if resp.status_code == 200:
                return resp.json()
            last_error = RuntimeError(f"HTTP {resp.status_code}")
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        if attempt < RETRIES:
            time.sleep(1.5 * (attempt + 1))
    print(f"  ! {url} 失败：{last_error}", file=sys.stderr)
    return None


def get_text(session: requests.Session, url: str, **kwargs) -> Optional[str]:
    for attempt in range(RETRIES + 1):
        try:
            resp = session.get(url, headers=HEADERS, timeout=TIMEOUT, **kwargs)
            if resp.status_code == 200:
                return resp.text
        except Exception as exc:  # noqa: BLE001
            print(f"  ! {url} 失败：{exc}", file=sys.stderr)
        if attempt < RETRIES:
            time.sleep(1.5 * (attempt + 1))
    return None


# ---------------------------------------------------------------- 页面形态

RE_SECTION_ADD_TO_CART = re.compile(r'id=["\']game_area_purchase_section_add_to_cart_(\d+)["\']')
RE_FORM_ADD_TO_CART = re.compile(
    r'<form[^>]*name=["\']add_to_cart_(\d+)["\'][^>]*>(.*?)</form>',
    re.IGNORECASE | re.DOTALL,
)
RE_INPUT_SUBID = re.compile(r'name=["\']subid["\'][^>]*value=["\'](\d+)["\']', re.IGNORECASE)
RE_INPUT_SUBID_REVERSED = re.compile(r'value=["\'](\d+)["\'][^>]*name=["\']subid["\']', re.IGNORECASE)
RE_ADD_FREE_LICENSE = re.compile(r"AddFreeLicense\(\s*['\"]?(\d+)['\"]?")
RE_DATA_PACKAGE = re.compile(r'data-(?:packageid|subid)=["\'](\d+)["\']', re.IGNORECASE)
RE_FREE_SECTION = re.compile(r'id=["\']game_area_purchase_section_free_(\d+)["\']')
RE_STEAM_RUN = re.compile(r"steam://run/(\d+)")

# 噪音标题：试玩、Demo、原声、预告片都不是「喜加一」
_NOISE_TITLE = re.compile(r"试玩|Demo|原声|Soundtrack|预告片|壁纸|Artbook|Beta|测试版", re.IGNORECASE)


@dataclass
class PageShape:
    """商店页购买区形态。只当线索，不当许可——客户端还会再校验一次价格。"""

    add_to_cart_sections: List[str] = field(default_factory=list)
    form_sub_ids: List[str] = field(default_factory=list)
    form_input_sub_ids: List[str] = field(default_factory=list)
    add_free_license_args: List[str] = field(default_factory=list)
    data_package_ids: List[str] = field(default_factory=list)
    free_section_app_ids: List[str] = field(default_factory=list)
    free_run_app_ids: List[str] = field(default_factory=list)

    @property
    def has_add_to_cart_form(self) -> bool:
        return bool(self.add_to_cart_sections or self.form_sub_ids)

    @property
    def has_free_card(self) -> bool:
        return bool(self.free_section_app_ids or self.free_run_app_ids)

    def candidate_sub_ids(self) -> List[str]:
        merged = (
            self.add_free_license_args
            + self.form_input_sub_ids
            + self.form_sub_ids
            + self.data_package_ids
        )
        seen, out = set(), []
        for value in merged:
            if value not in seen:
                seen.add(value)
                out.append(value)
        return out


def parse_page_shape(page: str) -> PageShape:
    shape = PageShape()
    shape.add_to_cart_sections = _dedupe(RE_SECTION_ADD_TO_CART.findall(page))
    forms = RE_FORM_ADD_TO_CART.findall(page)
    shape.form_sub_ids = _dedupe([m[0] for m in forms])
    inner: List[str] = []
    for _, block in forms:
        # 只在 form 块内部找 subid：整页裸抓会抓到 DLC / 原声带的包号
        inner += RE_INPUT_SUBID.findall(block)
        inner += RE_INPUT_SUBID_REVERSED.findall(block)
    shape.form_input_sub_ids = _dedupe(inner)
    shape.add_free_license_args = _dedupe(RE_ADD_FREE_LICENSE.findall(page))
    shape.data_package_ids = _dedupe(RE_DATA_PACKAGE.findall(page))
    shape.free_section_app_ids = _dedupe(RE_FREE_SECTION.findall(page))
    shape.free_run_app_ids = _dedupe(RE_STEAM_RUN.findall(page))
    return shape


def _dedupe(values: Iterable[str]) -> List[str]:
    seen, out = set(), []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


# ---------------------------------------------------------------- 条目构造


def make_item(
    *,
    platform: str,
    uid: str,
    title: str,
    url: str,
    free_type: str,
    source: str,
    confidence: str,
    claim_channel: str,
    start_at: Optional[datetime] = None,
    end_at: Optional[datetime] = None,
    app_id: Optional[str] = None,
    sub_id: Optional[str] = None,
    original_price: Optional[str] = None,
    is_f2p_conversion: bool = False,
    image: Optional[str] = None,
    is_mobile: bool = False,
    coupon: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "id": f"{platform}-{uid}",
        "platform": platform,
        "title": title,
        "url": url,
        "free_type": free_type,
        "status": "active",
        "start_at": iso(start_at),
        "end_at": iso(end_at),
        "source": source,
        "confidence": confidence,
        "fetched_at": iso(now_utc()),
        "extra": {
            "app_id": app_id,
            "sub_id": sub_id,
            "original_price": original_price,
            "is_f2p_conversion": is_f2p_conversion,
            "claim_channel": claim_channel,
            "image": image,
            "is_mobile": is_mobile,
            # Unity 这类"必须输入当周优惠码才 0 元"的条目，把码带出来给用户看
            "coupon": coupon,
        },
    }


# ---------------------------------------------------------------- Steam


class SteamSource:
    name = "steam_api"

    def __init__(self, session: requests.Session):
        self.session = session

    def collect(self) -> List[Dict[str, Any]]:
        app_ids = self._free_specials()
        print(f"  steam: 候选 {len(app_ids)} 个")
        items: List[Dict[str, Any]] = []
        for app_id in app_ids[:40]:
            item = self._build(app_id)
            if item:
                items.append(item)
            time.sleep(0.4)  # 别把 Steam 打疼
        return items

    def _free_specials(self) -> List[str]:
        """用商店搜索的 free specials 列表拿候选 appid。"""
        url = (
            "https://store.steampowered.com/search/results/"
            "?query&start=0&count=100&specials=1&maxprice=free&infinite=1&cc=cn&l=schinese"
        )
        data = get_json(self.session, url)
        if not isinstance(data, dict):
            return []
        page = data.get("results_html") or ""
        return _dedupe(re.findall(r'data-ds-appid="(\d+)"', page))

    def _build(self, app_id: str) -> Optional[Dict[str, Any]]:
        details = get_json(
            self.session,
            f"https://store.steampowered.com/api/appdetails?appids={app_id}&cc=cn&l=schinese",
        )
        if not isinstance(details, dict):
            return None
        node = details.get(app_id) or {}
        if not node.get("success"):
            return None
        data = node.get("data") or {}
        price = data.get("price_overview") or {}
        discount = int(price.get("discount_percent") or 0)
        final = price.get("final")
        # 唯一判据：真的 100% 且真的 0 元
        if discount != 100 or final != 0:
            return None

        page = get_text(
            self.session,
            f"https://store.steampowered.com/app/{app_id}/?cc=cn&l=schinese",
        )
        shape = parse_page_shape(page or "")
        sub_id = None
        claim_channel = "manual"
        confidence = "medium"

        if shape.candidate_sub_ids():
            sub_id = shape.candidate_sub_ids()[0]
            claim_channel = "api"
            confidence = "high"
        else:
            packages = data.get("packages") or []
            # 只有在确认 -100% 的前提下才允许回落到 packages[]：
            # 对常驻 F2P 页面，packages[] 会指向 Commercial License / 付费包。
            if packages:
                sub_id = str(packages[0])
                claim_channel = "api"
                confidence = "high"

        if not shape.has_add_to_cart_form and not shape.has_free_card:
            claim_channel = "manual"
            confidence = "low"

        # DLC / 原声带不进入自动入库集合（规格 §5.2），但仍值得显示
        app_type = (data.get("type") or "game").lower()
        if app_type == "dlc":
            free_type = "dlc"
            claim_channel = "manual"
            confidence = "low"
        elif app_type in ("game", "software"):
            free_type = "keep"
        else:
            return None

        return make_item(
            platform="steam",
            uid=app_id,
            title=data.get("name") or f"App {app_id}",
            url=f"https://store.steampowered.com/app/{app_id}/",
            free_type=free_type,
            source=self.name,
            confidence=confidence,
            claim_channel=claim_channel,
            end_at=None,  # appdetails 没有截止时间；由页面/人工判断
            app_id=app_id,
            sub_id=sub_id,
            original_price=_fmt_price(price.get("initial"), price.get("currency")),
            image=data.get("header_image") or (data.get("capsule_image") or None),
        )


def _fmt_price(cents: Optional[int], currency: Optional[str]) -> Optional[str]:
    if cents in (None, 0):
        return None
    symbol = {"CNY": "¥", "USD": "$", "EUR": "€"}.get(currency or "", "")
    return f"{symbol} {cents / 100:.2f}".strip()


# ---------------------------------------------------------------- Epic


class EpicSource:
    name = "epic_api"
    ENDPOINT = (
        "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
        "?locale=zh-CN&country=CN"
    )

    def __init__(self, session: requests.Session):
        self.session = session

    def collect(self) -> List[Dict[str, Any]]:
        data = get_json(self.session, self.ENDPOINT)
        if not isinstance(data, dict):
            return []
        elements = (
            (((data.get("data") or {}).get("Catalog") or {}).get("searchStore") or {}).get("elements")
            or []
        )
        print(f"  epic: 候选 {len(elements)} 个")

        now = now_utc()
        items: List[Dict[str, Any]] = []
        for element in elements:
            item = self._build(element, now)
            if item:
                items.append(item)
        return items

    def _build(self, element: Dict[str, Any], now: datetime) -> Optional[Dict[str, Any]]:
        total = ((element.get("price") or {}).get("totalPrice") or {})
        if total.get("discountPrice") != 0:
            return None

        # 双层嵌套：promotions.promotionalOffers[0].promotionalOffers[0]
        promo = self._active_promo(element.get("promotions"), now)
        if promo is None:
            return None
        start_at = parse_epoch(promo.get("startDate"))
        end_at = parse_epoch(promo.get("endDate"))
        if promo.get("discountSetting", {}).get("discountPercentage") != 0:
            return None

        slug = self._page_slug(element)
        if not slug:
            return None

        title = element.get("title") or "Epic 免费游戏"
        return make_item(
            platform="epic",
            uid=slug,
            title=title,
            url=f"https://store.epicgames.com/zh-CN/p/{slug}",
            free_type="keep",
            source=self.name,
            # Epic 没有可离线确证的包号，所以最高只能是 medium
            confidence="medium",
            claim_channel="manual",
            start_at=start_at,
            end_at=end_at,
            original_price=_fmt_price(total.get("originalPrice"), total.get("currencyCode")),
            image=self._image(element),
        )

    @staticmethod
    def _image(element: Dict[str, Any]) -> Optional[str]:
        """Epic 的商品图在 keyImages 里，优先宽的横图，竖图/缩略图兜底。"""
        images = element.get("keyImages") or []
        preferred = (
            "OfferImageWide",
            "DieselStoreFrontWide",
            "Thumbnail",
            "DieselStoreFrontTall",
            "OfferImageTall",
        )
        for wanted in preferred:
            for image in images:
                if image.get("type") == wanted and image.get("url"):
                    return image["url"]
        for image in images:
            if image.get("url"):
                return image["url"]
        return None

    @staticmethod
    def _active_promo(promotions: Any, now: datetime) -> Optional[Dict[str, Any]]:
        if not isinstance(promotions, dict):
            return None
        offers = promotions.get("promotionalOffers") or []
        for group in offers:
            for promo in group.get("promotionalOffers") or []:
                start = parse_epoch(promo.get("startDate"))
                end = parse_epoch(promo.get("endDate"))
                # "今晚 0 点开始免费"的条目不能算成现在免费
                if start and end and start <= now <= end:
                    return promo
        return None

    @staticmethod
    def _page_slug(element: Dict[str, Any]) -> Optional[str]:
        mappings = element.get("offerMappings") or []
        if mappings and isinstance(mappings, list):
            slug = (mappings[0] or {}).get("pageSlug")
            if slug:
                return slug
        catalog_ns = ((element.get("catalogNs") or {}).get("mappings") or [])
        if catalog_ns and isinstance(catalog_ns, list):
            slug = (catalog_ns[0] or {}).get("pageSlug")
            if slug:
                return slug
        # productSlug 对免费游戏常是 null；urlSlug 是裸 hex，不可当路径用
        return (element.get("productSlug") or "").split("/")[-1] or None


# ---------------------------------------------------------------- Keylol


RE_CN_DATE = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")


def cn_date_to_utc(text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """
    从中文标题里取"12月19日"这种日期，当作**北京时间当天 23:59** 的截止时刻。

    用途：Keylol 的"《X》将于12月19日转为付费"这类帖子，日期就是全部价值——
    没有它，列表里只剩一个没有截止时间的条目，提醒不到人。
    """
    match = RE_CN_DATE.search(text or "")
    if not match:
        return None
    now = now or now_utc()
    month, day = int(match.group(1)), int(match.group(2))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    cst = timezone(timedelta(hours=8))
    for year in (now.year, now.year + 1):
        try:
            moment = datetime(year, month, day, 23, 59, tzinfo=cst)
        except ValueError:
            return None
        if moment >= now:
            return moment.astimezone(timezone.utc)
    return None

class KeylolSource:
    """社区线索源：只负责"可能有限免"，必须回查 appdetails 才能升级。"""

    name = "keylol"
    RSS = "https://keylol.com/forum.php?mod=rss&fid=319"
    KEYWORDS = ("免费", "喜加一", "限免", "领取", "白嫖", "F2P", "转付费")

    def __init__(self, session: requests.Session):
        self.session = session

    def collect(self) -> List[Dict[str, Any]]:
        text = get_text(self.session, self.RSS)
        if not text:
            return []
        entries = re.findall(r"<item>(.*?)</item>", text, re.DOTALL)
        print(f"  keylol: 候选 {len(entries)} 条")
        items: List[Dict[str, Any]] = []
        for entry in entries:
            title = _tag(entry, "title")
            if not title or not any(k.lower() in title.lower() for k in self.KEYWORDS):
                continue
            for game_name in _extract_game_names(title):
                item = self._resolve(game_name, title)
                if item:
                    items.append(item)
                time.sleep(0.5)
                if len(items) >= 12:
                    return items
        return items

    def _resolve(self, game_name: str, post_title: str = "") -> Optional[Dict[str, Any]]:
        search = get_json(
            self.session,
            "https://store.steampowered.com/api/storesearch/"
            f"?term={requests.utils.quote(game_name)}&cc=cn&l=schinese",
        )
        if not isinstance(search, dict):
            return None
        candidates = search.get("items") or []
        if not candidates:
            return None
        app_id = str(candidates[0].get("id") or "")
        if not app_id:
            return None

        details = get_json(
            self.session,
            f"https://store.steampowered.com/api/appdetails?appids={app_id}&cc=cn&l=schinese",
        )
        if not isinstance(details, dict):
            return None
        node = details.get(app_id) or {}
        if not node.get("success"):
            return None
        data = node.get("data") or {}

        # 噪音过滤：试玩/Demo/原声/预告片不是「喜加一」，进了列表只会让人点空
        app_type = (data.get("type") or "game").lower()
        title = data.get("name") or game_name
        if app_type not in ("game", "software"):
            return None
        if _NOISE_TITLE.search(title):
            return None

        price = data.get("price_overview") or {}
        is_free = bool(data.get("is_free"))
        discount = int(price.get("discount_percent") or 0)
        if not (is_free or discount == 100):
            return None

        page = get_text(
            self.session,
            f"https://store.steampowered.com/app/{app_id}/?cc=cn&l=schinese",
        )
        shape = parse_page_shape(page or "")
        sub_id = shape.candidate_sub_ids()[0] if shape.candidate_sub_ids() else None

        # 解析得到包号才升级 high；否则保持 low（自然也就不会有自动入库按钮）
        confidence = "high" if sub_id else "low"
        claim_channel = "api" if sub_id else ("page" if shape.has_free_card else "manual")

        return make_item(
            platform="steam",
            uid=app_id,
            title=data.get("name") or game_name,
            url=f"https://store.steampowered.com/app/{app_id}/",
            free_type="keep",
            source=self.name,
            confidence=confidence,
            claim_channel=claim_channel,
            app_id=app_id,
            sub_id=sub_id,
            original_price=_fmt_price(price.get("initial"), price.get("currency")),
            is_f2p_conversion=is_free and discount != 100,
            # 帖子标题里的日期就是截止时间（"将于12月19日转为付费"），
            # 没有它这条只剩一个没有期限的条目，提醒不到人。
            end_at=cn_date_to_utc(post_title),
            image=data.get("header_image"),
        )

def _tag(block: str, tag: str) -> Optional[str]:
    match = re.search(rf"<{tag}>(.*?)</{tag}>", block, re.DOTALL)
    if not match:
        return None
    value = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", match.group(1), flags=re.DOTALL)
    return html.unescape(value.strip()) or None


def _extract_game_names(title: str) -> List[str]:
    names = re.findall(r"[《【\[]([^》】\]]+)[》】\]]", title)
    cleaned = []
    for name in names:
        name = name.strip()
        if 1 < len(name) <= 60:
            cleaned.append(name)
    return cleaned[:2]


# ---------------------------------------------------------------- GamerPower


class GamerPowerSource:
    """
    聚合源：GamerPower。一个接口覆盖 GOG / itch.io / IndieGala / Ubisoft / 手机端等，
    正好补上 §6.2 里"其余源全部推 M5"那一块。

    定位是**信息补全**，不是一手判据：
    - confidence 一律 low；
    - claim_channel 一律 manual（App 里不会出现自动入库按钮，只给"去领取"）；
    - 与 Steam / Epic 一手源重复的条目会被标题去重掉（见 merge）。

    `status=active` 是它自己的判断，不能全信（例如它把下周才开的 Epic 赠品也标成 active），
    所以 App 侧只当"有这么个东西"，时间窗以点击后看到的页面为准。
    """

    name = "gamerpower"
    URL = "https://www.gamerpower.com/api/giveaways?type=game&status=active"

    # 只有这些站点是"发 key"的。
    # IndieGala 不在里面：它的 galaFreebies 是**直接进 IndieGala 库的 DRM-free 下载**
    #（真机抓页面确认："go to your Library in the Showcase section"），
    # 早先把它算进来导致所有 IG 条目都被误标成"领 Key"。
    KEY_STORES = ("fanatical", "prime gaming", "humble")

    def __init__(self, session: requests.Session, epic_titles: Optional[set] = None):
        self.session = session
        # 仅用于日志/调试：Epic 每周免费的标题集合。
        # **不能拿它当过滤器**——Epic 还有"发行商限免"（例如 Zi / Julai），
        # 那类赠品根本不进 freeGamesPromotions，一手接口永远不会返回它们。
        self.epic_titles = epic_titles or set()

    def collect(self) -> List[Dict[str, Any]]:
        data = get_json(self.session, self.URL)
        if not isinstance(data, list):
            return []
        print(f"  gamerpower: 候选 {len(data)} 条")
        items: List[Dict[str, Any]] = []
        for entry in data:
            item = self._build(entry)
            if item:
                items.append(item)
        _save_url_cache(_URL_CACHE)
        return items

    def _build(self, entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        raw_title = (entry.get("title") or "").strip()
        if not raw_title:
            return None
        platforms = entry.get("platforms") or ""
        lowered = platforms.lower()
        text = f"{raw_title} {entry.get('description') or ''}".lower()

        if "epic games store" in lowered:
            platform = "epic"
        elif "steam" in lowered:
            platform = "steam"
        elif "gog" in lowered:
            platform = "gog"
        elif "itch.io" in lowered:
            platform = "itch"
        elif "fanatical" in lowered or "fanatical" in text:
            platform = "fanatical"
        elif "fab" in lowered or "fab.com" in text:
            platform = "fab"
        # IndieGala 的 platforms 字段只写 "PC, DRM-Free"，门店名只在标题里
        elif "indiegala" in text:
            platform = "indiegala"
        else:
            platform = "other"

        cleaned_title = _clean_gp_title(raw_title)

        # 注意：这里**不**用 Epic 一手源过滤。
        # Epic 除每周免费外还有"发行商限免"（Zi / Julai 属于这类），
        # freeGamesPromotions 不会返回它们；一刀切会误杀真数据。
        # 与 Epic 每周免费重复的条目，靠 merge() 的标题去重解决（一手源优先）。

        # 手游赠品：GamerPower 的 platforms 会写 "Android, iOS"。
        # 这类只能在 Epic 移动端领取，WebView 里点不出结果（Horn 就是这种）。
        is_mobile = any(k in lowered for k in ("android", "ios")) or "(mobile)" in text

        # 判据按证据来：明确说发 Steam key 才算 key，
        # 否则凡是"进库"的平台（含 IndieGala 的 DRM-free 库）都算 keep。
        if "steam key" in text or "steam-key" in text:
            free_type = "key"
        elif any(store in text for store in self.KEY_STORES):
            free_type = "key"
        elif platform in ("epic", "steam", "gog", "itch", "indiegala", "stove", "fanatical"):
            free_type = "keep"
        else:
            free_type = "unknown"
        uid = str(entry.get("id") or "")
        if not uid:
            return None

        # 跟一次跳转，存真实商店页（结果有文件缓存，不会每轮重复请求）
        raw_url = entry.get("open_giveaway_url") or entry.get("gamerpower_url") or ""
        real_url = resolve_store_url(self.session, raw_url)

        # 平台以真实域名优先：GamerPower 的 platforms 文案经常不写门店名
        by_host = platform_from_url(real_url)
        if by_host:
            platform = by_host

        # 跳过去只是商店首页/落地页时，链接没有价值，保留原始链接
        if real_url != raw_url and not looks_like_product_page(real_url, platform):
            real_url = raw_url

        return make_item(
            platform=platform,
            uid=uid,
            title=cleaned_title,
            url=real_url,
            free_type=free_type,
            source=self.name,
            confidence="low",
            claim_channel="manual",
            start_at=_parse_dt(entry.get("published_date")),
            end_at=_parse_dt(entry.get("end_date")),
            original_price=(entry.get("worth") or "").strip() or None,
            image=entry.get("image") or entry.get("thumbnail"),
            is_mobile=is_mobile,
        )


# ------------------------------------------------------- 跳转链接解析（GamerPower）
#
# GamerPower 的 `open_giveaway_url` 是它自己的跳转页（gamerpower.com/open/...），
# 真正的商店页要靠 301 跟出来。以前把这个链接原样写进数据，带来两个问题：
#   1. App 每次打开都要多跳一次，慢；
#   2. **Epic 条目的 slug 解析不出来**（URL 是 gamerpower 的），
#      领取页里"自动领取"按钮会消失（真机反馈过）。
# 所以在采集端一次性跟到底，数据里存真实商店地址；结果缓存到文件，避免每轮重复请求。

URL_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".url_cache.json")


def _load_url_cache() -> Dict[str, str]:
    try:
        with open(URL_CACHE_PATH, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_url_cache(cache: Dict[str, str]) -> None:
    try:
        with open(URL_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=0, sort_keys=True)
    except OSError:
        pass


_URL_CACHE: Dict[str, str] = _load_url_cache()


def resolve_store_url(session: requests.Session, url: str, timeout: int = 15) -> str:
    """把跳转链接跟到真实商店页；解析失败就原样返回（不能因此丢条目）。"""
    hosts = ("gamerpower.com", "cheapshark.com")
    if not url or not any(h in url for h in hosts):
        return url

    cached = _URL_CACHE.get(url)
    if cached:
        return cached

    try:
        # HEAD 更省流量；个别站点不支持 HEAD，退化成 GET（只要头部，读完立刻关）
        resp = session.head(url, allow_redirects=True, timeout=timeout)
        final = resp.url or ""
        if not final or final == url or "gamerpower.com" in final:
            resp = session.get(url, allow_redirects=True, timeout=timeout, stream=True)
            final = resp.url or ""
            resp.close()
        if final and not any(h in final for h in ("gamerpower.com", "cheapshark.com")):
            _URL_CACHE[url] = final
            return final
    except Exception as exc:  # 网络问题不该让整轮采集失败
        print(f"  gamerpower: 解析跳转失败 {url}: {exc}")
    return url


# 真实域名比 GamerPower 的 `platforms` 文案可靠：它能直接说明"页面到底在谁家"。
# 例：Horn 的 platforms 写着别的，跳转后落在 store.epicgames.com，就该是 epic。
_HOST_PLATFORMS = (
    ("store.epicgames.com", "epic"),
    ("epicgames.com", "epic"),
    ("store.steampowered.com", "steam"),
    ("steamcommunity.com", "steam"),
    ("steampowered.com", "steam"),
    ("gog.com", "gog"),
    ("itch.io", "itch"),
    ("indiegala.com", "indiegala"),
    ("fanatical.com", "fanatical"),
    ("onstove.com", "stove"),
    ("fab.com", "fab"),
)


def platform_from_url(url: str) -> Optional[str]:
    """按真实地址判断平台；认不出返回 None（调用方保留原判断）。"""
    lowered = (url or "").lower()
    for host, platform in _HOST_PLATFORMS:
        if host in lowered:
            return platform
    return None


def looks_like_product_page(url: str, platform: str) -> bool:
    """
    真实地址是不是**那个游戏**的页面，而不只是商店首页/落地页。
    例：Horn 的跳转落在 `store.epicgames.com/mobile`，那不是商品页，
    存下来等于给用户一个没用的链接——这种情况宁可保留原始链接。
    """
    from urllib.parse import urlparse

    parsed = urlparse(url or "")
    lowered = (url or "").lower()
    path = (parsed.path or "").strip("/")

    if platform == "steam":
        return "/app/" in lowered
    if platform == "epic":
        return "/p/" in lowered
    if platform == "gog":
        return "/game/" in lowered
    if platform == "itch":
        # 形如 https://garagemonke.itch.io/rulebound：子域是作者，路径是游戏
        return parsed.netloc.lower().endswith("itch.io") and bool(path)
    if platform == "indiegala":
        return parsed.netloc.lower().endswith("indiegala.com") and bool(path)
    return True


RE_GP_PARENS = re.compile(r"\s*[\(\[](?P<inner>[^\)\]]*)[\)\]]", re.IGNORECASE)
GP_STORE_WORDS = (
    "epic games", "steam", "gog", "itch.io", "indiegala",
    "ubisoft", "prime gaming", "drm-free", "humble",
    # 平台/设备后缀也一并去掉，否则标题会变成 "GigaBash (Stove)"、"Sharknado VR (Rift)"
    "stove", "rift", "oculus", "quest", "vive", "mobile", "android", "ios",
    "ps4", "ps5", "xbox", "switch",
)
RE_GP_TRAILING = re.compile(r"\s*\b(giveaway|key)\b\s*$", re.IGNORECASE)


def _clean_gp_title(title: str) -> str:
    """"Dwarven Realms (Steam) Key" → "Dwarven Realms"；"Zi (Epic Games) Giveaway" → "Zi"。"""

    def strip_store(match: "re.Match[str]") -> str:
        inner = match.group("inner").lower()
        return "" if any(word in inner for word in GP_STORE_WORDS) else match.group(0)

    cleaned = RE_GP_PARENS.sub(strip_store, title)
    for _ in range(2):  # "… Giveaway Key" 这种连续后缀
        cleaned = RE_GP_TRAILING.sub("", cleaned)
    return cleaned.strip() or title


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    """GamerPower 用 "2026-12-14 23:59:00"（UTC，无时区标记）。"""
    if not value or value == "N/A":
        return None
    raw = value.strip()
    # Fab 等接口给的是 ISO 8601（2026-12-15T14:59:00Z）
    if "T" in raw:
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------- 合并与写出


def business_hash(items: List[Dict[str, Any]]) -> str:
    """hash 排除 fetched_at：只有条目新增/变更/过期时才变（规格 §5.4）。"""
    stable = []
    for item in sorted(items, key=lambda x: x["id"]):
        copy = json.loads(json.dumps(item))
        copy.pop("fetched_at", None)
        stable.append(copy)
    blob = json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# 同一款游戏被多个源同时收录时，谁的数据更可信就用谁的。
# 注意 GamerPower 排在 CheapShark 之前：它的跳转能解析出**真实商品页**，
# 而 cheapshark 的 redirect 是浏览器跳转，服务端跟不到（实测）。
SOURCE_RANK = {"steam_api": 9, "epic_api": 8, "fab_api": 7, "unity_api": 7, "ubisoft_api": 7, "microsoft_api": 6, "keylol": 3, "gamerpower": 2, "cheapshark": 1}


def norm_title(title: str) -> str:
    """标题归一化：小写、去掉门店后缀与标点，用来跨源去重。"""
    value = title.lower()
    value = re.sub(r"\((epic games|steam|gog|itch\.io|indiegala|ubisoft|prime gaming)[^)]*\)", " ", value)
    value = re.sub(r"\bgiveaway\b", " ", value)
    value = re.sub(r"[^\w\u4e00-\u9fff]+", "", value)
    return value


def merge(*groups: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """去重：platform + 平台唯一 ID 优先；再按归一化标题做跨源去重（一手源优先）。"""
    merged: Dict[str, Dict[str, Any]] = {}
    rank = {"high": 3, "medium": 2, "low": 1}
    for group in groups:
        for item in group:
            key = item["id"]
            existing = merged.get(key)
            if existing is None:
                merged[key] = item
                continue
            better = rank.get(item["confidence"], 0) > rank.get(existing["confidence"], 0)
            if better:
                merged[key] = item
            elif item["extra"].get("sub_id") and not existing["extra"].get("sub_id"):
                existing["extra"]["sub_id"] = item["extra"]["sub_id"]
                existing["confidence"] = item["confidence"]
                existing["extra"]["claim_channel"] = item["extra"]["claim_channel"]

    # 跨源标题去重：Epic API 已经给了 Strange Antiquities，GamerPower 就不该再来一条
    deduped: List[Dict[str, Any]] = []
    seen: Dict[str, Dict[str, Any]] = {}
    def _is_redirect(item: Dict[str, Any]) -> int:
        """跳转页（gamerpower/cheapshark 自己的链接）排后面：能拿真实商品页就拿。"""
        url = (item.get("url") or "").lower()
        return 1 if ("gamerpower.com" in url or "cheapshark.com" in url) else 0

    for item in sorted(
        merged.values(),
        key=lambda i: (_is_redirect(i), -SOURCE_RANK.get(i.get("source", ""), 0)),
    ):
        normalized = norm_title(item.get("title", ""))
        if normalized and normalized in seen:
            continue
        if normalized:
            seen[normalized] = item
        deduped.append(item)

    return sorted(deduped, key=lambda x: (x["platform"], x["title"]))


def mark_expired(items: List[Dict[str, Any]], now: datetime) -> List[Dict[str, Any]]:
    kept = []
    for item in items:
        end_at = parse_epoch(item.get("end_at"))
        if end_at is not None and end_at < now:
            item["status"] = "expired"
            if end_at < now - timedelta(days=RETENTION_DAYS):
                continue  # 过期 7 天后彻底删除
        else:
            item["status"] = "active"
        kept.append(item)
    return kept


def write_outputs(out_dir: str, items: List[Dict[str, Any]]) -> Dict[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    freebies_path = os.path.join(out_dir, "freebies.json")
    version_path = os.path.join(out_dir, "version.json")

    digest = business_hash(items)
    previous_hash = None
    if os.path.exists(version_path):
        try:
            with open(version_path, encoding="utf-8") as handle:
                previous_hash = json.load(handle).get("hash")
        except (OSError, json.JSONDecodeError):
            previous_hash = None

    if previous_hash == digest and os.path.exists(freebies_path):
        print(f"业务字段无变化（hash={digest[:12]}），不写入，避免空提交")
        return {"hash": digest, "changed": "false"}

    with open(freebies_path, "w", encoding="utf-8") as handle:
        json.dump(items, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    version = {"hash": digest, "count": len(items), "updated_at": iso(now_utc())}
    with open(version_path, "w", encoding="utf-8") as handle:
        json.dump(version, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    print(f"写出 {len(items)} 条，hash={digest[:12]}")
    return {"hash": digest, "changed": "true"}


class CheapSharkSource:
    """
    聚合源：CheapShark（官方公开 API，无需签名，但要求规范的 User-Agent）。

    它给的是"当前售价 = 0"的条目，并且**自带 storeID 与 steamAppID**：
    - storeID 直接说明平台，比从文案里猜准得多；
    - steamAppID 能回查 Steam 中文名，用来满足"中文标题"。

    定位同 GamerPower：线索源——confidence=low、claim_channel=manual，
    判据仍以点开后的商店页为准。
    """

    name = "cheapshark"
    URL = "https://www.cheapshark.com/api/1.0/deals?upperPrice=0&pageSize=60"

    # CheapShark 的 storeID → 我们的平台名（只列我们认识的）
    STORE_PLATFORM = {
        "1": "steam",
        "7": "gog",
        "15": "fanatical",
        "25": "epic",
        "30": "indiegala",
    }
    KEEP_PLATFORMS = {"steam", "gog", "epic", "indiegala", "fanatical"}

    def __init__(self, session: requests.Session):
        self.session = session
        self._zh_names: Dict[str, Optional[str]] = {}

    def collect(self) -> List[Dict[str, Any]]:
        data = get_json(self.session, self.URL)
        if not isinstance(data, list):
            return []
        print(f"  cheapshark: 候选 {len(data)} 条")
        items: List[Dict[str, Any]] = []
        for deal in data:
            item = self._build(deal)
            if item:
                items.append(item)
        return items

    def _build(self, deal: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        sale = str(deal.get("salePrice") or "")
        if sale not in ("0.00", "0"):
            return None

        store = str(deal.get("storeID") or "")
        platform = self.STORE_PLATFORM.get(store)
        if not platform:
            return None

        title = (deal.get("title") or "").strip()
        if not title:
            return None

        app_id = str(deal.get("steamAppID") or "").strip()
        zh_name = self._steam_zh_name(app_id) if (platform == "steam" and app_id) else None

        # Steam 有 steamAppID，可以直接拼出规范商品页——比它的 redirect 更可靠
        # （cheapshark 的 redirect 是浏览器跳转，服务端 HEAD/GET 跟不到）
        deal_id = deal.get("dealID") or ""
        if platform == "steam" and app_id:
            real_url = f"https://store.steampowered.com/app/{app_id}/"
        else:
            raw_url = f"https://www.cheapshark.com/redirect?dealID={deal_id}" if deal_id else ""
            real_url = resolve_store_url(self.session, raw_url)

        return make_item(
            platform=platform,
            uid=f"{store}-{deal.get('gameID') or deal_id}",
            title=zh_name or title,
            url=real_url,
            free_type="keep" if platform in self.KEEP_PLATFORMS else "unknown",
            source=self.name,
            confidence="low",
            claim_channel="manual",
            original_price=(
                f"{deal.get('normalPrice')} USD" if deal.get("normalPrice") else None
            ),
            image=deal.get("thumb"),
        )

    def _steam_zh_name(self, app_id: str) -> Optional[str]:
        """Steam 的 schinese 名称；查过一次就记住，避免重复请求。"""
        if app_id in self._zh_names:
            return self._zh_names[app_id]
        name: Optional[str] = None
        try:
            payload = get_json(
                self.session,
                f"https://store.steampowered.com/api/appdetails"
                f"?appids={app_id}&cc=cn&l=schinese",
            )
            node = (payload or {}).get(app_id) or {}
            if node.get("success"):
                name = ((node.get("data") or {}).get("name") or "").strip() or None
        except Exception:  # noqa: BLE001  查不到就用原名
            name = None
        self._zh_names[app_id] = name
        return name


class FabSource:
    """
    一手源：Epic 的 Fab 素材市场「限时免费」。

    官方 blade 接口（普通客户端会被 Cloudflare 拦，必须带浏览器 UA）：
        https://www.fab.com/i/blades/free_content_blade
    判据只认 Fab 自己标的 `isLimitedFreeContent == true` + `blockContentType == "listings"`，
    **不从价格推断**——blade 也可能换成别的推广位。

    领取写在 App 里：Fab 走 Epic 账号 + Epic 结算 iframe，和 Epic 商品页同样的验证码边界。
    """

    name = "fab_api"
    URL = "https://www.fab.com/i/blades/free_content_blade"
    LISTING = "https://www.fab.com/listings/{uid}"

    def __init__(self, session: requests.Session):
        self.session = session

    def collect(self) -> List[Dict[str, Any]]:
        blade = get_json(self.session, self.URL)
        if not isinstance(blade, dict):
            return []
        if blade.get("isLimitedFreeContent") is not True:
            print("  fab: 当前不是限免推广位，跳过")
            return []
        if blade.get("blockContentType") != "listings":
            print(f"  fab: blade 装的是 {blade.get('blockContentType')!r}，跳过")
            return []

        tiles = blade.get("tiles") or []
        print(f"  fab: 候选 {len(tiles)} 条")
        items: List[Dict[str, Any]] = []
        for tile in tiles:
            listing = (tile or {}).get("listing") or {}
            uid = str(listing.get("uid") or "").strip()
            title = str(listing.get("title") or "").strip()
            if not uid or not title:
                continue

            license_ = (listing.get("licenses") or [{}])[0]
            tier = license_.get("priceTier") or {}
            discount = tier.get("discountSettings") or {}

            items.append(
                make_item(
                    platform="fab",
                    uid=uid,
                    title=title,
                    url=self.LISTING.format(uid=uid),
                    free_type="keep",
                    source=self.name,
                    confidence="high",
                    # 领取要过 Epic 结算 + 人机验证，交给人
                    claim_channel="manual",
                    end_at=_parse_dt(
                        tier.get("discountEndDate") or discount.get("discountEndDate")
                    ),
                    original_price=(
                        f"{tier.get('price')} USD" if tier.get("price") else None
                    ),
                    image=_fab_image(listing),
                )
            )
        return items


def _fab_image(listing: Dict[str, Any]) -> Optional[str]:
    """挑一张够大的缩略图（640 起，优先 960）。"""
    thumbs = listing.get("thumbnails") or []
    images = ((thumbs[0] or {}).get("images") or []) if thumbs else []
    by_width = {int(img.get("width") or 0): img.get("url") for img in images if img.get("url")}
    for width in (960, 640, 320, 1280):
        if width in by_width:
            return by_width[width]
    return next(iter(by_width.values()), None)

class UnitySource:
    """
    一手源：Unity Asset Store 的「Publisher of the Week」（每周一个发行商全场免费）。

    页面是**服务端渲染**的，直接解析即可：https://assetstore.unity.com/publisher-sale
    判据必须三件齐备（照参考实现的思路）：当周优惠码 + 赠品标题 + 「free gift」的包链接。
    只看到"价格 0"不算——这个活动是**靠优惠码**把价格打到 0 的。

    领取不自动化：它的结算走 pay.unity.com，需要完整账单信息 + 优惠码，
    一旦码失效「Pay now」仍然可按，**有付错钱的风险**。所以只给数据 + 优惠码，让人自己下单。
    """

    name = "unity_api"
    URL = "https://assetstore.unity.com/publisher-sale"
    BASE = "https://assetstore.unity.com"

    COUPON_RE = re.compile(r"coupon code\s+([A-Z0-9][A-Z0-9_-]{3,24})", re.I)
    NAME_RE = re.compile(r"PUBLISHER ASSET GIVEAWAY\s+(.+?)\s+Add this week", re.I)
    LINK_RE = re.compile(r"<a[^>]+href=\"([^\"]*?/packages/[^\"]+)\"[^>]*>(.*?)</a>", re.S | re.I)

    def __init__(self, session: requests.Session):
        self.session = session

    def collect(self) -> List[Dict[str, Any]]:
        try:
            resp = self.session.get(self.URL, timeout=30, headers={"Accept-Language": "en-US,en;q=0.9"})
            resp.raise_for_status()
            html = resp.text
        except Exception as exc:  # noqa: BLE001
            print(f"  unity: 页面取不到：{exc}")
            return []

        text = re.sub(r"<script.*?</script>", " ", html, flags=re.S | re.I)
        text = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text)

        coupon_match = self.COUPON_RE.search(text)
        name_match = self.NAME_RE.search(text)
        gift_links = [
            href for href, inner in self.LINK_RE.findall(html)
            if re.search(r"free gift|free asset", re.sub(r"<[^>]+>", " ", inner), re.I)
        ]

        # 三件缺一不可：只有价格看着像 0 不代表能领
        if not (coupon_match and name_match and gift_links):
            print(
                "  unity: 本周没有可识别的赠品"
                f"（码={bool(coupon_match)} 名称={bool(name_match)} 链接={len(gift_links)}）"
            )
            return []

        href = gift_links[0]
        url = href if href.startswith("http") else self.BASE + href
        slug = url.rstrip("/").rsplit("/", 1)[-1]
        package_id = re.search(r"(?:^|-)(\d+)$", slug)

        return [
            make_item(
                platform="unity",
                uid=slug,
                title=name_match.group(1).strip(),
                url=url,
                free_type="keep",
                source=self.name,
                confidence="high",
                claim_channel="manual",
                coupon=coupon_match.group(1).strip(),
                image=self._og_image(url),
            )
        ]

    def _og_image(self, url: str) -> Optional[str]:
        """素材页的 og:image，拿不到就留空（App 有占位）。"""
        try:
            resp = self.session.get(url, timeout=25, headers={"Accept-Language": "en-US,en;q=0.9"})
            match = re.search(
                r'property="og:image"\s+content="([^"]+)"', resp.text, re.I
            ) or re.search(r'content="([^"]+)"\s+property="og:image"', resp.text, re.I)
            return match.group(1) if match else None
        except Exception:  # noqa: BLE001
            return None

class UbisoftSource:
    """
    一手源：Ubisoft 的免费赠品页 https://www.ubisoft.com/en-us/games/free

    页面把数据塞在 `window.__PRELOADED_STATE__` 里。赠品和"试玩"共用一个类型，
    所以过滤必须严格（照参考实现）：
      placement == freeevents、type ∈ {gametrial, giveaway}、有 register.ubisoft.com 链接、
      标题不含 trial/demo/beta/free week/early access、截止时间在未来且不超过 90 天。
    """

    name = "ubisoft_api"
    URL = "https://www.ubisoft.com/en-us/games/free"
    STATE_MARKER = "window.__PRELOADED_STATE__ = "
    FEED_PLACEMENT = "freeevents"
    GIVEAWAY_TYPES = ("gametrial", "giveaway")
    SKIP_TOKENS = ("trial", "demo", "beta", "free week", "early access", "test server", "playtest")
    MAX_WINDOW_DAYS = 90
    CLAIM_HOST = "register.ubisoft.com"

    def __init__(self, session: requests.Session):
        self.session = session

    def collect(self) -> List[Dict[str, Any]]:
        try:
            resp = self.session.get(
                self.URL, timeout=30, headers={"Accept-Language": "en-US,en;q=0.9"}
            )
            resp.raise_for_status()
            html = resp.text
        except Exception as exc:  # noqa: BLE001
            print(f"  ubisoft: 页面取不到：{exc}")
            return []

        state = self._extract_state(html)
        entries = self._news_entries(state)
        if not entries:
            print("  ubisoft: 页面里没有 feed 数据")
            return []

        now = now_utc()
        items: List[Dict[str, Any]] = []
        skipped = 0
        for entry in entries:
            reason = self._reject_reason(entry, now)
            if reason:
                skipped += 1
                continue
            url = self._claim_link(entry)
            slug = self._slug(url)
            items.append(
                make_item(
                    platform="ubisoft",
                    uid=slug or str(entry.get("title")),
                    title=str(entry.get("title") or "Ubisoft giveaway").strip(),
                    url=url,
                    free_type="keep",
                    source=self.name,
                    confidence="high",
                    claim_channel="manual",
                    end_at=_parse_dt(entry.get("expirationDate")),
                )
            )
        print(f"  ubisoft: 候选 {len(entries)} 条，收录 {len(items)} 条，过滤 {skipped} 条")
        return items

    def _extract_state(self, html: str) -> Dict[str, Any]:
        if self.STATE_MARKER not in html:
            return {}
        start = html.index(self.STATE_MARKER) + len(self.STATE_MARKER)
        end = html.find("</script>", start)
        if end == -1:
            return {}
        try:
            return json.loads(html[start:end].rstrip().rstrip(";"))
        except Exception:  # noqa: BLE001
            return {}

    def _news_entries(self, state: Dict[str, Any]) -> List[Dict[str, Any]]:
        blocks = state.get("NewsPersonalization") or {}
        if not isinstance(blocks, dict):
            return []
        seen: Dict[str, Dict[str, Any]] = {}
        for block in blocks.values():
            for entry in ((block or {}).get("data") or {}).get("news") or []:
                if isinstance(entry, dict):
                    seen.setdefault(str(entry.get("newsId") or entry.get("title")), entry)
        return list(seen.values())

    def _claim_link(self, entry: Dict[str, Any]) -> str:
        for link in entry.get("links") or []:
            param = (link or {}).get("param") or ""
            if self.CLAIM_HOST in param:
                return param
        return ""

    def _slug(self, url: str) -> str:
        path = url.split("?")[0].rstrip("/")
        parts = [p for p in path.split("/") if p]
        return parts[-1] if parts else ""

    def _reject_reason(self, entry: Dict[str, Any], now) -> str:
        if entry.get("placement") != self.FEED_PLACEMENT:
            return "placement"
        if str(entry.get("type") or "").strip().lower() not in self.GIVEAWAY_TYPES:
            return "type"
        url = self._claim_link(entry)
        if not url:
            return "no claim link"
        haystack = f"{entry.get('title') or ''} {self._slug(url)}".lower()
        if any(token in haystack for token in self.SKIP_TOKENS):
            return "trial-like name"
        ends = _parse_dt(entry.get("expirationDate"))
        if not ends:
            return "no end date"
        if ends <= now:
            return "ended"
        if (ends - now).days > self.MAX_WINDOW_DAYS:
            return "end date too far"
        starts = _parse_dt(entry.get("publicationDate"))
        if starts and starts > now:
            return "not started"
        return ""


class MicrosoftSource:
    """
    微软商店没有"免费列表"接口，只能**验证**：
    拿 GamerPower 里落在 microsoft.com / xbox.com 的条目，用商店价格接口核对
    `msrp > 0 且 price == 0`（`Included` 是 Game Pass，免费游戏是标价 0，都不算赠品）。

    接口：https://storeedgefd.dsx.mp.microsoft.com/v9.0/products/{12位商品ID}
    """

    name = "microsoft_api"
    API = "https://storeedgefd.dsx.mp.microsoft.com/v9.0/products/{pid}"
    HOSTS = ("microsoft.com", "xbox.com")

    def __init__(self, session: requests.Session):
        self.session = session

    def verify(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """把命中微软域名、且确实"原价>0 现价 0"的条目升级成 platform=microsoft。"""
        out: List[Dict[str, Any]] = []
        for item in items:
            url = item.get("url") or ""
            if not any(h in url for h in self.HOSTS):
                continue
            pid = self._product_id(url)
            if not pid:
                continue
            product = self._product(pid)
            if not product:
                continue
            if not self._free_to_keep(product):
                continue
            item["platform"] = "microsoft"
            item["source"] = self.name
            item["confidence"] = "high"
            item["free_type"] = "keep"
            out.append(item)
            print(f"  microsoft: 确认赠品 {product.get('title') or item.get('title')}")
        return out

    def _product_id(self, url: str) -> str:
        path = url.split("?")[0].split("#")[0]
        for part in reversed(path.strip("/").split("/")):
            # 商店 ID 是 12 位数字+大写字母，例如 9NKX70BBCDRN
            if len(part) == 12 and part.isalnum() and part.upper() == part:
                return part
        return ""

    def _product(self, pid: str) -> Dict[str, Any]:
        try:
            data = get_json(
                self.session,
                self.API.format(pid=pid),
                params={"market": "US", "locale": "en-us", "deviceFamily": "Windows.Xbox"},
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  microsoft: 查价失败 {pid}: {exc}")
            return {}
        body = (data or {}).get("Payload") or {}
        sku = ((body.get("SkusSummary") or [{}])[0]) or {}
        return {
            "title": body.get("Title") or "",
            "price": body.get("Price"),
            "msrp": body.get("MSRP", sku.get("MSRP")),
            "display_price": body.get("DisplayPrice") or "",
        }

    @staticmethod
    def _free_to_keep(product: Dict[str, Any]) -> bool:
        if str(product.get("display_price") or "").strip().lower() == "included":
            return False
        try:
            msrp = float(product.get("msrp"))
            price = float(product.get("price"))
        except (TypeError, ValueError):
            return False
        return msrp > 0 and price == 0

def main() -> int:
    parser = argparse.ArgumentParser(description="喜加一喵采集端")
    parser.add_argument("--out", default="data", help="输出目录")
    parser.add_argument("--dry-run", action="store_true", help="只打印结果，不写文件")
    parser.add_argument("--only", default="", help="只跑某个源：steam/epic/keylol")
    args = parser.parse_args()

    session = requests.Session()
    # CheapShark 明确要求可识别的 UA，否则直接 400
    session.headers.update(
        {"User-Agent": "PlusOneMeow/1.0 (+https://github.com/csfwff/plusone-meow-data)"}
    )

    # 顺序有讲究：Epic 一手源先跑，它给出的标题用来过滤聚合源里的 Epic 条目
    results: List[List[Dict[str, Any]]] = []

    def run(name: str, runner) -> List[Dict[str, Any]]:
        print(f"-> {name}")
        try:
            return runner()
        except Exception as exc:  # noqa: BLE001  单源异常不阻塞整体
            print(f"  ! {name} 整体失败：{exc}", file=sys.stderr)
            return []

    epic_items: List[Dict[str, Any]] = []
    if not args.only or args.only == "steam":
        results.append(run("steam", lambda: SteamSource(session).collect()))
    if not args.only or args.only == "epic":
        epic_items = run("epic", lambda: EpicSource(session).collect())
        results.append(epic_items)
    if not args.only or args.only == "keylol":
        results.append(run("keylol", lambda: KeylolSource(session).collect()))
    if not args.only or args.only == "gamerpower":
        epic_titles = {norm_title(item["title"]) for item in epic_items}
        results.append(
            run(
                "gamerpower",
                lambda: GamerPowerSource(session, epic_titles if epic_items else None).collect(),
            ),
        )

    if not args.only or args.only == "cheapshark":
        results.append(run("cheapshark", lambda: CheapSharkSource(session).collect()))
    if not args.only or args.only == "fab":
        results.append(run("fab", lambda: FabSource(session).collect()))
    if not args.only or args.only == "unity":
        results.append(run("unity", lambda: UnitySource(session).collect()))
    if not args.only or args.only == "ubisoft":
        results.append(run("ubisoft", lambda: UbisoftSource(session).collect()))
    if not args.only or args.only == "microsoft":
        # 微软没有免费列表，只能对已抓到的条目做价格核对
        gp_items = results[-1] if results else []
        results.append(run("microsoft", lambda: MicrosoftSource(session).verify(gp_items)))

    items = mark_expired(merge(*results), now_utc())

    if args.dry_run:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0

    result = write_outputs(args.out, items)
    # 给 Actions 用的输出
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as handle:
            handle.write(f"changed={result['changed']}\n")
            handle.write(f"hash={result['hash']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
