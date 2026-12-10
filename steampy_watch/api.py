"""SteamPY xboot 接口客户端。

接口清单（由站点前端行为核实）：
  * base URL        https://steampy.com/xboot
  * 认证            请求头 accessToken: <token>；失效时 401 或 302 → /xboot/common/needLogin
  * 国区列表        GET  /steamGame/keyHot        {pageNumber,pageSize,sort,order,...}
  * 国区按名搜      GET  /steamGame/keyByName     {...,gameName,gameUrl}
  * 国区按 appid    GET  /steamGame/searchByAppId / /steamGame/keyByAppId
  * 国区游戏详情    GET  /steamGame/getOne        {gameId}
  * 国区在售 CDKey  GET  /steamKeySale/listSale   {pageNumber,pageSize,sort:"keyPrice",order:"asc",gameId}
  * 响应信封        {success, code, result:{content:[...], totalElements, totalPages}}

appid 类接口的**参数名**无法在无登录态下验证，因此这里做参数名自动探测，
首次成功后把可用参数名记进 data/api_profile.json，后续直接复用。
"""

from __future__ import annotations

import json
import logging
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import requests

log = logging.getLogger(__name__)

BASE_URL = "https://steampy.com/xboot"
HOME = "https://steampy.com"

# 网络层失败的重试策略。站点偶发 read timeout，单次失败不该让整个游戏跳过一轮。
# 只重试超时/连接中断/5xx；认证失效和业务错误不重试（重试无意义，只拖慢一轮）。
NET_RETRIES = 3
RETRY_BACKOFF = 1.5  # 秒，第 n 次重试前等 n * RETRY_BACKOFF

# appid 参数名的候选写法，按可能性排序（实测站点用 appId）
APPID_PARAM_CANDIDATES = ("appId", "appid", "appidList", "steamAppId", "gameAppid")

# 到手价字段。keyTxAmt 是页面「平台最低价」用的字段（含手续费），实测可靠。
# 注意：列表接口的 keyPrice 常是 0.1 / 0.3 这类占位起价，绝不能单独用来判定到价，
# 因此不放进这个列表；keyPrice 只在 listSale 明细里配合 handCost 使用。
PRICE_KEYS = ("keyTxAmt",)
STOCK_KEYS = ("stock",)
NAME_KEYS = ("gameNameCn", "gameName", "name")

# 实体 id 是 9e21 量级的超长数字串，超出 int64，必须全程按字符串处理
GAME_ID_KEY = "id"

# 版本标识。站点没有专门的「豪华版」布尔字段，只能靠 basicFlag + 原价推断：
#   * basicFlag == "1"                     → standard（本体）
#   * basicFlag == "0" 且原价高于本体原价  → deluxe（豪华版/终极版等加价版）
#   * basicFlag == "0" 且原价等于本体原价  → other（预购奖励版等，内容不同但不加价）
EDITION_STANDARD = "standard"
EDITION_DELUXE = "deluxe"
EDITION_OTHER = "other"
EDITIONS = (EDITION_STANDARD, EDITION_DELUXE, EDITION_OTHER)

EDITION_LABELS = {
    EDITION_STANDARD: "本体",
    EDITION_DELUXE: "豪华版",
    EDITION_OTHER: "其他版本",
}

# 名称里的版本关键词，仅在 basicFlag 缺失时作为兜底判断
_DELUXE_WORDS = (
    "豪华", "终极", "完整", "年度", "珍藏", "高级",
    "deluxe", "ultimate", "complete", "goty", "premium",
)


class AuthError(Exception):
    """accessToken 失效或未登录。"""


class ApiError(Exception):
    """接口返回异常。"""


@dataclass
class Quote:
    """某个游戏在某一刻的报价。"""

    appid: int
    game_id: Optional[str]          # 站点实体 id，超长数字串，按字符串保存
    name: str
    price: Optional[float]          # 到手价（含手续费），取不到则为 None
    stock: Optional[int]            # 可购库存
    raw: dict
    edition: str = EDITION_STANDARD  # standard / deluxe / other
    steam_low: Optional[float] = None   # Steam 商店史低（hisPrice），非 CDKey 市场价
    store_price: Optional[float] = None  # Steam 商店当前国区价（oriPrice）

    @property
    def ok(self) -> bool:
        return self.price is not None and (self.stock is None or self.stock > 0)

    @property
    def edition_label(self) -> str:
        return EDITION_LABELS.get(self.edition, self.edition)

    @property
    def detail_url(self) -> str:
        if not self.game_id:
            return f"{HOME}/cdKey/cdKey"
        return f"{HOME}/cdkDetail?name=cn&gameId={self.game_id}"


def _first_number(obj: dict, keys: tuple[str, ...]) -> Optional[float]:
    for k in keys:
        if k in obj and obj[k] not in (None, "", "-"):
            try:
                v = float(obj[k])
            except (TypeError, ValueError):
                continue
            if v > 0:  # 0 与负值视为无效报价
                return v
    return None


def _first_int(obj: dict, keys: tuple[str, ...]) -> Optional[int]:
    v = _first_number(obj, keys)
    return int(v) if v is not None else None


def _first_str(obj: dict, keys: tuple[str, ...]) -> str:
    for k in keys:
        v = obj.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _id_str(obj: dict) -> Optional[str]:
    """站点实体 id 是 9e21 量级，超出 int64，必须按字符串保存。"""
    v = obj.get(GAME_ID_KEY)
    if v is None or v == "":
        return None
    return str(v)


def _is_base_game(obj: dict) -> bool:
    """basicFlag == "1" 表示游戏本体/标准版，"0" 表示豪华版、预购奖励版等衍生版本。"""
    return str(obj.get("basicFlag", "")) == "1"


def _looks_deluxe(name: str) -> bool:
    """名称里是否含豪华版类关键词，仅在没有 basicFlag 时兜底用。"""
    low = name.lower()
    return any(w in low for w in _DELUXE_WORDS)


def classify_editions(items: list) -> list[tuple[str, dict]]:
    """给同一 appid 下的每个商品打上版本标签，返回 [(edition, item), ...]。

    判定优先级：
      1. basicFlag == "1"                  → standard
      2. basicFlag == "0" 且原价高于本体   → deluxe
      3. basicFlag == "0" 且原价等于本体   → other（预购奖励版等）
      4. 整批都没有 basicFlag 标记时，退回名称关键词判断

    第 4 条只是兜底：正常情况下 basicFlag 一定存在，这一层是为了防止
    站点某天不再返回该字段时把所有版本都判成 other。
    """
    dicts = [x for x in items if isinstance(x, dict)]
    if not dicts:
        return []

    base_price: Optional[float] = None
    has_flag = False
    for it in dicts:
        if _is_base_game(it):
            has_flag = True
            p = _first_number(it, ("oriPrice",))
            if p is not None:
                base_price = p
                break
    if not has_flag and any("basicFlag" in it for it in dicts):
        has_flag = True

    if not has_flag:
        # 没有 basicFlag 可用：靠名称关键词 + 原价最低者当本体
        prices = [_first_number(it, ("oriPrice",)) for it in dicts]
        valid = [p for p in prices if p is not None]
        cheapest = min(valid) if valid else None
        tagged: list[tuple[str, dict]] = []
        for it in dicts:
            name = _first_str(it, NAME_KEYS)
            ori = _first_number(it, ("oriPrice",))
            if _looks_deluxe(name):
                tagged.append((EDITION_DELUXE, it))
            elif cheapest is not None and ori is not None and abs(ori - cheapest) < 1e-9:
                tagged.append((EDITION_STANDARD, it))
            else:
                tagged.append((EDITION_OTHER, it))
        return tagged

    tagged = []
    for it in dicts:
        if _is_base_game(it):
            tagged.append((EDITION_STANDARD, it))
            continue
        ori = _first_number(it, ("oriPrice",))
        if base_price is not None and ori is not None and ori > base_price + 1e-9:
            tagged.append((EDITION_DELUXE, it))
        elif _looks_deluxe(_first_str(it, NAME_KEYS)):
            tagged.append((EDITION_DELUXE, it))
        else:
            tagged.append((EDITION_OTHER, it))
    return tagged


def _pick_edition(items: list, edition: str) -> Optional[dict]:
    """从同一 appid 的多个商品里挑出指定版本，多个同类时取价格最低的。"""
    tagged = classify_editions(items)
    matched = [it for tag, it in tagged if tag == edition]
    if not matched:
        return None
    with_price = [it for it in matched if _first_number(it, PRICE_KEYS) is not None]
    if with_price:
        return min(with_price, key=lambda x: _first_number(x, PRICE_KEYS))
    return matched[0]


class Client:
    def __init__(
        self,
        access_token: str,
        timeout: int = 15,
        jitter_ms: tuple[int, int] = (300, 800),
        profile_path: Optional[Path] = None,
    ) -> None:
        self._token = access_token.strip()
        self._timeout = timeout
        self._jitter = jitter_ms
        self._profile_path = profile_path
        self._appid_param = self._load_profile()
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                    " (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Referer": "https://nspy.cn/",
                "Origin": "https://steampy.com",
                "Accept": "application/json, text/plain, */*",
            }
        )
        self.session.cookies.set("accessToken", self._token, domain="steampy.com")

    # ---- profile（记录探测到的参数名） ----

    def _load_profile(self) -> Optional[str]:
        if not self._profile_path or not self._profile_path.is_file():
            return None
        try:
            data = json.loads(self._profile_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        name = data.get("appid_param")
        return name if name in APPID_PARAM_CANDIDATES else None

    def _save_profile(self, appid_param: str) -> None:
        self._appid_param = appid_param
        if not self._profile_path:
            return
        try:
            self._profile_path.parent.mkdir(parents=True, exist_ok=True)
            self._profile_path.write_text(
                json.dumps({"appid_param": appid_param}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    # ---- 底层请求 ----

    def _sleep(self) -> None:
        lo, hi = self._jitter
        if hi > 0:
            time.sleep(random.uniform(lo, hi) / 1000.0)

    def _get(self, path: str, params: dict) -> Any:
        """发 GET 请求，网络层错误自动重试。

        超时和连接中断是常态（实测站点偶发 read timeout），单次失败不该
        让整个游戏跳过一轮。这里只重试网络层异常；认证失效、业务错误
        不重试——重试也没用，只会拖慢一轮的耗时。
        """
        last_exc: Optional[Exception] = None
        for attempt in range(1, NET_RETRIES + 1):
            try:
                return self._get_once(path, params)
            except AuthError:
                raise
            except ApiError as exc:
                last_exc = exc
                # 只有网络层失败才重试，业务错误直接抛
                if not getattr(exc, "retryable", False):
                    raise
                if attempt < NET_RETRIES:
                    backoff = RETRY_BACKOFF * attempt
                    log.debug(
                        "%s 第 %d/%d 次失败（%s），%.1fs 后重试",
                        path,
                        attempt,
                        NET_RETRIES,
                        exc,
                        backoff,
                    )
                    time.sleep(backoff)
        assert last_exc is not None
        raise last_exc

    def _get_once(self, path: str, params: dict) -> Any:
        self._sleep()
        url = f"{BASE_URL}{path}"
        headers = {"accessToken": self._token, "APP_TOKEN": ""}
        try:
            resp = self.session.get(url, params=params, headers=headers, timeout=self._timeout)
        except (requests.Timeout, requests.ConnectionError) as exc:
            err = ApiError(f"请求 {path} 失败：{exc}")
            err.retryable = True  # type: ignore[attr-defined]
            raise err from exc
        except requests.RequestException as exc:
            raise ApiError(f"请求 {path} 失败：{exc}") from exc

        if resp.status_code in (301, 302):
            location = resp.headers.get("Location", "")
            if "needLogin" in location or "login" in location.lower():
                raise AuthError("accessToken 已失效（接口要求重新登录）")
            raise ApiError(f"{path} 被重定向到 {location}")

        if resp.status_code == 401:
            raise AuthError("accessToken 已失效（HTTP 401）")

        if resp.status_code >= 500:
            err = ApiError(f"{path} 返回 HTTP {resp.status_code}（服务端错误）")
            err.retryable = True  # type: ignore[attr-defined]
            raise err

        if resp.status_code != 200:
            raise ApiError(f"{path} 返回 HTTP {resp.status_code}")

        text = resp.text.strip()
        if not text.startswith("{"):
            # SPA 首页 HTML：说明被路由拦截，等价于未登录
            if "<html" in text[:200].lower():
                raise AuthError(f"{path} 返回页面而非 JSON，可能未登录或接口已变更")
            raise ApiError(f"{path} 返回非 JSON 内容")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise ApiError(f"{path} 返回的 JSON 无法解析") from exc

        if not isinstance(payload, dict):
            raise ApiError(f"{path} 返回结构异常")

        code = payload.get("code")
        if code == 401:
            raise AuthError(f"accessToken 已失效（code 401）：{payload.get('message') or ''}")
        if payload.get("success") is False:
            raise ApiError(f"{path} 业务失败：{payload.get('message') or payload.get('code')}")
        if code is not None and code not in (200, 0, "200", "0"):
            raise ApiError(f"{path} 返回 code={code}：{payload.get('message') or ''}")

        return payload.get("result", payload)

    # ---- 高层接口 ----

    def search_by_appid(self, appid: int, edition: str = EDITION_STANDARD) -> Optional[dict]:
        """按 appid 找指定版本的商品。返回单个游戏 dict 或 None。"""
        candidates = [self._appid_param] if self._appid_param else []
        candidates += [p for p in APPID_PARAM_CANDIDATES if p not in candidates]

        for param in candidates:
            for path in ("/steamGame/searchByAppId", "/steamGame/keyByAppId"):
                try:
                    result = self._get(path, {param: appid})
                except AuthError:
                    raise
                except ApiError:
                    continue
                game = self._pick_game(result, edition)
                if game is not None:
                    self._save_profile(param)
                    return game
        return None

    def _pick_game(self, result: Any, edition: str = EDITION_STANDARD) -> Optional[dict]:
        """从各种可能的响应形态里挑出指定版本的商品。"""
        if isinstance(result, dict):
            content = result.get("content")
            if isinstance(content, list):
                return _pick_edition(content, edition)
            if GAME_ID_KEY in result or "gameName" in result:
                return result
            return None
        if isinstance(result, list):
            return _pick_edition(result, edition)
        return None

    def search_by_name(self, name: str, edition: str = EDITION_STANDARD) -> Optional[dict]:
        result = self._get(
            "/steamGame/keyByName",
            {
                "pageNumber": 1,
                "pageSize": 10,
                "sort": "keyTx",
                "order": "asc",
                "startDate": "",
                "endDate": "",
                "gameName": name,
                "gameUrl": "",
            },
        )
        return self._pick_game(result, edition)

    def game_detail(self, game_id: str) -> Optional[dict]:
        result = self._get("/steamGame/getOne", {"gameId": game_id})
        return result if isinstance(result, dict) else None

    def listings(self, game_id: str, page_size: int = 50) -> list[dict]:
        """在售 CDKey 明细，按挂牌价升序。"""
        result = self._get(
            "/steamKeySale/listSale",
            {
                "pageNumber": 1,
                "pageSize": page_size,
                "sort": "keyPrice",
                "order": "asc",
                "startDate": "",
                "endDate": "",
                "gameId": game_id,
            },
        )
        rows = result.get("content") if isinstance(result, dict) else None
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    # ---- 对外主入口 ----

    def quote(self, appid: int, fallback_name: str = "", edition: str = EDITION_STANDARD) -> Quote:
        """取某游戏指定版本的当前报价。

        价格来源的优先级（顺序很重要）：
          1. listSale 明细里的最低 keyPrice —— 下单页 `lastAmount = data.keyPrice`，
             这就是用户实际支付的金额，也是页面上看到的价格，最实时。
          2. searchByAppId 的 keyTxAmt —— 站点缓存的聚合值，会滞后
             （实测某游戏缓存 ¥53.0，实际已有 ¥52.9 的挂单）。

        绝不能用 searchByAppId 的 keyPrice —— 那是 0.1/0.3 这类占位起价。
        """
        game = self.search_by_appid(appid, edition)
        if game is None and fallback_name:
            game = self.search_by_name(fallback_name, edition)
        if game is None:
            return Quote(
                appid=appid,
                game_id=None,
                name=fallback_name,
                price=None,
                stock=None,
                raw={},
                edition=edition,
            )

        game_id = _id_str(game)
        name = _first_str(game, NAME_KEYS) or fallback_name

        price: Optional[float] = None
        stock: Optional[int] = None

        if game_id:
            rows = self.listings(game_id)
            price, stock = self._best_from_listings(rows)

        if price is None:
            # 明细拿不到时才退回缓存值；此时库存未知
            price = _first_number(game, PRICE_KEYS)

        return Quote(
            appid=appid,
            game_id=game_id,
            name=name,
            price=price,
            stock=stock,
            raw=game,
            edition=edition,
            steam_low=_first_number(game, ("hisPrice",)),
            store_price=_first_number(game, ("oriPrice",)),
        )

    @staticmethod
    def _best_from_listings(rows: list[dict]) -> tuple[Optional[float], Optional[int]]:
        """从在售明细里取最低挂牌价，以及该价位可买的份数。"""
        priced: list[tuple[float, int]] = []
        for row in rows:
            listed = _first_number(row, ("keyPrice",))
            if listed is None:
                continue
            qty = _first_int(row, STOCK_KEYS)
            if qty is None or qty <= 0:
                continue
            priced.append((listed, qty))
        if not priced:
            return None, None
        best = min(p for p, _ in priced)
        # 同价位的多份挂单合计，就是「按这个价能买几份」
        at_best = sum(q for p, q in priced if abs(p - best) < 1e-9)
        return best, at_best

    def dump(self, appid: int, fallback_name: str = "") -> dict:
        """标定用：把各接口的原始返回都抓下来。"""
        out: dict[str, Any] = {"appid": appid, "base_url": BASE_URL, "calls": {}}
        candidates = [self._appid_param] if self._appid_param else []
        candidates += [p for p in APPID_PARAM_CANDIDATES if p not in candidates]

        for param in candidates:
            for path in ("/steamGame/searchByAppId", "/steamGame/keyByAppId"):
                key = f"GET {path}?{param}={appid}"
                try:
                    out["calls"][key] = self._get(path, {param: appid})
                except (AuthError, ApiError) as exc:
                    out["calls"][key] = f"<{type(exc).__name__}: {exc}>"

        if fallback_name:
            key = f"GET /steamGame/keyByName?gameName={fallback_name}"
            try:
                out["calls"][key] = self._get(
                    "/steamGame/keyByName",
                    {
                        "pageNumber": 1,
                        "pageSize": 10,
                        "sort": "keyTx",
                        "order": "asc",
                        "startDate": "",
                        "endDate": "",
                        "gameName": fallback_name,
                        "gameUrl": "",
                    },
                )
            except (AuthError, ApiError) as exc:
                out["calls"][key] = f"<{type(exc).__name__}: {exc}>"

        key = "GET /steamGame/keyHot?pageNumber=1&pageSize=10"
        try:
            out["calls"][key] = self._get(
                "/steamGame/keyHot",
                {
                    "pageNumber": 1,
                    "pageSize": 10,
                    "sort": "keyTx",
                    "order": "asc",
                    "startDate": "",
                    "endDate": "",
                },
            )
        except (AuthError, ApiError) as exc:
            out["calls"][key] = f"<{type(exc).__name__}: {exc}>"

        # 对目标游戏本身抓 getOne 与 listSale：这才是真正要监控的实体
        target = self.search_by_appid(appid)
        out["picked_game"] = target
        game_id = _id_str(target) if target else None
        if game_id:
            for path, params in (
                ("/steamGame/getOne", {"gameId": game_id}),
                (
                    "/steamKeySale/listSale",
                    {
                        "pageNumber": 1,
                        "pageSize": 20,
                        "sort": "keyPrice",
                        "order": "asc",
                        "startDate": "",
                        "endDate": "",
                        "gameId": game_id,
                    },
                ),
            ):
                k = f"GET {path} ({game_id})"
                try:
                    out["calls"][k] = self._get(path, params)
                except (AuthError, ApiError) as exc:
                    out["calls"][k] = f"<{type(exc).__name__}: {exc}>"
        out["detected_appid_param"] = self._appid_param
        return out


_TOKEN_RE = re.compile(r"(accessToken[\"']?\s*[:=]\s*[\"']?)([^\s\"',;]+)")


def scrub(text: str) -> str:
    """把日志里的 token 抹掉。"""
    return _TOKEN_RE.sub(r"\1<token>", text)
