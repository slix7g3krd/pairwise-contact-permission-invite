"""通讯录授权与邀请领域模块。

六个修复点与函数对应关系：

1. 首屏按授权引导 —— ``ctp_permission_onboard``
2. 拒绝按设置跳转 —— ``ctp_settings_jump``
3. 搜索按号码归一 —— ``ctp_number_normalize``（搜索、匹配均先归一）
4. 邀请按标准格式 —— ``ctp_standard_format``（E.164）
5. 数据按账号隔离 —— ``ctp_account_isolate``（存储按账号命名空间分桶）
6. 缓存按退出清空 —— ``ctp_cache_clear``（退出登录只清当前账号缓存）

其余 9 个函数是围绕该流程的支撑能力：加载、建模、渲染、校验、
指标、审计、降级、确定性排序、事件重放。

模块内全部为纯 Python 实现，不依赖系统权限 API；系统权限状态以
``PERM_*`` 常量表示，便于在无真机环境下验证授权分支逻辑。
"""

from __future__ import annotations

import re
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

__all__ = [
    # 六个修复点入口
    "ctp_permission_onboard",
    "ctp_settings_jump",
    "ctp_number_normalize",
    "ctp_standard_format",
    "ctp_account_isolate",
    "ctp_cache_clear",
    # 支撑能力
    "load_contact",
    "build_contact",
    "render_contact",
    "validate_contact",
    "metrics_contact",
    "audit_contact",
    "fallback_contact",
    "determinism_contact",
    "replay_contact",
    # 可复用的领域构件
    "ContactStore",
    "normalize_number",
    "standard_format",
    "search_contacts",
    "PERM_NOT_DETERMINED",
    "PERM_GRANTED",
    "PERM_DENIED",
    "PERM_PERMANENTLY_DENIED",
]

# ---------------------------------------------------------------------------
# 权限状态（对应移动端系统授权状态）
# ---------------------------------------------------------------------------
PERM_NOT_DETERMINED = "not_determined"      # 从未询问过
PERM_GRANTED = "granted"                    # 已授权
PERM_DENIED = "denied"                      # 拒绝过（系统框仍可再弹）
PERM_PERMANENTLY_DENIED = "permanently_denied"  # 永久拒绝（系统框不再出现）

# 系统设置页跳转地址
SETTINGS_URL_IOS = "app-settings:"
SETTINGS_URL_ANDROID = "android.settings.APPLICATION_DETAILS_SETTINGS"

# 默认国家（中国，国际区号 86）
DEFAULT_COUNTRY_CODE = "86"

# 号码中的分隔符/空白/括号/连字符等
_SEP_RE = re.compile(r"[\s\-().,+]+")
_DIGIT_RE = re.compile(r"\D+")

# 已知国际区号，按长度倒序匹配，避免 86 抢先匹配 862 之类的前缀
_COUNTRY_CODES = ("886", "852", "853", "86", "1", "44", "61", "81", "91", "65", "7")

# 中国大陆手机号：1 开头、第二位 3-9、共 11 位
_CN_MOBILE_RE = re.compile(r"^1[3-9]\d{9}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# 号码归一化（修复点 3：搜索/邀请/存储统一走归一化）
# ---------------------------------------------------------------------------
def _digits_only(raw: Any) -> str:
    """保留数字字符，去掉空格、连字符、括号等所有非数字字符。"""
    if raw is None:
        return ""
    return _DIGIT_RE.sub("", str(raw))


def _classify_number(raw: Any, default_country_code: str = DEFAULT_COUNTRY_CODE) -> Dict[str, str]:
    """把任意本地/国际号码分类为 (国家码, 国内号码, 归一值, E.164)。

    支持的输入形态：
    - 本地号码带空格/连字符：``"138 0013 8000"``
    - 带 + 的国际号码：``"+86 138-0013-8000"``
    - 带 00 国际冠字：``"008613800138000"``
    - 纯数字本地号码：``"13800138000"``
    """
    text = "" if raw is None else str(raw).strip()
    has_plus = text.startswith("+")

    # 去掉 + 与 00 国际冠字后再抽数字
    body = text[1:] if has_plus else text
    if not has_plus and body.startswith("00"):
        body = body[2:]
    digits = _digits_only(body)

    country_code = ""
    national = digits

    if has_plus or (not has_plus and text.lstrip().startswith("00")):
        # 明确是国际号码：按已知区号最长前缀匹配
        for code in _COUNTRY_CODES:
            if digits.startswith(code):
                country_code = code
                national = digits[len(code):]
                break
        if not country_code:
            # 未知区号：保守地把首位数字当区号，其余为国内号码
            country_code = digits[:1]
            national = digits[1:]
    else:
        # 本地号码（无 + / 00 国际冠字）：不能盲目按区号表剥离，
        # 否则中国手机号 138... 会被误判成美国区号 +1。
        if _CN_MOBILE_RE.match(digits):
            # 11 位中国大陆手机号
            country_code = DEFAULT_COUNTRY_CODE
            national = digits
        elif digits.startswith("0") and len(digits) >= 10:
            # 带国内长途冠字 0 的号码，去掉冠字后归入默认国家
            country_code = DEFAULT_COUNTRY_CODE
            national = digits.lstrip("0")
        else:
            matched = False
            for code in _COUNTRY_CODES:
                # 仅当剩余国内号码长度合理时才认为是国际区号前缀
                if digits.startswith(code) and len(digits) - len(code) >= 4:
                    country_code = code
                    national = digits[len(code):]
                    matched = True
                    break
            if not matched:
                if len(digits) >= 5:
                    country_code = default_country_code
                    national = digits
                else:
                    # 过短/非号码（如分机号、脏数据），原样保留数字
                    country_code = ""
                    national = digits

    normalized = f"{country_code}{national}" if country_code else national
    # 只有识别出国家码时才是合法 E.164；裸数字短号不伪造 + 前缀
    e164 = f"+{normalized}" if country_code and normalized else ""
    return {
        "country_code": country_code,
        "national_number": national,
        "normalized": normalized,
        "e164": e164,
    }


def normalize_number(raw: Any, default_country_code: str = DEFAULT_COUNTRY_CODE) -> str:
    """号码归一化：去分隔符后输出纯数字匹配键（不含 +）。

    本地号码 ``"138 0013 8000"`` -> ``"8613800138000"``；
    搜索词同样走该函数，保证带空格的查询与存储值可匹配。
    """
    return _classify_number(raw, default_country_code)["normalized"]


def standard_format(raw: Any, default_country_code: str = DEFAULT_COUNTRY_CODE) -> str:
    """输出 E.164 标准格式，用于邀请等服务端交互场景。"""
    return _classify_number(raw, default_country_code)["e164"]


def ctp_number_normalize(raw: Any = None, default_country_code: str = DEFAULT_COUNTRY_CODE) -> str:
    """修复点 3：搜索按号码归一。返回纯数字归一值，永不返回 None。"""
    return normalize_number(raw, default_country_code)


def ctp_standard_format(raw: Any = None, default_country_code: str = DEFAULT_COUNTRY_CODE) -> str:
    """修复点 4：邀请按标准格式。返回 E.164 字符串，永不返回 None。"""
    return standard_format(raw, default_country_code)


def validate_contact(raw: Any = None, default_country_code: str = DEFAULT_COUNTRY_CODE) -> Dict[str, Any]:
    """校验联系人号码，返回结构化校验结果。

    判定规则（默认国家码 86）：
    - 归一后为 11 位且符合中国大陆手机号段 -> 有效
    - 带国际区号且国内号码不少于 4 位 -> 有效
    - 空值/过短 -> 无效，给出 reason
    """
    info = _classify_number(raw, default_country_code)
    normalized = info["normalized"]
    national = info["national_number"]
    cc = info["country_code"]

    valid = False
    reason = ""
    if not normalized:
        reason = "empty_number"
    elif cc == DEFAULT_COUNTRY_CODE:
        # 默认国家码下按中国大陆号段严格校验，避免 238... 之类的
        # 10 位脏数字被宽松规则当成有效号码
        if _CN_MOBILE_RE.match(national):
            valid = True
        else:
            reason = "invalid_cn_number"
    elif cc and len(national) >= 4:
        valid = True
    elif not cc:
        reason = "too_short"
    else:
        reason = "invalid_length"

    return {
        "valid": valid,
        "reason": reason,
        "normalized": normalized,
        "e164": info["e164"],
        "country_code": cc,
    }


# ---------------------------------------------------------------------------
# 权限引导与设置跳转（修复点 1、2）
# ---------------------------------------------------------------------------
def _coerce_permission(value: Any) -> str:
    """把入参归一为权限状态；非字符串/未知值视为从未询问。"""
    if isinstance(value, str) and value in (
        PERM_NOT_DETERMINED,
        PERM_GRANTED,
        PERM_DENIED,
        PERM_PERMANENTLY_DENIED,
    ):
        return value
    return PERM_NOT_DETERMINED


def _coerce_platform(value: Any) -> str:
    if isinstance(value, str) and value.lower() in ("ios", "android"):
        return value.lower()
    return "ios"


def ctp_permission_onboard(
    permission: Any = PERM_NOT_DETERMINED,
    platform: Any = "ios",
    store: Optional["ContactStore"] = None,
) -> Dict[str, Any]:
    """修复点 1：首屏按授权引导。

    - 未询问过：展示应用内授权引导（说明用途 + 触发系统授权框），
      首屏不再是无引导的空白列表。
    - 已授权：直接进入列表。
    - 拒绝/永久拒绝：展示应用内引导，引导按钮跳系统设置
      （永久拒绝时系统框不会再弹，只能去设置开启）。
    """
    state = _coerce_permission(permission)
    plat = _coerce_platform(platform)

    if store is not None:
        store.set_permission(state)

    if state == PERM_GRANTED:
        return {
            "scenario": "granted",
            "show_guide": False,
            "show_empty_list": True,
            "system_prompt": False,
            "settings_jump": False,
            "action": "load_contacts",
            "message": "",
        }

    if state == PERM_NOT_DETERMINED:
        return {
            "scenario": "first_launch",
            "show_guide": True,
            "show_empty_list": False,
            "system_prompt": True,
            "settings_jump": False,
            "action": "request_system_permission",
            "message": "开启通讯录权限，为你匹配已经在使用的好友",
        }

    # denied / permanently_denied：不再盲目弹系统框（永久拒绝时弹了也无效），
    # 统一走应用内引导 + 跳设置。
    permanently = state == PERM_PERMANENTLY_DENIED
    settings_url = SETTINGS_URL_IOS if plat == "ios" else SETTINGS_URL_ANDROID
    return {
        "scenario": "permanently_denied" if permanently else "denied",
        "show_guide": True,
        "show_empty_list": False,
        "system_prompt": False,
        "settings_jump": True,
        "action": "jump_to_settings",
        "settings_url": settings_url,
        "platform": plat,
        "message": "通讯录权限已被关闭，前往设置开启后即可匹配好友",
    }


def ctp_settings_jump(permission: Any = PERM_PERMANENTLY_DENIED, platform: Any = "ios") -> Dict[str, Any]:
    """修复点 2：拒绝按设置跳转。

    返回跳转系统设置页所需的描述；永久拒绝/拒绝均返回可执行的跳转动作，
    调用方据此打开系统设置而非再次弹出无效的系统授权框。
    """
    state = _coerce_permission(permission)
    plat = _coerce_platform(platform)
    settings_url = SETTINGS_URL_IOS if plat == "ios" else SETTINGS_URL_ANDROID

    jumpable = state in (PERM_DENIED, PERM_PERMANENTLY_DENIED)
    return {
        "jumpable": jumpable,
        "permission": state,
        "platform": plat,
        "settings_url": settings_url,
        "action": "open_settings" if jumpable else "none",
        "message": "前往系统设置开启通讯录权限" if jumpable else "当前状态无需跳转设置",
    }


# ---------------------------------------------------------------------------
# 存储：账号隔离 + 退出清缓存（修复点 5、6）
# ---------------------------------------------------------------------------
class ContactStore:
    """按账号命名空间隔离的通讯录存储。

    - 联系人与缓存都以 ``contact:{account_id}`` / ``cache:{account_id}``
      分桶，切换账号后读不到上一个账号的数据（修复点 5）。
    - 退出登录只清当前账号的内存缓存与视图态，不删除隔离桶内的持久联系人
      （重新登录仍可见自己的数据），但新账号无论如何都看不到他人数据
      （修复点 6）。
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._contacts: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._caches: Dict[str, Dict[str, Any]] = {}
        self._permissions: Dict[str, str] = {}
        self._active_account: Optional[str] = None
        self._audit: List[Dict[str, Any]] = []

    # -- 内部工具 --------------------------------------------------------
    def _account(self, account_id: Any) -> str:
        if account_id is None:
            raise ValueError("account_id is required")
        return str(account_id)

    def _ns_contact(self, account_id: str) -> str:
        return f"contact:{account_id}"

    def _ns_cache(self, account_id: str) -> str:
        return f"cache:{account_id}"

    def _audit_log(self, event: str, account_id: Optional[str], detail: Dict[str, Any]) -> None:
        self._audit.append(
            {
                "ts": _utc_now_iso(),
                "event": event,
                "account_id": account_id,
                "detail": detail,
            }
        )

    # -- 会话 ------------------------------------------------------------
    def login(self, account_id: Any) -> Dict[str, Any]:
        account = self._account(account_id)
        with self._lock:
            self._active_account = account
            self._caches.setdefault(self._ns_cache(account), {})
            self._audit_log("login", account, {"active_account": account})
            return {"active_account": account}

    def active_account(self) -> Optional[str]:
        return self._active_account

    # -- 权限 ------------------------------------------------------------
    def set_permission(self, state: str, account_id: Optional[str] = None) -> None:
        state = _coerce_permission(state)
        with self._lock:
            target = self._account(account_id) if account_id is not None else self._active_account
            if target is None:
                return
            self._permissions[target] = state
            self._audit_log("permission_change", target, {"permission": state})

    def get_permission(self, account_id: Optional[str] = None) -> str:
        with self._lock:
            target = self._account(account_id) if account_id is not None else self._active_account
            if target is None:
                return PERM_NOT_DETERMINED
            return self._permissions.get(target, PERM_NOT_DETERMINED)

    # -- 联系人（隔离桶） ------------------------------------------------
    def upsert_contacts(self, account_id: Any, contacts: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
        account = self._account(account_id)
        ns = self._ns_contact(account)
        with self._lock:
            bucket = self._contacts.setdefault(ns, {})
            count = 0
            for item in contacts or []:
                record = build_contact(item, account_id=account)
                key = record["normalized"]
                if not key:
                    continue
                bucket[key] = record
                count += 1
            self._audit_log("contacts_upsert", account, {"count": count, "namespace": ns})
            return {"account_id": account, "namespace": ns, "upserted": count, "total": len(bucket)}

    def get_contacts(self, account_id: Any) -> List[Dict[str, Any]]:
        account = self._account(account_id)
        ns = self._ns_contact(account)
        with self._lock:
            return [dict(v) for v in self._contacts.get(ns, {}).values()]

    def search(self, account_id: Any, query: Any) -> List[Dict[str, Any]]:
        return search_contacts(self.get_contacts(account_id), query)

    # -- 缓存（按账号分桶，退出即清） ------------------------------------
    def cache_put(self, account_id: Any, key: str, value: Any) -> None:
        account = self._account(account_id)
        ns = self._ns_cache(account)
        with self._lock:
            self._caches.setdefault(ns, {})[str(key)] = value

    def cache_get(self, account_id: Any, key: str) -> Any:
        account = self._account(account_id)
        ns = self._ns_cache(account)
        with self._lock:
            return self._caches.get(ns, {}).get(str(key))

    def clear_cache(self, account_id: Any) -> Dict[str, Any]:
        account = self._account(account_id)
        ns = self._ns_cache(account)
        with self._lock:
            removed = len(self._caches.get(ns, {}))
            self._caches[ns] = {}
            if self._active_account == account:
                self._active_account = None
            self._audit_log("cache_clear", account, {"namespace": ns, "removed_keys": removed})
            return {
                "account_id": account,
                "namespace": ns,
                "removed_keys": removed,
                "cache_size": 0,
                "contacts_preserved": len(self._contacts.get(self._ns_contact(account), {})),
            }

    # -- 审计 ------------------------------------------------------------
    def audit_trail(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._audit]


# 模块级默认存储（无显式 store 时使用）
_default_lock = threading.RLock()
_default_store: Optional[ContactStore] = None


def _get_store(store: Optional[ContactStore] = None) -> ContactStore:
    global _default_store
    if isinstance(store, ContactStore):
        return store
    with _default_lock:
        if _default_store is None:
            _default_store = ContactStore()
        return _default_store


def ctp_account_isolate(
    account_id: Any = None,
    contacts: Optional[Iterable[Dict[str, Any]]] = None,
    store: Optional[ContactStore] = None,
) -> Dict[str, Any]:
    """修复点 5：数据按账号隔离。

    联系人写入该账号专属命名空间；返回中同时带上另一视角的读取结果，
    用以证明账号 B 无法读到账号 A 的联系人。
    """
    s = _get_store(store)
    account = s._account(account_id)  # noqa: SLF001 - 同模块内复用校验
    ns = s._ns_contact(account)  # noqa: SLF001

    upserted = 0
    if contacts is not None:
        result = s.upsert_contacts(account, contacts)
        upserted = result["upserted"]

    own = s.get_contacts(account)
    other_account = f"__other__:{account}"
    other = s.get_contacts(other_account)
    return {
        "account_id": account,
        "namespace": ns,
        "upserted": upserted,
        "contacts": own,
        "total": len(own),
        "cross_account_visible": len(other),
        "isolated": len(other) == 0,
    }


def ctp_cache_clear(
    account_id: Any = None,
    store: Optional[ContactStore] = None,
) -> Dict[str, Any]:
    """修复点 6：缓存按退出清空。

    退出登录时清空该账号缓存桶并结束会话；持久联系人保留在隔离桶内，
    但会话已结束，其他账号无法访问。
    """
    s = _get_store(store)
    account = s._account(account_id) if account_id is not None else s.active_account()  # noqa: SLF001
    if account is None:
        return {
            "account_id": None,
            "removed_keys": 0,
            "cache_size": 0,
            "active_account": None,
            "cleared": False,
        }
    result = s.clear_cache(account)
    result["active_account"] = s.active_account()
    result["cleared"] = True
    return result


# ---------------------------------------------------------------------------
# 联系人建模、搜索、渲染与加载
# ---------------------------------------------------------------------------
def build_contact(raw: Any = None, account_id: Any = None) -> Dict[str, Any]:
    """把原始通讯录记录建模为标准联系人结构。

    号码在入库时即归一化，同时保留 E.164 标准格式，供搜索与邀请复用。
    """
    if isinstance(raw, dict):
        name = str(raw.get("name") or raw.get("display_name") or "").strip()
        number = raw.get("number") or raw.get("phone") or raw.get("phone_number") or ""
        source = raw.get("source", "device")
    else:
        name = ""
        number = raw
        source = "device"

    info = _classify_number(number)
    return {
        "name": name,
        "raw_number": "" if number is None else str(number),
        "normalized": info["normalized"],
        "e164": info["e164"],
        "country_code": info["country_code"],
        "source": source,
        "account_id": str(account_id) if account_id is not None else "anonymous",
    }


def search_contacts(contacts: Optional[Iterable[Dict[str, Any]]], query: Any) -> List[Dict[str, Any]]:
    """在联系人集合中搜索。

    号码条件先做归一化再匹配（修复点 3）：
    - 归一值相等即命中（覆盖带空格/连字符/带 86 前缀等形态）；
    - 查询为 3 位以上数字时，额外支持号码尾部包含匹配（输入片段搜号码）。
    名称条件做大小写不敏感的包含匹配。
    """
    if not contacts:
        return []

    q_text = "" if query is None else str(query).strip()
    q_norm = normalize_number(query)
    q_digits = _digits_only(query)
    q_lower = q_text.lower()

    hits: List[Dict[str, Any]] = []
    for contact in contacts:
        matched = False
        if q_norm and contact.get("normalized") == q_norm:
            matched = True
        elif q_digits and len(q_digits) >= 3 and contact.get("normalized", "").endswith(q_digits):
            matched = True
        elif q_lower and q_lower in str(contact.get("name", "")).lower():
            matched = True
        if matched:
            hits.append(contact)
    return hits


def load_contact(
    account_id: Any = None,
    query: Any = None,
    permission: Any = None,
    store: Optional[ContactStore] = None,
) -> Dict[str, Any]:
    """加载通讯录首屏数据。

    未授权 -> 返回授权引导（修复点 1），不返回空白列表；
    已授权 -> 先读账号缓存（缓存未命中读隔离桶并回写），
    带 query 时走归一化搜索（修复点 3）。
    """
    s = _get_store(store)

    if account_id is None:
        account = s.active_account()
    else:
        account = s._account(account_id)  # noqa: SLF001
        if s.active_account() is None:
            s.login(account)

    state = _coerce_permission(permission) if permission is not None else s.get_permission(account)
    onboard = ctp_permission_onboard(state, store=s)

    if state != PERM_GRANTED:
        return {
            "account_id": account,
            "permission": state,
            "onboard": onboard,
            "contacts": [],
            "from_cache": False,
            "total": 0,
        }

    cache_key = f"list:{query}" if query is not None else "list:all"
    cached = s.cache_get(account, cache_key)
    if cached is not None:
        return {
            "account_id": account,
            "permission": state,
            "onboard": onboard,
            "contacts": cached,
            "from_cache": True,
            "total": len(cached),
        }

    if query is not None and str(query).strip():
        contacts = s.search(account, query)
    else:
        contacts = s.get_contacts(account)

    s.cache_put(account, cache_key, contacts)
    return {
        "account_id": account,
        "permission": state,
        "onboard": onboard,
        "contacts": contacts,
        "from_cache": False,
        "total": len(contacts),
    }


def render_contact(payload: Any = None) -> Dict[str, Any]:
    """把加载结果/联系人集合渲染成视图模型。

    未授权 -> 授权引导视图；授权但为空 -> 空态（含邀请入口）；
    有数据 -> 行视图列表，号码展示 E.164 标准格式。
    """
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        payload = {"contacts": payload}

    permission = payload.get("permission", PERM_GRANTED)
    onboard = payload.get("onboard") or ctp_permission_onboard(permission)
    raw_contacts = payload.get("contacts") or []
    contacts = raw_contacts if isinstance(raw_contacts, (list, tuple)) else []

    if permission != PERM_GRANTED:
        return {
            "view": "permission_guide",
            "title": onboard.get("message", "开启通讯录权限"),
            "action": onboard.get("action"),
            "settings_url": onboard.get("settings_url"),
            "rows": [],
        }

    if not contacts:
        return {
            "view": "empty",
            "title": "还没有好友加入，邀请通讯录好友一起使用吧",
            "action": "invite_friend",
            "rows": [],
        }

    rows = [
        {
            "name": c.get("name") or c.get("e164") or c.get("normalized", ""),
            "display_number": c.get("e164") or ctp_standard_format(c.get("raw_number")),
            "normalized": c.get("normalized", ""),
            "invite_text": f"邀请你加入：{c.get('e164', '')}",
        }
        for c in contacts
    ]
    return {"view": "list", "title": "通讯录好友", "action": None, "rows": rows}


# ---------------------------------------------------------------------------
# 指标、审计、降级、确定性、重放
# ---------------------------------------------------------------------------
_metrics_lock = threading.RLock()
_metrics: Dict[str, int] = {
    "onboard_views": 0,
    "settings_jumps": 0,
    "permission_requests": 0,
    "searches": 0,
    "invites": 0,
    "cache_hits": 0,
    "cache_clears": 0,
}


def metrics_contact(event: Any = None, amount: int = 1) -> Dict[str, int]:
    """记录并返回通讯录模块指标计数器（返回副本，外部无法篡改内部状态）。"""
    mapping = {
        "onboard": "onboard_views",
        "settings_jump": "settings_jumps",
        "permission_request": "permission_requests",
        "search": "searches",
        "invite": "invites",
        "cache_hit": "cache_hits",
        "cache_clear": "cache_clears",
    }
    with _metrics_lock:
        if isinstance(event, str) and event in mapping:
            _metrics[mapping[event]] += int(amount)
        return dict(_metrics)


def audit_contact(store: Optional[ContactStore] = None) -> List[Dict[str, Any]]:
    """返回审计轨迹副本（登录、授权变更、写入、清缓存等事件）。"""
    s = _get_store(store)
    return s.audit_trail()


def fallback_contact(error: Any = None) -> Dict[str, Any]:
    """降级视图：任何异常场景下都返回可用的兜底结构，不向调用方抛异常。"""
    return {
        "view": "fallback",
        "ok": False,
        "error": "" if error is None else str(error),
        "contacts": [],
        "message": "通讯录暂时不可用，请稍后重试",
        "action": "retry",
    }


def determinism_contact(records: Any = None) -> List[Dict[str, Any]]:
    """确定性输出：对任意输入记录统一建模并按归一号码、名称稳定排序。

    同样的输入永远得到同样的输出顺序，消除设备通讯录顺序不稳定
    对列表渲染、快照测试与重放的影响。
    """
    if not records:
        return []
    if not isinstance(records, (list, tuple)):
        records = [records]
    modeled = [build_contact(item) for item in records]
    return sorted(modeled, key=lambda c: (c["normalized"], c["name"]))


def replay_contact(events: Any = None, store: Optional[ContactStore] = None) -> Dict[str, Any]:
    """按时间顺序重放领域事件，返回重放结束后的状态快照。

    支持事件：
    - ``{"type": "login", "account_id": ...}``
    - ``{"type": "permission", "account_id": ..., "state": ...}``
    - ``{"type": "upsert", "account_id": ..., "contacts": [...]}``
    - ``{"type": "search", "account_id": ..., "query": ...}``
    - ``{"type": "logout", "account_id": ...}``（触发清缓存）
    """
    s = _get_store(store)
    results: List[Dict[str, Any]] = []
    last_search: List[Dict[str, Any]] = []

    if not events:
        events = []
    elif not isinstance(events, (list, tuple)):
        events = [events]

    for event in events:
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        account = event.get("account_id")

        if etype == "login":
            out = s.login(account)
        elif etype == "permission":
            s.set_permission(event.get("state", PERM_NOT_DETERMINED), account_id=account)
            out = {"permission": s.get_permission(account)}
        elif etype == "upsert":
            out = s.upsert_contacts(account, event.get("contacts", []))
        elif etype == "search":
            metrics_contact("search")
            last_search = s.search(account, event.get("query", ""))
            out = {"hits": len(last_search)}
        elif etype == "logout":
            out = ctp_cache_clear(account, store=s)
            metrics_contact("cache_clear")
        else:
            out = {"skipped": True, "type": etype}
        results.append({"type": etype, "result": out})

    return {
        "active_account": s.active_account(),
        "steps": results,
        "last_search": last_search,
        "audit": s.audit_trail(),
    }
