# -*- coding: utf-8 -*-
"""test_patch34 — 会话状态判死根修回归（登出落地页识别 + 工作区未分配降级 + 死号退避）。

2026-12-20 生产实证：账号 xgxy36ujip 被 Meta 限制（重登成功拿到 hatch_sess，但
/api/session 持续 status=unavailable、不再分配工作区，无 hatch_vml/hatch_gw），
浏览器每次都落到 auth.meta.com 新落地页（“Welcome to Muse · Continue with
Facebook / Instagram · use mobile number or email address”）。两处判定同时失配：
  ① ensure_page 的登出判定只认 log in / sign in / create an account / 登录，
     新落地页文案一个都不命中 → 归为 page_prep_timeout「未确认会话失效」；
  ② HTTP 层 MuseSessionUnavailable 走 touch_keepalive(None)「保留账号状态」，
     没有任何「持续多久算失效」的兜底。
结果：账号 14 小时拿不到工作区仍 ok:true，调度与巡检 P2 都当健康号。
附带：ok=False 的 401 死号 last_keepalive 停在最后一次成功，(now - last_ka) > 6h
恒真 → 每 15 分钟一轮全量重撞（3 个死号连撞 10 天）。

patch34 修复点：
  1. engine.logged_out_landing()：旧文案 ∪ 新落地页文案 ∪ 停在 Meta 登录域 → MuseAuthError
  2. store.record_session_unavailable()：连续 ≥2 次且持续 ≥30 分钟 → ok=False；
     任一次 assigned（touch_keepalive / mark / update_account 的 ok=True）清零回池
  3. app._note_session_unavailable() 接线 _renew_and_persist 与 _probe_account_sync
  4. 锚点保活 / 浏览器预热撞 MuseAuthError 统一标红
  5. run_keepalive_all：失效账号按最近检测时间退避（带重登档案跟随重登冷却，纯死号 6h）
"""
import asyncio
import dataclasses
import json
import os
import sys
import tempfile
import threading
import time
import types

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _here)
os.environ.setdefault("MUSE2API_HOME", tempfile.mkdtemp(prefix="p34_home_"))

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL: %s %s" % (name, detail))


import warnings
warnings.filterwarnings("ignore")
import store as store_mod  # noqa: E402
from store import Store  # noqa: E402
import engine as eng  # noqa: E402
from engine import (MuseAuthError, MuseGenerationError, MuseProxyError,  # noqa: E402
                    MuseSessionUnavailable)


def _fresh_store(n=1):
    d = tempfile.mkdtemp(prefix="p34_")
    cfg = types.SimpleNamespace(
        accounts_file=os.path.join(d, "accounts.json"),
        tasks_file=os.path.join(d, "tasks.json"),
        data_dir=d, base_dir=d)
    s = Store.__new__(Store)
    s.cfg = cfg
    s.accounts = []
    s.tasks = {}
    s._tasks_lock = threading.Lock()
    ids = []
    for i in range(n):
        acc = s.add_account({"hatch_sess": "s%d" % i}, label="p34_%d" % i)
        ids.append(acc["id"])
    return s, ids


# 生产日志原样（2026-12-20 03:22Z 页面准备失败现场，已去标识）
LANDING_URL = ("https://auth.meta.com/?waterfall_id=5cbd47ae-5c02-40af-99cb"
               "&redirect_uri=https%3A%2F%2Fauth.meta.com%2Foidc")
LANDING_BODY = ("welcome to muse continue with facebook continue with instagram "
                "use mobile number or email address privacy \xa0 \u00b7 cookie policy "
                "\xa0 \u00b7 terms \xa0 \u00b7 english (uk)")

# ---------------- 1. 登出落地页判定（纯函数） ----------------
print("== 1. logged_out_landing 判定 ==")
f = eng.logged_out_landing
check("1.1 旧文案 log in", f("https://muse.ai/thread/new", "please log in to continue"))
check("1.2 旧文案 登录", f("https://muse.ai/", "登录 后继续"))
check("1.3 旧文案 create an account", f("https://muse.ai/", "create an account"))
check("1.4 新落地页文案 + auth.meta.com（生产现场）", f(LANDING_URL, LANDING_BODY))
check("1.5 新落地页文案单独可判（不依赖 URL）", f("", LANDING_BODY))
check("1.6 停在 Meta 登录域且无正文", f(LANDING_URL, ""))
check("1.7 accountscenter 域同判", f("https://accountscenter.meta.com/settings", ""))
check("1.8 muse.ai 页 Connecting... 不误判",
      f("https://muse.ai/thread/new", "Connecting...") is False)
check("1.9 muse.ai 空正文不误判", f("https://muse.ai/thread/new", "") is False)
check("1.10 muse.ai 空态问候 Welcome to Muse 不误判",
      f("https://muse.ai/thread/new", "Welcome to Muse What would you like to create?") is False)
check("1.11 第三方登录域不在白名单", f("https://www.facebook.com/login.php", "") is False)


# ---------------- 2. ensure_page 行为：落到登录页 → MuseAuthError ----------------
class _Page:
    def __init__(self, diag):
        self._diag = diag
        self.sent = []

    def send(self, method, params=None):
        self.sent.append(method)
        return {}

    def js(self, expr):
        return json.dumps(self._diag) if isinstance(self._diag, dict) else self._diag


def _bare_engine(diag, proxy=None):
    """绕过 __init__ 的最小引擎：页面由脚本给出，网络与续签全部短路。"""
    e = object.__new__(eng.MuseEngine)
    e.cfg = types.SimpleNamespace(login_wait=0.5)
    e._close_page = lambda: None
    page = _Page(diag)
    e._open_page = lambda **kw: page
    e._apply_cookies = lambda page_, cookies, expires=None: None
    e._wait_ws_ready = lambda page_, timeout: False
    e._last_http_renew = {"p34acc": time.time()}  # 预续签 600s 节流内 → 不发 HTTP
    if proxy:
        e.proxy_resolver = lambda account_id: proxy
    return e, page


def _diag(url="", ta=False, markers=""):
    return {"url": url, "ready": "complete", "ta": ta, "hydration": "", "markers": markers}


def _ensure_err(diag, proxy=None):
    e, page = _bare_engine(diag, proxy)
    try:
        e.ensure_page({"hatch_sess": "x"}, {}, account_id="p34acc")
    except Exception as exc:  # noqa: BLE001
        return exc, page
    return None, page


print("== 2. ensure_page：登录页 → MuseAuthError ==")
exc, page = _ensure_err(_diag(LANDING_URL, False, LANDING_BODY))
check("2.1 新落地页抛 MuseAuthError（非通用超时）", type(exc) is MuseAuthError, repr(exc))
check("2.2 文案点明登录页与未提交生成",
      exc is not None and "登录页" in str(exc) and "未提交任何生成请求" in str(exc))
check("2.3 仍先导航再判定（页面流程不变）", "Page.navigate" in page.sent)
exc, _ = _ensure_err(_diag("https://muse.ai/thread/new", False, "Log in to continue"))
check("2.4 旧登录文案仍判 MuseAuthError", type(exc) is MuseAuthError, repr(exc))
exc, _ = _ensure_err(_diag(LANDING_URL, False, ""))
check("2.5 停在登录域无正文也判 MuseAuthError", type(exc) is MuseAuthError, repr(exc))
exc, _ = _ensure_err(_diag("https://muse.ai/thread/new", False, ""))
check("2.6 muse.ai 普通超时仍是 page_prep_timeout",
      type(exc) is MuseGenerationError and getattr(exc, "code", "") == "page_prep_timeout",
      repr(exc))
exc, _ = _ensure_err(_diag("https://muse.ai/thread/new", False, "Connecting..."))
check("2.7 网关 Connecting... 分类不变",
      type(exc) is MuseGenerationError and getattr(exc, "code", "") == "gateway_connecting_timeout",
      repr(exc))
exc, _ = _ensure_err(_diag("https://muse.ai/thread/new", False, "ERR_PROXY_CONNECTION_CLOSED"),
                     proxy={"server": "http://gateway.invalid:9101/"})
check("2.8 代理错误分类不变", type(exc) is MuseProxyError, repr(exc))

# ---------------- 3. store：工作区未分配降级 ----------------
print("== 3. store.record_session_unavailable ==")
s3, (a3,) = _fresh_store(1)
s3.update_account(a3, ok=True)
snap = s3.record_session_unavailable(a3)
check("3.1 首次观察不判死", snap["ok"] is True and snap["session_unavail_count"] == 1, snap.get("session_unavail_count"))
snap = s3.record_session_unavailable(a3)
check("3.2 宽限期内第 2 次仍保留 ok", snap["ok"] is True and snap["session_unavail_count"] == 2)
s3.get_account(a3)["session_unavail_since"] = int(time.time()) - 31 * 60
snap = s3.record_session_unavailable(a3)
check("3.3 持续超宽限 → ok=False", snap["ok"] is False, snap["ok"])
check("3.4 note 点明工作区未分配与自动回池",
      "工作区未分配" in snap["note"] and "自动回池" in snap["note"], snap["note"])
check("3.5 enabled 开关不动", snap.get("enabled", True) is True)
s3.touch_keepalive(a3, True, "会话有效 · 自动保活")
a = s3.get_account(a3)
check("3.6 assigned 回池并清零连击",
      a["ok"] is True and "session_unavail_since" not in a and "session_unavail_count" not in a)
s3.record_session_unavailable(a3)
s3.get_account(a3)["session_unavail_since"] = int(time.time()) - 3600
check("3.7 重建连击后再次降级", s3.record_session_unavailable(a3)["ok"] is False)
s3.mark(a3, True, "人工恢复")
check("3.8 mark(True) 清零", "session_unavail_count" not in s3.get_account(a3))
s3.record_session_unavailable(a3)
s3.get_account(a3)["session_unavail_since"] = int(time.time()) - 3600
s3.record_session_unavailable(a3)
s3.update_account(a3, ok=True)
check("3.9 update_account(ok=True) 清零", "session_unavail_since" not in s3.get_account(a3))
s3.record_session_unavailable(a3)
old = int(time.time()) - 25 * 3600
s3.get_account(a3)["session_unavail_since"] = old
s3.get_account(a3)["session_unavail_last"] = old
snap = s3.record_session_unavailable(a3)
check("3.10 间隔超 24h 视为新轮（count 重置，不判死）",
      snap["session_unavail_count"] == 1 and snap["ok"] is not False,
      (snap["session_unavail_count"], snap["ok"]))
check("3.11 账号不存在返回 None", s3.record_session_unavailable("nope") is None)

# ---------------- 4~8. app 层 ----------------
print("== 4. app._probe_account_sync：未分配宽限与降级 ==")
import app  # noqa: E402

_SAVED = {name: getattr(app, name) for name in (
    "store", "ACCOUNT_POOL", "engine", "CFG", "_probe_account_sync", "_renew_and_persist",
    "_bind_account_proxy", "_clear_account_proxy", "_account_proxy")}
_SAVED_ANCHOR = dict(app.ANCHOR_LAST)


class _HttpEngine:
    """只实现保活/续签路径会用到的引擎面。"""

    def __init__(self, behavior):
        self.behavior = behavior
        self.calls = 0
        self._last_http_renew = {}

    def renew_session_http(self, cookies, expires=None, wake_vm=True, proxy=None):
        self.calls += 1
        return self.behavior(cookies, expires)

    def start(self):
        pass

    def close_current_page(self):
        pass

    def reset_thread(self):
        pass


def _raise_unavail(cookies, expires):
    raise MuseSessionUnavailable("status=unavailable", dict(cookies), {}, rotated=False)


def _assigned(cookies, expires):
    return {"ok": True, "status": "assigned", "vm_id": "v1", "vm_state": "RUNNING",
            "wake_ok": True, "wake_requested": True,
            "cookies": dict(cookies or {}), "cookies_exp": dict(expires or {})}


def _install(store, engine):
    app.store = store
    app.ACCOUNT_POOL = app.AccountPoolManager(store)
    app.engine = engine
    app._bind_account_proxy = lambda acc: None
    app._clear_account_proxy = lambda: None
    app._account_proxy = lambda acc: None


try:
    s4, (a4,) = _fresh_store(1)
    s4.update_account(a4, ok=True)
    e4 = _HttpEngine(_raise_unavail)
    _install(s4, e4)
    r = app._probe_account_sync(a4)
    a = s4.get_account(a4)
    check("4.1 首次未分配：返回未确认、账号仍 ok", r["ok"] is False and a["ok"] is True, (r, a["ok"]))
    check("4.2 宽限内 note 为保留账号状态", "保活未确认" in (a.get("note") or ""), a.get("note"))
    r = app._probe_account_sync(a4)
    check("4.3 宽限内第 2 次仍 ok", s4.get_account(a4)["ok"] is True)
    s4.get_account(a4)["session_unavail_since"] = int(time.time()) - 31 * 60
    r = app._probe_account_sync(a4)
    a = s4.get_account(a4)
    check("4.4 持续超宽限 → ok=False", r["ok"] is False and a["ok"] is False, a["ok"])
    check("4.5 note 不再是保留态而是降级说明",
          "工作区未分配" in a["note"] and "保留账号状态" not in a["note"], a["note"])
    e4.behavior = _assigned
    r = app._probe_account_sync(a4)
    a = s4.get_account(a4)
    check("4.6 assigned 恢复 → ok=True 自动回池",
          r["ok"] is True and a["ok"] is True and "session_unavail_since" not in a)

    def _raise_401(cookies, expires):
        raise MuseAuthError("会话认证失败 (/api/session HTTP 401)")
    e4.behavior = _raise_401
    r = app._probe_account_sync(a4)
    a = s4.get_account(a4)
    check("4.7 401 路径语义不变（标红 + 保活认证失败）",
          r["ok"] is False and a["ok"] is False and "保活认证失败" in a["note"], a.get("note"))

    print("== 5. app._renew_and_persist：生成链路同款降级 ==")
    s5, (a5,) = _fresh_store(1)
    s5.update_account(a5, ok=True)
    e5 = _HttpEngine(_raise_unavail)
    _install(s5, e5)
    app._renew_and_persist(a5)
    check("5.1 单次未分配不判死", s5.get_account(a5)["ok"] is True)
    # 既有 600s 节流：未分配后续签戳置为当前（防紧接着用旧 cookie 再续签），
    # 两次观察间隔天然 ≥10 分钟——测试里清戳模拟时间推进。
    e5._last_http_renew.clear()
    app._renew_and_persist(a5)
    check("5.2 宽限内第 2 次仍 ok", s5.get_account(a5)["ok"] is True)
    s5.get_account(a5)["session_unavail_since"] = int(time.time()) - 45 * 60
    e5._last_http_renew.clear()
    acc = app._renew_and_persist(a5)
    check("5.3 持续超宽限 → ok=False", acc.get("ok") is False, acc.get("ok"))
    check("5.4 返回的是落库后的账号快照", acc.get("session_unavail_count") == 3)

    print("== 6. run_keepalive_all：失效账号探测退避 ==")
    s6, (a6, b6, c6, d6) = _fresh_store(4)
    now = int(time.time())
    s6.update_account(a6, ok=False, checked_at=now - 60)                    # 纯死号：刚检过 → 退避
    s6.update_account(b6, ok=False, checked_at=now - 7 * 3600)              # 纯死号：超 6h → 探测
    prof = {"auth_type": "email_otp", "auto_relogin": True}
    s6.update_account(c6, ok=False, checked_at=now - 60, auth_profile=prof)  # 带档案：冷却内 → 退避
    s6.update_account(d6, ok=False, checked_at=now - 7 * 3600, auth_profile=prof)
    cooldown = app.CFG.auto_relogin_cooldown
    if cooldown < 7 * 3600:  # 保证 d6 落在冷却外，不依赖环境配置
        d6_back = now - cooldown - 60
        s6.update_account(d6, ok=False, checked_at=d6_back)
    _install(s6, _HttpEngine(_raise_unavail))
    probed = []
    app._probe_account_sync = lambda aid, check_quota=False: (probed.append(aid), {"ok": False, "id": aid})[1]
    summary = asyncio.run(app.run_keepalive_all(force=False))
    reasons = {x["id"]: x.get("reason") for x in summary["skipped"]}
    check("6.1 刚检测过的纯死号被退避", a6 not in probed and a6 in reasons, (probed, reasons))
    check("6.2 退避原因可读", reasons.get(a6) == "失效账号退避中", reasons.get(a6))
    check("6.3 超 6h 的纯死号被探测", b6 in probed)
    check("6.4 带重登档案的按重登冷却退避", c6 not in probed, probed)
    check("6.5 带档案超冷却的被探测", d6 in probed, (probed, cooldown))

    print("== 7. 锚点保活撞登录页 → 标红 ==")
    s7, (a7,) = _fresh_store(1)
    s7.update_account(a7, ok=True)
    app.store = s7
    app.ACCOUNT_POOL = app.AccountPoolManager(s7)

    class _LandingEngine:
        def ensure_page(self, cookies, expires=None, account_id=None):
            raise MuseAuthError("会话未被 muse.ai 接受（页面已跳转到登录页）")

        def start(self):
            pass

        def close_current_page(self):
            pass

    app.engine = _LandingEngine()
    app._renew_and_persist = lambda aid, wake_vm=True, force=False: s7.get_account(aid)
    app.ANCHOR_LAST.clear()
    cfg7 = dataclasses.replace(app.CFG, anchor_keepalive_enabled=True)
    app.CFG = cfg7
    raised = None
    try:
        app._anchor_keepalive_sync(force=True)
    except MuseAuthError as e:
        raised = e
    a = s7.get_account(a7)
    check("7.1 仍向上抛 MuseAuthError（loop 侧语义不变）", raised is not None)
    check("7.2 账号被标红", a["ok"] is False, a["ok"])
    check("7.3 note 点明页面保活判死", "页面保活判死" in a["note"], a["note"])
    check("7.4 节流戳已记", app.ANCHOR_LAST.get(a7, 0) > 0)
    r7 = app._anchor_keepalive_sync(force=True)
    check("7.5 标红后不再入选候选", r7 is None, repr(r7))

    print("== 8. 浏览器预热撞登录页 → 标红 ==")
    s8, (a8,) = _fresh_store(1)
    s8.update_account(a8, ok=True)
    app.store = s8

    class _Pool8:
        busy_accounts = set()
        cond = threading.Condition()

        def acquire(self, account_id=None, preferred_id=None, rotate=False,
                    force_rotate=False, timeout=None, **kw):
            return dict(s8.get_account(a8))

        def release(self, aid):
            self.busy_accounts.discard(aid)

    app.ACCOUNT_POOL = _Pool8()
    app.engine = _LandingEngine()
    app._renew_and_persist = lambda aid, wake_vm=True, force=False: s8.get_account(aid)
    app._warmup_browser_sync()
    a = s8.get_account(a8)
    check("8.1 预热撞登录页后账号被标红", a["ok"] is False, a["ok"])
    check("8.2 note 点明浏览器预热判死", "浏览器预热判死" in a["note"], a["note"])
    check("8.3 GEN_LOCK 已释放", not app.GEN_LOCK.locked())
finally:
    for name, val in _SAVED.items():
        setattr(app, name, val)
    app.ANCHOR_LAST.clear()
    app.ANCHOR_LAST.update(_SAVED_ANCHOR)

# ---------------- 9. 结构断言（防回退护栏） ----------------
print("== 9. 结构断言 ==")
_src_e = open(os.path.join(_here, "engine.py"), encoding="utf-8").read()
_src_a = open(os.path.join(_here, "app.py"), encoding="utf-8").read()
check("9.1 ensure_page 判定走 logged_out_landing", "if logged_out_landing(url_now, body):" in _src_e)
check("9.2 ensure_page 旧内联正则已移除", 'if re.search(r"log in|sign in' not in _src_e)
check("9.3 两条 HTTP 路径均接线降级记录", _src_a.count("_note_session_unavailable(") >= 3)
check("9.4 预热路径有 MuseAuthError 分支", "浏览器预热判死" in _src_a)
check("9.5 锚点保活有标红分支", "页面保活判死" in _src_a)
check("9.6 保活循环有失效退避", "失效账号退避中" in _src_a)

print("\n== 结果: %d PASS / %d FAIL ==" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
