"""TetherPool (IP-Pool) egress integration — 二开模块.

接线模式对齐 opencode2api v1.6.0 先例（Mode B 深度集成）：
- 启动/导号时经控制面 REST `/v1/allocation/acquire` 按 account 绑定出口；
- 拿到的网关代理 URL 写回账号 proxy（server/username/password 三元组），
  复用 muse2api 原生账号级代理链路（Playwright HTTPProxyRelay + requests）；
- 生成链路 MuseProxyError（代理连不上/407）→ 上报 battery 事件主动重绑；
- 控制面不可达 → 自动故障转移到备用 TetherPool 控制面/网关（高可用 HA）；
  所有控制面均不可达时保持现有代理继续跑（绝不直连 CN 出海），心跳自愈重试。

配置（.env，全部可选；MUSE2API_TETHERPOOL 不开则本模块零介入）：
    MUSE2API_TETHERPOOL=1
    MUSE2API_TETHERPOOL_URL=<主控制面地址>
    MUSE2API_TETHERPOOL_GATEWAY=<主网关地址>          # 容器可达的网关地址
    MUSE2API_TETHERPOOL_FALLBACK_URL=<备用控制面地址> # 可选，支持逗号分隔多个
    MUSE2API_TETHERPOOL_FALLBACK_GATEWAY=<备用网关地址>
    MUSE2API_TETHERPOOL_PASSWORD=tetherpool
    MUSE2API_TETHERPOOL_TIER=standard
    MUSE2API_TETHERPOOL_POLICY=standard_first
"""
from __future__ import annotations

import logging
import threading
import time

import requests

log = logging.getLogger("muse2api.tetherpool")

# 管理面占位值：proxy server 填它即表示「该账号出口由 TetherPool 托管」。
MANAGED_SCHEME = "tetherpool://managed"

_REBIND_MIN_INTERVAL = 120  # 同一账号两次主动重绑的最小间隔（秒），防风暴
_ENDPOINT_FAIL_COOLDOWN = 60  # 控制面/网关异常后的短暂冷却窗口（秒）
_GW_STREAK_WINDOW = 180  # 同网关连续两次 force 重绑触发跨控制面降级的窗口（秒）
MAX_ACCOUNTS_PER_NODE = 5   # 铁律：同一出口节点上 muse2api 账号数上限

# patch29：CN 出口封禁。muse.ai 对国内出口 IP 风控极严（用户裁定：国内出口
# 会被封号），而宿主 tencent-lh 本身就是 CN 出口（上海腾讯云）——任何落到
# CN 节点的绑定、或 acquire 失败后的直连兜底，都是封号级事故。三层防御：
#   层1 avoid_cn_cidrs()：acquire 强制注入 avoid_cidr（池侧硬过滤，候选剔空
#       即 503 绝不放松）——挡已知 CN 出口 IP；
#   层2 is_cn_region()：acquire 响应 region=cn* 一律拒绝重试——挡未来新增
#       的、IP 段未收录的 CN 节点（region 注册表是权威）；
#   层3 app._bind_account_proxy：绑定档案落 CN 即拒绝出海——挡历史残留。
CN_AVOID_CIDRS_DEFAULT = "183.193.0.0/16"  # 现役 CN 节点出口段（上海移动家宽）


def _cfg() -> dict:
    from config import CFG
    return {
        "enabled": getattr(CFG, "tetherpool_enabled", False),
        "url": getattr(CFG, "tetherpool_url", ""),
        "gateway": getattr(CFG, "tetherpool_gateway", ""),
        "fallback_url": getattr(CFG, "tetherpool_fallback_url", ""),
        "fallback_gateway": getattr(CFG, "tetherpool_fallback_gateway", ""),
        "password": getattr(CFG, "tetherpool_password", "tetherpool"),
        "tier": getattr(CFG, "tetherpool_tier", "standard"),
        "policy": getattr(CFG, "tetherpool_policy", "standard_first"),
        # patch29：CN 排除 CIDR 集（逗号分隔），默认覆盖现役 CN 出口段；
        # 新增 CN 节点时在此追加（region 校验是第二道不依赖 IP 的防线）。
        "avoid_cn_cidrs": getattr(CFG, "tetherpool_avoid_cn_cidrs",
                                  CN_AVOID_CIDRS_DEFAULT),
    }


def _split_csv(val: str | None) -> list[str]:
    return [x.strip().rstrip("/") for x in str(val or "").split(",") if x.strip()]


def _pair_urls(urls_raw: str, gws_raw: str) -> list[tuple[str, str]]:
    urls = _split_csv(urls_raw)
    gws = _split_csv(gws_raw)
    if not urls or not gws:
        return []
    pairs = []
    for idx, u in enumerate(urls):
        g = gws[idx] if idx < len(gws) else gws[-1]
        if u and g:
            pairs.append((u, g))
    return pairs


def endpoints() -> list[tuple[str, str]]:
    """返回有序 (control_plane_url, gateway_url) 端点对列表（主节点在前，备节点在后）。"""
    c = _cfg()
    raw = _pair_urls(c.get("url", ""), c.get("gateway", ""))
    raw.extend(_pair_urls(c.get("fallback_url", ""), c.get("fallback_gateway", "")))
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for pair in raw:
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def is_cn_region(region: str | None) -> bool:
    """patch29 层2：绑定 region 是否 CN（cn / CN / cn-north 等前缀均算）。"""
    return bool(region) and str(region).strip().lower().startswith("cn")


def avoid_cn_cidrs() -> str:
    """patch29 层1：acquire 必带的 avoid_cidr 排除集（空配置视为全禁）。"""
    c = _cfg()
    return (c["avoid_cn_cidrs"] or "").strip()


def enabled() -> bool:
    c = _cfg()
    return bool(c["enabled"] and endpoints())


def gateway_base() -> str:
    eps = endpoints()
    if eps:
        return eps[0][1]
    return _cfg()["gateway"].rstrip("/")


def gateway_bases() -> list[str]:
    """返回所有已配置 TetherPool 网关基准地址（含单元测试注入的 gateway_base）。"""
    bases = [g for _, g in endpoints() if g]
    gb = gateway_base()
    if gb and gb not in bases:
        bases.insert(0, gb)
    return bases


def is_managed(proxy: dict | None) -> bool:
    """账号 proxy 是否处于 TetherPool 托管（绑定过任一配置网关）。"""
    if not proxy:
        return False
    srv = proxy.get("server")
    return bool(srv) and srv in {b + "/" for b in gateway_bases() if b}


def managed_placeholder(proxy: dict | None) -> bool:
    """账号 proxy 是否为托管占位值（尚未 acquire）。"""
    return bool(proxy) and proxy.get("server") == MANAGED_SCHEME


def _is_failover_error(exc: Exception) -> bool:
    """判断控制面异常是否应触发切换到备用端点。"""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        code = exc.response.status_code
        # 4xx（除 408 超时 / 429 限流）属于调用参数或鉴权错误，换备节点前先看具体场景；
        # 5xx / 408 / 429 属于节点不可用或过载，立即故障转移。
        if 400 <= code < 500 and code not in (408, 429):
            return False
    return isinstance(exc, (requests.RequestException, TimeoutError, OSError))


class TetherPoolClient:
    """控制面 REST 客户端 + 进程内绑定缓存 + 多端点故障转移。线程安全。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._bindings: dict[str, dict] = {}   # aid -> acquire 响应
        self._last_rebind: dict[str, float] = {}
        self._last_ctl_fail = 0.0
        self._fail_until: dict[str, float] = {}
        self._ctl_dead_until: dict[str, float] = {}
        self._active_url: str | None = None
        self._gw_fail_streak: dict[str, tuple[str, int, float]] = {}
        self._ep_gw_fail_streak: dict[str, tuple[int, float]] = {}
        self._last_rebind_from: dict[str, tuple[str, str | None, float]] = {}

    def _ensure_ha_state(self):
        # 兼容测试里通过 __new__ 构造且未调 __init__ 的 stub 实例
        if not hasattr(self, "_fail_until"):
            self._fail_until = {}
        if not hasattr(self, "_ctl_dead_until"):
            self._ctl_dead_until = {}
        if not hasattr(self, "_active_url"):
            self._active_url = None
        if not hasattr(self, "_gw_fail_streak"):
            self._gw_fail_streak = {}
        if not hasattr(self, "_ep_gw_fail_streak"):
            self._ep_gw_fail_streak = {}
        if not hasattr(self, "_last_rebind_from"):
            self._last_rebind_from = {}

    def _mark_endpoint_failed(self, ep_url: str, ctl_dead: bool = True):
        now = time.monotonic()
        with self._lock:
            self._ensure_ha_state()
            self._fail_until[ep_url] = now + _ENDPOINT_FAIL_COOLDOWN
            if ctl_dead:
                self._ctl_dead_until[ep_url] = now + _ENDPOINT_FAIL_COOLDOWN
            self._last_ctl_fail = now
            if self._active_url == ep_url:
                self._active_url = None

    def _clear_endpoint_failed(self, ep_url: str, set_active: bool = True):
        with self._lock:
            self._ensure_ha_state()
            self._fail_until.pop(ep_url, None)
            self._ctl_dead_until.pop(ep_url, None)
            if set_active:
                self._active_url = ep_url

    def _ordered_endpoints(self, aid: str | None = None,
                           force: bool = False) -> list[tuple[str, str]]:
        """按健康状态与连续网关异常排序端点列表：健康优先，冷却中垫底保底探测。"""
        eps = endpoints()
        if len(eps) <= 1:
            return eps
        now = time.monotonic()
        with self._lock:
            self._ensure_ha_state()
            if force and aid:
                cur = self._bindings.get(aid)
                cur_ep = cur.get("endpoint_url") if cur else None
                streak = self._gw_fail_streak.get(aid)
                ep_streak = self._ep_gw_fail_streak.get(cur_ep) if cur_ep else None
                same_acc_repeat = bool(
                    cur_ep and streak and streak[0] == cur_ep
                    and streak[1] >= 1 and (now - streak[2]) < _GW_STREAK_WINDOW
                )
                cross_acc_repeat = bool(
                    cur_ep and ep_streak
                    and ep_streak[0] >= 1 and (now - ep_streak[1]) < _GW_STREAK_WINDOW
                )
                if same_acc_repeat or cross_acc_repeat:
                    # 同一账号连续失败或跨账号同一控制面网关连续失败 → 网关本身异常，
                    # 主动短暂冷却该端点，切到备用 TetherPool 控制面+网关。
                    self._fail_until[cur_ep] = max(
                        self._fail_until.get(cur_ep, 0.0),
                        now + _ENDPOINT_FAIL_COOLDOWN,
                    )
                    log.warning("【TetherPool】账号 %s 在控制面 %s 网关连续代理异常，降级切换备用端点",
                                aid, cur_ep)
            healthy = [(u, g) for u, g in eps if self._fail_until.get(u, 0.0) <= now]
            cooled = [(u, g) for u, g in eps if self._fail_until.get(u, 0.0) > now]
        return healthy + cooled

    def proxy_on_cooled_endpoint(self, proxy: dict | None) -> bool:
        """判断账号当前代理是否指向处于冷却中的端点且存在其它可用端点。"""
        ep_url = self.endpoint_for_proxy(proxy)
        if not ep_url:
            return False
        eps = endpoints()
        if len(eps) <= 1:
            return False
        now = time.monotonic()
        with self._lock:
            self._ensure_ha_state()
            if self._fail_until.get(ep_url, 0.0) <= now:
                return False
            return any(self._fail_until.get(u, 0.0) <= now for u, _ in eps if u != ep_url)

    def mark_proxy_ok(self, aid: str):
        """生成成功时清零该账号及其所属端点的连续代理失败计数。"""
        with self._lock:
            self._ensure_ha_state()
            self._gw_fail_streak.pop(aid, None)
            cur = self._bindings.get(aid)
            ep_url = cur.get("endpoint_url") if cur else None
            if ep_url:
                self._ep_gw_fail_streak.pop(ep_url, None)

    def endpoint_for_proxy(self, proxy: dict | None) -> str | None:
        if not proxy:
            return None
        srv = proxy.get("server")
        if not srv:
            return None
        for u, g in endpoints():
            if g.rstrip("/") + "/" == srv:
                return u
        return None

    # ---- 基础请求 ----
    def _request_json(self, base_url: str, method: str, path: str,
                      timeout: float = 12.0, **kw) -> dict:
        c = _cfg()
        # patch22r：注入 Bearer 头——控制面 11-18 起服务 token 化（
        # IP_POOL_SERVICE_TOKENS 强制校验），原实现从不带凭据，旧时代控制面
        # 不鉴权故从未暴露；容器重建绑定缓存清零后心跳 acquire 全 401。
        headers = {"Authorization": f"Bearer {c['password']}"}
        headers.update(kw.pop("headers", {}) or {})
        r = requests.request(method, base_url.rstrip("/") + path,
                             timeout=timeout, headers=headers, **kw)
        r.raise_for_status()
        return r.json()

    def _call_endpoint(self, base_url: str, method: str, path: str,
                       timeout: float = 12.0, **kw) -> dict:
        # 兼容单测直接覆盖实例上的 c._ctl = stub_ctl（不接受 base_url 参数）
        if "_ctl" in self.__dict__:
            return self._ctl(method, path, timeout=timeout, **kw)
        return self._request_json(base_url, method, path, timeout=timeout, **kw)

    def _ctl(self, method: str, path: str, timeout: float = 12.0, **kw) -> dict:
        eps = self._ordered_endpoints()
        if not eps:
            base = _cfg()["url"].rstrip("/")
            return self._request_json(base, method, path, timeout=timeout, **kw)
        last_exc: Exception | None = None
        for ep_url, _ in eps:
            try:
                res = self._request_json(ep_url, method, path, timeout=timeout, **kw)
                self._clear_endpoint_failed(ep_url)
                return res
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if not _is_failover_error(exc):
                    raise
                self._mark_endpoint_failed(ep_url)
        assert last_exc is not None
        raise last_exc

    # ---- 探活 ----
    def ping(self, base_url: str | None = None, timeout: float = 4.0) -> bool:
        """探测控制面存活状态（HTTP < 500 视为在线；404 兼容未提供 /health 的桩服务）。"""
        target = (base_url or (_cfg()["url"] or "")).rstrip("/")
        if not target:
            return False
        c = _cfg()
        headers = {"Authorization": f"Bearer {c['password']}"} if c.get("password") else {}
        try:
            r = requests.get(target + "/health", timeout=timeout, headers=headers)
            alive = r.status_code < 500
        except Exception:  # noqa: BLE001
            alive = False
        if alive:
            self._clear_endpoint_failed(target, set_active=False)
        else:
            self._mark_endpoint_failed(target, ctl_dead=True)
        return alive

    def probe_endpoints(self, timeout: float = 4.0) -> dict[str, bool]:
        """探测所有已配置 TetherPool 控制面，返回 {endpoint_url: alive}。"""
        return {u: self.ping(u, timeout=timeout) for u, _ in endpoints()}

    # ---- 绑定 ----
    def acquire(self, aid: str, force: bool = False,
                only_if_missing: bool = False,
                constraints: dict | None = None) -> dict | None:
        """为账号绑定出口；成功返回网关 proxy dict 并写缓存。失败返回 None（调用方兜底）。

        only_if_missing=True：进程内已有缓存绑定即直接返回（心跳自愈语义，
        避免每 300s 无谓 churn 出口——已绑定的账号保持原节点粘性）。
        constraints：账号级出口约束（region/region_strict/egress_preference，
        透传控制面 acquire——ip-pool 侧会把约束落库 bound_* 列，重绑也守约束。
        patch27：constraints 支持 tier / tier_policy 覆盖 config 默认——
        导号等敏感动作用优质出口（premium_only），不传则行为完全不变。
        返回的 proxy dict 附带 _binding 档案（node/exit_ip/bound_at）。
        """
        if not enabled():
            return None
        with self._lock:
            self._ensure_ha_state()
            cur = self._bindings.get(aid)
            if cur:
                if only_if_missing:
                    return cur["proxy"]
                if not force and time.monotonic() - self._last_rebind.get(aid, 0) < _REBIND_MIN_INTERVAL:
                    return cur["proxy"]
        try:
            c = _cfg()
            ordered = self._ordered_endpoints(aid, force=force)
            if not ordered:
                ordered = [(c["url"].rstrip("/"), gateway_base())]
            cn_avoid = avoid_cn_cidrs()
            selected: dict | None = None
            selected_ep: tuple[str, str] | None = None
            last_exc: Exception | None = None
            cn_exhausted = False

            for ep_idx, (ep_url, ep_gw) in enumerate(ordered):
                ep_data: dict | None = None
                ep_failed = False
                ep_cn_rejected = False
                for attempt in (0, 1, 2):
                    params = {"service": "muse2api", "account_id": aid,
                              "tier": c["tier"], "tier_policy": c["policy"]}
                    if constraints:
                        # patch27：tier/tier_policy 从 constraints 覆盖 config 默认。
                        params.update({k: v for k, v in constraints.items() if v})
                    if cn_avoid:
                        params["avoid_cidr"] = cn_avoid
                    if force or attempt > 0:
                        params["force_rebalance"] = "true"
                    try:
                        ep_data = self._call_endpoint(
                            ep_url, "POST", "/v1/allocation/acquire",
                            params=params, timeout=20.0)
                    except Exception as exc:  # noqa: BLE001
                        if _is_failover_error(exc) and len(ordered) > 1:
                            last_exc = exc
                            self._mark_endpoint_failed(ep_url)
                            ep_failed = True
                            log.warning("【TetherPool】控制面 %s 不可达，切换备用端点 (%d/%d): %s",
                                        ep_url, ep_idx + 1, len(ordered), str(exc)[:120])
                            break
                        raise
                    exit_ip = ep_data.get("exit_ip") or ""
                    # patch29 层2：region 是权威来源——即便 IP 段没收录，落 cn 也
                    # 一律拒绝：release 掉这次分配 + force_rebalance 换绑重试。
                    if is_cn_region(ep_data.get("region")):
                        log.warning("【TetherPool】账号 %s 第 %d 次分配到 CN 出口 %s (%s)，拒绝并换绑",
                                    aid, attempt + 1, ep_data.get("node_name"), exit_ip or "?")
                        try:
                            self._call_endpoint(
                                ep_url, "POST", "/v1/allocation/release",
                                params={"service": "muse2api", "account_id": aid},
                                timeout=10.0)
                        except Exception:  # noqa: BLE001
                            pass
                        if attempt == 2:
                            ep_cn_rejected = True
                        continue
                    cnt = self.exit_account_count(exit_ip, base_url=ep_url) if exit_ip else 0
                    if cnt <= MAX_ACCOUNTS_PER_NODE:
                        selected = ep_data
                        selected_ep = (ep_url, ep_gw)
                        break
                    log.warning("【TetherPool】出口 %s 已有 %d 个 muse2api 账号（上限 %d），第 %d 次换绑",
                                exit_ip or "?", cnt, MAX_ACCOUNTS_PER_NODE, attempt + 1)
                    if attempt == 2:
                        log.warning("【TetherPool】账号 %s 三次分配均落在满载出口，接受共享出口 %s",
                                    aid, ep_data.get("exit_ip") or ep_data.get("node_name"))
                        selected = ep_data
                        selected_ep = (ep_url, ep_gw)
                        break
                    try:
                        self._call_endpoint(
                            ep_url, "POST", "/v1/allocation/release",
                            params={"service": "muse2api", "account_id": aid},
                            timeout=10.0)
                    except Exception:  # noqa: BLE001
                        pass

                if selected is not None:
                    break
                if ep_cn_rejected:
                    cn_exhausted = True
                if ep_failed:
                    continue

            if selected is None or selected_ep is None:
                if cn_exhausted:
                    log.error("【TetherPool】账号 %s 三次分配均落 CN 出口，拒绝出海（fail-closed）", aid)
                    return None
                if last_exc is not None:
                    raise last_exc
                return None

            data = selected
            ep_url, ep_gw = selected_ep
            if _gateway_proxy is _ORIG_GATEWAY_PROXY:
                proxy = _gateway_proxy(aid, data, gateway=ep_gw)
            else:
                proxy = _gateway_proxy(aid, data)
            now = time.monotonic()
            prev_release_ep: str | None = None
            with self._lock:
                self._ensure_ha_state()
                prev = self._bindings.get(aid)
                prev_ep = prev.get("endpoint_url") if prev else None
                if prev_ep and prev_ep != ep_url and self._ctl_dead_until.get(prev_ep, 0.0) <= now:
                    prev_release_ep = prev_ep
                if force and prev_ep:
                    self._last_rebind_from[aid] = (
                        prev_ep,
                        (prev.get("data") or {}).get("node_name"),
                        now,
                    )
                prev_streak = self._gw_fail_streak.get(aid)
                if force and prev and prev_ep == ep_url:
                    if prev_streak and prev_streak[0] == ep_url and (now - prev_streak[2]) < _GW_STREAK_WINDOW:
                        new_cnt = prev_streak[1] + 1
                    else:
                        new_cnt = 1
                    self._gw_fail_streak[aid] = (ep_url, new_cnt, now)
                    ep_prev = self._ep_gw_fail_streak.get(ep_url)
                    if ep_prev and (now - ep_prev[1]) < _GW_STREAK_WINDOW:
                        self._ep_gw_fail_streak[ep_url] = (ep_prev[0] + 1, now)
                    else:
                        self._ep_gw_fail_streak[ep_url] = (1, now)
                else:
                    self._gw_fail_streak[aid] = (ep_url, 0, now)
                    if not force:
                        self._ep_gw_fail_streak.pop(ep_url, None)

                self._bindings[aid] = {
                    "data": data,
                    "proxy": proxy,
                    "endpoint_url": ep_url,
                    "gateway": ep_gw,
                }
                self._last_rebind[aid] = now
                self._last_ctl_fail = 0.0
                self._fail_until.pop(ep_url, None)
                self._ctl_dead_until.pop(ep_url, None)
                self._active_url = ep_url
            if prev_release_ep:
                # 跨控制面迁移且原控制面可触达时，顺手释放旧池 allocation 防配额幽灵占槽
                try:
                    self._call_endpoint(
                        prev_release_ep, "POST", "/v1/allocation/release",
                        params={"service": "muse2api", "account_id": aid},
                        timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass
            log.info("【TetherPool】账号 %s 绑定出口 %s (%s, %s) via %s", aid,
                     data.get("node_name"), data.get("region"), data.get("exit_ip"), ep_url)
            # patch17：附绑定档案（node/exit_ip），app 层写账号 binding
            proxy["_binding"] = {
                "node_id": data.get("node_name") or data.get("node_id"),
                "exit_ip": data.get("exit_ip"),
                "region": data.get("region"),
                "egress_type": data.get("egress_type"),
                "bound_at": data.get("allocated_at") or int(time.time()),
                "endpoint_url": ep_url,
                "gateway": ep_gw,
            }
            return proxy
        except Exception as exc:  # noqa: BLE001 — 控制面故障必须静默兜底
            with self._lock:
                self._last_ctl_fail = time.monotonic()
            log.warning("【TetherPool】acquire 失败（保持现有出口继续跑）: %s", str(exc)[:160])
            return None

    def exit_account_count(self, exit_ip: str, base_url: str | None = None) -> int:
        """muse2api 服务在该出口 IP 上的账号数（含刚 acquire 的自身；查询失败按 0 放行）。

        patch17e 根修：旧实现读 /v1/allocation/status 的 node_stats——该聚合
        不带 service 过滤（全服务合计 400+），守卫永远误判。改用本服务
        allocation 列表按 exit_ip 计数；exit_ip 为空（控制面未回）按 0 放行。
        """
        if not exit_ip:
            return 0
        try:
            target = (base_url or _cfg()["url"]).rstrip("/")
            rows = self._call_endpoint(
                target, "GET", "/v1/allocation/accounts",
                params={"service": "muse2api"}, timeout=8.0)
            return sum(1 for r in rows or []
                       if (r.get("exit_ip") or "") == exit_ip)
        except Exception:  # noqa: BLE001 — 查询失败不阻塞绑定
            pass
        return 0

    def release(self, aid: str) -> bool:
        """删除账号时释放 ip-pool 绑定（跨主备全清理，防止幽灵占槽）；失败仅告警。"""
        if not enabled():
            return False
        now = time.monotonic()
        with self._lock:
            self._ensure_ha_state()
            cur = self._bindings.get(aid)
            bound_ep = cur.get("endpoint_url") if cur else None
            dead_map = dict(self._ctl_dead_until)
        ordered_urls = [u for u, _ in self._ordered_endpoints()]
        candidates = ([bound_ep] if bound_ep else []) + [
            u for u in ordered_urls if u != bound_ep
        ]
        if not candidates:
            candidates = [_cfg()["url"].rstrip("/")]
        live_candidates = [u for u in candidates if dead_map.get(u, 0.0) <= now]
        targets = live_candidates or candidates
        try:
            released_any = False
            last_exc: Exception | None = None
            for ep_url in targets:
                try:
                    self._call_endpoint(
                        ep_url, "POST", "/v1/allocation/release",
                        params={"service": "muse2api", "account_id": aid},
                        timeout=4.0)
                    released_any = True
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
            if not released_any and last_exc:
                log.warning("【TetherPool】释放账号 %s 绑定失败: %s", aid, str(last_exc)[:120])
            return released_any
        finally:
            with self._lock:
                self._bindings.pop(aid, None)

    def report_proxy_error(self, aid: str, node_name: str | None = None,
                           event_type: str = "proxy_error",
                           rebind: bool = False) -> dict | None:
        """生成链路代理异常 → battery 事件（+可选强制重绑）。

        patch22r：默认 rebind=False 只上报不再重绑——app 层已做过一次带
        constraints 的 force acquire（patch17e），此处再 acquire(force=True)
        会：①无约束覆盖绑定缓存（region/egress 约束静默丢失）；②store 落库
        的 binding 档案与实际出口错位；③同次失败 churn 两次出口且 force 绕过
        _REBIND_MIN_INTERVAL 防风暴闸门。需要本方法重绑的场景显式传 rebind=True
        （调用方自己不再 acquire）。

        event_type 是自由字符串（控制面不做枚举校验）；默认 proxy_error
        如实描述"账号代理异常"，不再冒充 429 限流污染节点质量统计。
        """
        if not enabled():
            return None
        target_ep: str | None = None
        target_node = node_name
        with self._lock:
            self._ensure_ha_state()
            prev = self._last_rebind_from.get(aid)
            if prev and (time.monotonic() - prev[2]) < 60:
                target_ep = prev[0]
                if not target_node:
                    target_node = prev[1]
                self._last_rebind_from.pop(aid, None)
            elif aid in self._bindings:
                cur = self._bindings[aid]
                target_ep = cur.get("endpoint_url")
                if not target_node:
                    target_node = (cur.get("data") or {}).get("node_name")
            ctl_dead = bool(
                target_ep and self._ctl_dead_until.get(target_ep, 0.0) > time.monotonic()
            )
        if ctl_dead and not rebind:
            log.info("【TetherPool】控制面 %s 已处于离线冷却，跳过阻塞 battery 上报", target_ep)
            return None
        try:
            payload = {
                "account_id": aid, "event_type": event_type,
                "node_name": target_node, "target_service": "muse2api",
                "force_rebind": bool(rebind),
            }
            if target_ep and not ctl_dead:
                self._call_endpoint(target_ep, "POST", "/v1/battery/event",
                                    json=payload, timeout=4.0)
            else:
                self._ctl("POST", "/v1/battery/event", json=payload, timeout=4.0)
        except Exception as exc:  # noqa: BLE001
            log.warning("【TetherPool】battery 事件上报失败: %s", str(exc)[:120])
        return self.acquire(aid, force=True) if rebind else None

    def cached_binding(self, aid: str) -> dict | None:
        """进程内绑定缓存查询（心跳用：None = 该账号当前无绑定，需要补绑）。"""
        with self._lock:
            v = self._bindings.get(aid)
            return dict(v["proxy"]) if v else None

    def status(self, aid: str | None = None) -> dict:
        c = _cfg()
        eps = endpoints()
        now = time.monotonic()
        with self._lock:
            self._ensure_ha_state()
            active_url = self._active_url or (eps[0][0] if eps else c["url"].rstrip("/"))
            active_gw = next((g for u, g in eps if u == active_url),
                             eps[0][1] if eps else c["gateway"].rstrip("/"))
            binding_counts: dict[str, int] = {}
            for _v in self._bindings.values():
                _ep = _v.get("endpoint_url")
                if _ep:
                    binding_counts[_ep] = binding_counts.get(_ep, 0) + 1
            ep_rows = []
            for idx, (u, g) in enumerate(eps):
                cd = max(0, int(self._fail_until.get(u, 0.0) - now))
                ep_rows.append({
                    "url": u,
                    "gateway": g,
                    "role": "primary" if idx == 0 else f"fallback-{idx}",
                    "alive": cd == 0,
                    "cooldown_remaining": cd,
                    "active": u == active_url,
                    "bindings_count": binding_counts.get(u, 0),
                })
            if len(ep_rows) > 1:
                # 多端点模式下，任意端点健康即视为控制面服务可用；单端点保持原判逻辑
                ctl_alive = any(row["alive"] for row in ep_rows)
                primary_alive = ep_rows[0]["alive"]
            else:
                ctl_alive = (now - self._last_ctl_fail) > 60 if self._last_ctl_fail else True
                primary_alive = ctl_alive
            out = {
                "enabled": enabled(),
                "control_plane": active_url,
                "gateway": active_gw,
                "primary_control_plane": eps[0][0] if eps else c["url"],
                "primary_alive": primary_alive,
                "control_plane_alive": ctl_alive,
                "endpoints": ep_rows,
                "service": "muse2api",
                "bindings": {},
            }
            for k, v in self._bindings.items():
                if aid and k != aid:
                    continue
                out["bindings"][k] = {
                    "node_name": v["data"].get("node_name"),
                    "exit_ip": v["data"].get("exit_ip"),
                    "region": v["data"].get("region"),
                    "egress_type": v["data"].get("egress_type"),
                    "allocated_at": v["data"].get("allocated_at"),
                    "endpoint_url": v.get("endpoint_url"),
                    "gateway": v.get("gateway"),
                }
        if aid and enabled():
            target_ep = (out["bindings"].get(aid) or {}).get("endpoint_url")
            try:
                if target_ep:
                    out["control_plane_view"] = self._call_endpoint(
                        target_ep, "GET", "/v1/allocation/status/account",
                        params={"service": "muse2api", "account": aid}, timeout=8.0)
                else:
                    out["control_plane_view"] = self._ctl(
                        "GET", "/v1/allocation/status/account",
                        params={"service": "muse2api", "account": aid}, timeout=8.0)
            except Exception:
                out["control_plane_view"] = None
        return out


def _gateway_proxy(aid: str, data: dict, gateway: str | None = None) -> dict:
    """acquire 响应 → muse2api 账号 proxy 三元组（走参数化网关，Mode A 语义）。

    patch22r：网关密码读 MUSE2API_TETHERPOOL_GATEWAY_PASSWORD（网关 9101 的
    GATEWAY_PASSWORD 是全局共享值，11-18 改造后与服务 token 不同）——此前
    复用控制面 token，网关 407 全量 ProxyError。缺省回落服务 password（旧
    控制面/网关同值的部署形态不变）。
    """
    user = aid
    meta = data.get("gateway_proxy_url", "")
    if "@" in meta:
        encoded = meta.split("//", 1)[-1].rsplit("@", 1)[0]
        user = encoded.rsplit(":", 1)[0] or aid
    from config import CFG
    gw_pw = (getattr(CFG, "tetherpool_gateway_password", "")
             or _cfg()["password"])
    gw = (gateway or gateway_base()).rstrip("/")
    return {"server": gw + "/", "username": user,
            "password": gw_pw}


_ORIG_GATEWAY_PROXY = _gateway_proxy

TP = TetherPoolClient()
