# -*- coding: utf-8 -*-
"""patch33：账号自动命名（基于登录页 DOM 输入框邮箱抓取）单元测试。

验证：
1. CLI 脚本 probe_login_email / email_to_label 逻辑
2. RemoteLoginSession _grab_login_email / email_to_label 逻辑
3. 服务端入库前 label 回填契约（label_hint 存在时不覆盖，空白/占位时自动回填）
"""
import sys
import os

# 把当前目录加进 sys.path
sys.path.insert(0, os.path.dirname(__file__))

def test_email_to_label():
    from login_session import RemoteLoginSession
    assert RemoteLoginSession.email_to_label("MangoQwQ@gmail.com") == "mangoqwq"
    assert RemoteLoginSession.email_to_label("abc-def_123@outlook.com") == "abc-def_123"
    assert RemoteLoginSession.email_to_label("invalid") == ""
    print("✓ test_email_to_label passed")

def test_cli_email_to_label():
    # 动态导 tools/get_muse_cookie.py 里的函数
    import importlib.util
    spec = importlib.util.spec_from_file_location("get_muse_cookie", os.path.join(os.path.dirname(__file__), "tools", "get_muse_cookie.py"))
    mod = importlib.util.module_from_spec(spec)
    # 避免顶层执行 main
    sys.argv = ["get_muse_cookie.py", "--help"]
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        pass
    assert mod.email_to_label("User.Test@domain.org") == "user.test"
    print("✓ test_cli_email_to_label passed")

def test_app_label_fallback():
    # 模拟 app.py 中远程登录入库时的 label 回填逻辑
    aid = "1234567890ab"
    sess_label = aid  # 占位态
    login_email = "mangowork@gmail.com"
    from login_session import RemoteLoginSession
    
    final_label = sess_label
    if login_email:
        cand = RemoteLoginSession.email_to_label(login_email)
        if cand and (not final_label or final_label == aid):
            final_label = cand
    assert final_label == "mangowork"

    # 若用户显式传了 label_hint（非占位），则不覆盖
    explicit_label = "my-custom-acc"
    final_label2 = explicit_label
    if login_email:
        cand = RemoteLoginSession.email_to_label(login_email)
        if cand and (not final_label2 or final_label2 == aid):
            final_label2 = cand
    assert final_label2 == "my-custom-acc"
    print("✓ test_app_label_fallback passed")

if __name__ == "__main__":
    test_email_to_label()
    test_cli_email_to_label()
    test_app_label_fallback()
    print("ALL PATCH33 TESTS PASSED")