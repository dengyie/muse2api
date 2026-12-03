# -*- coding: utf-8 -*-
"""patch33b：登录邮箱自动命名——采集时机与 CDP 层级行为级回归。

覆盖初版 patch33 的四个实证缺口：
1. CLI browser-level WS 无法 Runtime.evaluate（open_page_ws 分流页面 target）
2. 轮询端读值不再冻结首值（登录确认后才命名）
3. 页面钩子：input 草稿自我纠正 / submit 定稿 / 密码框回车定稿 / 跨导航存活
4. 上传失败不再回显完整 cookie（凭据红线）

运行：python test_patch33b.py
"""
import io
import json
import os
import sys
import types

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:                              # noqa: BLE001
        pass

sys.path.insert(0, os.path.dirname(__file__))

PASS = 0
FAIL = 0


def ok(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} {detail}")


# ---------------------------------------------------------------- CLI 导入
import importlib.util

_cli_path = os.path.join(os.path.dirname(__file__), "tools", "get_muse_cookie.py")
_spec = importlib.util.spec_from_file_location("get_muse_cookie", _cli_path)
_mod = importlib.util.module_from_spec(_spec)
sys.argv = ["get_muse_cookie.py", "--help"]
try:
    _spec.loader.exec_module(_mod)
except SystemExit:
    pass
cli = _mod

from login_session import RemoteLoginSession


def fake_cdp_page(responses):
    """构造带 send() 的假 page CDP（只打桩 _grab_login_email 用到的方法）。"""
    obj = types.SimpleNamespace()

    def send(method, params=None, timeout=None):
        key = method
        seq = responses.get(key, [])
        if seq:
            r = seq.pop(0)
        else:
            r = seq
        if isinstance(r, Exception):
            raise r
        return r

    obj.send = send
    return obj


# ---------------------------------------------------------------- 1. 校验层
def test_sanitize():
    ok("合法邮箱通过", cli.sanitize_email_candidate("User.Test@domain.org") == "user.test@domain.org")
    ok("大小写归一", cli.sanitize_email_candidate("  MangoQwQ@Gmail.com ") == "mangoqwq@gmail.com")
    ok("无 @ 拒绝", cli.sanitize_email_candidate("invalid") == "")
    ok("双 @ 拒绝", cli.sanitize_email_candidate("a@b@c.com") == "")
    ok("example 前缀拒绝", cli.sanitize_email_candidate("example@x.com") == "")
    ok("@muse.ai 域拒绝", cli.sanitize_email_candidate("bot@muse.ai") == "")
    ok("muse.ai 子域含糊值不误伤普通域名", cli.sanitize_email_candidate("ok@gmail.com") == "ok@gmail.com")
    ok("域名无点拒绝", cli.sanitize_email_candidate("a@localhost") == "")
    ok("local 过短拒绝", cli.sanitize_email_candidate("a@b.com") == "")
    ok("超长拒绝", cli.sanitize_email_candidate("x" * 250 + "@b.com") == "")


# ---------------------------------------------------------------- 2. CLI probe（页面级）
class FakeWS:
    """模拟 WS.call：可注入 Runtime.evaluate 返回值 / 抛错。"""

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error

    def call(self, method, params=None, timeout=None):
        if self.error:
            raise self.error
        return self.result


def test_cli_probe():
    r = cli.probe_login_email(FakeWS(result={"value": "someone@gmail.com"}))
    ok("CLI probe 读页面值", r == "someone@gmail.com", repr(r))
    r = cli.probe_login_email(FakeWS(error=RuntimeError(
        '{"code":-32601,"message":"\'Runtime.evaluate\' wasn\'t found"}')))
    ok("browser-level WS -32601 → 空串不崩", r == "")
    r = cli.probe_login_email(FakeWS(result={"value": ""}))
    ok("空值 → 空串", r == "")
    r = cli.probe_login_email(FakeWS(result="not-a-dict-result"))
    ok("非 dict 返回仍走校验", r == "")


# ---------------------------------------------------------------- 3. open_page_ws 分流
def test_open_page_ws_page_target_picked():
    """浏览器 target 列表里挑 type=page 且 url 含 muse.ai 的那个（不是 browser ws）。"""
    seen_urls = []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps([
                {"type": "browser", "url": "",
                 "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/x"},
                {"type": "page", "url": "https://muse.ai/",
                 "id": "T1", "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/page/T1"},
                {"type": "page", "url": "https://example.com/",
                 "id": "T2", "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/page/T2"},
            ]).encode()

    import urllib.request as _ur
    orig_urlopen = _ur.urlopen
    ws_created = []

    class FakeWS2:
        def __init__(self, url):
            ws_created.append(url)
            self.url = url

        def call(self, *a, **k):
            return {}

        def close(self):
            pass

    _ur.urlopen = lambda url, timeout=None: Resp()
    orig_ws = cli.WS
    cli.WS = FakeWS2
    try:
        ws, tid = cli.open_page_ws(9333, timeout=1)
    finally:
        _ur.urlopen = orig_urlopen
        cli.WS = orig_ws
    ok("选中 muse.ai page target", tid == "T1" and ws_created and
       ws_created[0].endswith("/devtools/page/T1"),
       f"tid={tid} ws={ws_created}")
    ok("未选 browser-level ws", ws_created and "browser" not in ws_created[0])


# ---------------------------------------------------------------- 4. 页面钩子 JS 语义（JS 源结构断言，防两端漂移）
def test_hook_js_contract():
    for tag, js in (("login_session", RemoteLoginSession._EMAIL_HOOK_JS),
                    ("cli", cli.EMAIL_HOOK_JS)):
        ok(f"[{tag}] 钩子幂等守卫", "__museEmailHook" in js)
        ok(f"[{tag}] input 草稿（可纠正）", "'input'" in js and "_draft" in js)
        ok(f"[{tag}] submit 定稿", "'submit'" in js and "setItem(KEY,v)" in js)
        ok(f"[{tag}] 密码框回车定稿", "input[type=password]" in js)
        ok(f"[{tag}] 只在登录输入框采集", "findInput" in js)
        ok(f"[{tag}] 草稿脏值即清", "removeItem(KEY+'_draft')" in js)
    ok("[login_session] 钩子定义跨导航 KEY",
       "__muse_login_email" in RemoteLoginSession._EMAIL_HOOK_JS)
    import inspect
    grab_src = inspect.getsource(RemoteLoginSession._grab_login_email)
    ok("[login_session] 读取走 sessionStorage 定稿优先",
       "sessionStorage.getItem('__muse_login_email')" in grab_src)
    ok("[cli] 读取走 sessionStorage 定稿优先",
       "sessionStorage.getItem('__muse_login_email')" in cli.EMAIL_READ_JS)


# ---------------------------------------------------------------- 5. _grab_login_email 行为级
def test_grab_login_email():
    env_res = {"result": {"result": {"value": "committed@gmail.com"}}}
    p = fake_cdp_page({"Runtime.evaluate": [env_res]})
    sess = RemoteLoginSession.__new__(RemoteLoginSession)
    sess.page = p
    sess.login_email = ""
    v = sess._grab_login_email()
    ok("读钩子定稿值", v == "committed@gmail.com", repr(v))

    # -32601（browser-level 错发）/断连/超时：全吞掉返回空串
    for exc in (RuntimeError("-32601"), ConnectionError("closed"), TimeoutError("t")):
        p2 = fake_cdp_page({"Runtime.evaluate": [exc]})
        sess2 = RemoteLoginSession.__new__(RemoteLoginSession)
        sess2.page = p2
        ok(f"异常吞掉返回空串（{type(exc).__name__}）", sess2._grab_login_email() == "")

    # 校验镜像：JS 端漏判的脏值在 Python 端兜住
    for bad, why in (("example@x.com", "example"), ("bot@muse.ai", "muse 域"),
                     ("a@b@c.com", "双@"), ("a@localhost", "无点域"),
                     ("ab@c", "域名无点")):
        p3 = fake_cdp_page({"Runtime.evaluate": [
            {"result": {"result": {"value": bad}}}]})
        s3 = RemoteLoginSession.__new__(RemoteLoginSession)
        s3.page = p3
        ok(f"脏值拒绝：{why}", s3._grab_login_email() == "")

    # page 为空（会话收尾后）不炸
    s4 = RemoteLoginSession.__new__(RemoteLoginSession)
    s4.page = None
    ok("page=None 返回空串", s4._grab_login_email() == "")


# ---------------------------------------------------------------- 6. check_login 命名时机
def test_check_login_timing():
    """登录确认前不落定 label（草稿可纠正），确认后才用最新值。"""
    sess = RemoteLoginSession.__new__(RemoteLoginSession)
    sess.page = fake_cdp_page({"Runtime.evaluate": [
        {"result": {"result": {"value": "half@x.c"}}},          # 第 1 轮：半输入
        {"result": {"result": {"value": "real@gmail.com"}}},    # 第 2 轮：改对了
    ]})
    sess.login_email = ""
    sess.finished = False
    sess._last_probe = 0.0
    sess.logged_in = False
    sess.on_login_probe = lambda engine: False                   # 未登录
    ok("未登录轮 1 采集中间值", sess.check_login(None) is False)
    mid = sess.login_email
    sess._last_probe = 0.0
    ok("未登录轮 2 捕获纠正值", sess.check_login(None) is False)
    ok("草稿纠正后最新值生效", sess.login_email == "real@gmail.com",
       f"mid={mid} final={sess.login_email}")

    # 登录成功：probe True → check_login True，login_email 保留最新
    sess2 = RemoteLoginSession.__new__(RemoteLoginSession)
    sess2.page = fake_cdp_page({"Runtime.evaluate": [
        {"result": {"result": {"value": "final@outlook.com"}}}]})
    sess2.login_email = ""
    sess2.finished = False
    sess2._last_probe = 0.0
    sess2.logged_in = False
    sess2.on_login_probe = lambda engine: True
    ok("登录确认返回 True", sess2.check_login(None) is True)
    ok("确认后 login_email=最新定稿", sess2.login_email == "final@outlook.com")

    # probe 抛异常：下轮再试，采集不受影响
    sess3 = RemoteLoginSession.__new__(RemoteLoginSession)
    sess3.page = fake_cdp_page({"Runtime.evaluate": [
        {"result": {"result": {"value": "ok@x.com"}}}]})
    sess3.login_email = ""
    sess3.finished = False
    sess3._last_probe = 0.0
    sess3.logged_in = False

    def boom(engine):
        raise RuntimeError("net")

    sess3.on_login_probe = boom
    ok("probe 异常不判登录", sess3.check_login(None) is False)


# ---------------------------------------------------------------- 7. app 回填契约（源码结构断言）
def test_app_fallback_contract():
    src = open(os.path.join(os.path.dirname(__file__), "app.py"),
               encoding="utf-8", errors="replace").read()
    ok("回填只覆盖空 label / aid 占位",
       "if cand and (not final_label or final_label == sess.aid):" in src)
    ok("显式 label_hint 不被覆盖（回填条件与命名日志俱在）",
       "账号自动命名" in src and "email_to_label(sess.login_email)" in src)


# ---------------------------------------------------------------- 8. 凭据红线
def test_no_cookie_echo():
    src = open(os.path.join(os.path.dirname(__file__), "tools", "get_muse_cookie.py"),
               encoding="utf-8", errors="replace").read()
    ok("上传失败分支不再拼接 cookie 值",
       "f\"{k}={v['value']}\"" not in src.split("cookie 已经抓到了")[-1].split("return 6")[0])
    ok("成功路径的 cookie 表格只打名字与有效期",
       "v['value']" not in src.split("✓ 已拿到完整会话 cookie")[1].split("正在上传")[0])


def main():
    print("== patch33b 行为级回归 ==")
    test_sanitize()
    test_cli_probe()
    test_open_page_ws_page_target_picked()
    test_hook_js_contract()
    test_grab_login_email()
    test_check_login_timing()
    test_app_fallback_contract()
    test_no_cookie_echo()
    print(f"\n结果：{PASS} PASS / {FAIL} FAIL")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
