#!/usr/bin/env python3
"""Serial, resumable batch importer for Muse accounts via /admin/accounts/create-with-login.

Pure Python standard library (zero external dependencies).

Supports CSV (with header), JSONL, or plain-text (.txt) inputs.
Plain-text line formats supported (one account per line):
  - 邮箱：user@domain-https://mail.example.com/code#<token>
  - user@domain-https://mail.example.com/code#<token>
  - user@domain | https://mail.example.com/code#<token>
  - user@domain | password
  - user@domain (One-Mail catch-all OTP via server MUSE2API_ONEMAIL_API_KEY)

CSV / JSONL recommended fields:
  - identifier (or email): required
  - auth_type: "email_otp" | "password" (auto-detected if omitted)
  - password: optional (required for auth_type="password")
  - totp_secret: optional Base32 2FA secret
  - code_url: optional https://.../code#<token> viewer URL (auto-parsed)
  - code_api_url / code_api_token: optional explicit external OTP API endpoint
  - onemail_base: optional (defaults to server MUSE2API_ONEMAIL_BASE)
  - onemail_jwt: optional (not needed when server has MUSE2API_ONEMAIL_API_KEY)
  - label: optional (defaults to email local part or identifier)
  - region / region_strict / egress: optional TetherPool constraints
  - auto_relogin: optional bool (default true)

Security:
  - Pass API key via MUSE2API_KEY env var rather than CLI args.
  - State file is chmod 0600 and stores only sha256(identifier), masked email, and status.
  - Never prints passwords, TOTP secrets, JWTs, code-api tokens, or cookies.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit


def mask_identifier(identifier: str) -> str:
    s = (identifier or "").strip()
    if not s:
        return ""
    if "@" in s:
        local, domain = s.split("@", 1)
        if len(local) <= 2:
            return f"{local[0]}***@{domain}"
        return f"{local[0]}***{local[-1]}@{domain}"
    return f"{s[:1]}***" if len(s) <= 3 else f"{s[:2]}***{s[-1]}"


def id_hash(identifier: str) -> str:
    return hashlib.sha256(identifier.strip().lower().encode("utf-8")).hexdigest()[:16]


def parse_bool(val, default: bool = True) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    return default


def parse_code_url(url: str) -> tuple[str, str]:
    raw = (url or "").strip()
    parts = urlsplit(raw)
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise ValueError("取码链接仅支持 https://")
    path = (parts.path or "").rstrip("/")
    if path.endswith("/code"):
        token = (parts.fragment or "").strip()
        if not token or not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", token):
            raise ValueError("取码链接缺少有效 #token")
        prefix = path[:-len("/code")]
        return f"https://{parts.netloc}{prefix}/code-api/latest", token
    m_mail = re.match(r"^(.*)/mail/([A-Za-z0-9_-]{16,256})$", path)
    if m_mail:
        prefix, token = m_mail.group(1), m_mail.group(2)
        return f"https://{parts.netloc}{prefix}/api/mail/", token
    raise ValueError("仅自动转换 /code#<token> 或 /mail/<token> 链接")


def _parse_txt_line(line: str, idx: int) -> dict:
    s = line.strip()
    s = re.sub(r"^(?:邮箱|email|账号)\s*[:：]\s*", "", s, flags=re.I).strip()
    # Format: email-https://... or email----https://... or email | https://...
    m = re.match(r"^([^\s|]+@[^\s|]+?)\s*(?:-{1,4}|\||\s+)\s*(https://\S+)$", s, flags=re.I)
    if m:
        return {"email": m.group(1).strip(), "code_url": m.group(2).strip(), "auth_type": "email_otp"}
    # Format: email | password (or email----password)
    if "|" in s or "----" in s:
        sep = "----" if "----" in s else "|"
        parts = [p.strip() for p in s.split(sep)]
        if len(parts) >= 2 and "@" in parts[0]:
            if parts[1].lower().startswith("https://"):
                return {"email": parts[0], "code_url": parts[1], "auth_type": "email_otp"}
            row = {"email": parts[0], "password": parts[1], "auth_type": "password"}
            if len(parts) >= 3 and parts[2]:
                row["totp_secret"] = parts[2]
            return row
    if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", s):
        return {"email": s, "auth_type": "email_otp"}
    raise ValueError(f"TXT 第 {idx} 行无法识别格式（已脱敏，长度={len(s)}）")


def load_rows(path: Path) -> list[dict]:
    raw_text = path.read_text(encoding="utf-8-sig")
    suf = path.suffix.lower()
    if suf == ".jsonl":
        rows: list[dict] = []
        for idx, line in enumerate(raw_text.splitlines(), 1):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            obj = json.loads(s)
            if not isinstance(obj, dict):
                raise ValueError(f"JSONL 第 {idx} 行不是对象")
            rows.append(obj)
        return rows
    if suf == ".txt":
        rows = []
        for idx, line in enumerate(raw_text.splitlines(), 1):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            rows.append(_parse_txt_line(s, idx))
        return rows
    reader = csv.DictReader(line for line in raw_text.splitlines() if line.strip())
    return [dict(r) for r in reader]


def normalize_row(raw: dict, idx: int) -> tuple[str, dict]:
    identifier = str(raw.get("identifier") or raw.get("email") or "").strip()
    if not identifier:
        raise ValueError(f"第 {idx} 条缺少 identifier/email")
    password = str(raw.get("password") or "")
    totp = str(raw.get("totp_secret") or raw.get("totp") or "").strip()
    onemail_jwt = str(raw.get("onemail_jwt") or "").strip()
    onemail_base = str(raw.get("onemail_base") or "").strip()
    code_url = str(raw.get("code_url") or "").strip()
    code_api_url = str(raw.get("code_api_url") or "").strip()
    code_api_token = str(raw.get("code_api_token") or "").strip()
    if code_url and not (code_api_url and code_api_token):
        code_api_url, code_api_token = parse_code_url(code_url)
    auth_type = str(raw.get("auth_type") or "").strip().lower()
    if not auth_type:
        auth_type = "password" if password else "email_otp"
    if auth_type not in ("password", "email_otp"):
        raise ValueError(f"第 {idx} 条 auth_type 非法: {auth_type}")
    if auth_type == "password" and not password:
        raise ValueError(f"第 {idx} 条为 password 模式但缺少 password")
    label = str(raw.get("label") or "").strip()
    if not label and "@" in identifier:
        label = identifier.split("@", 1)[0]
    payload: dict = {
        "label": label or identifier,
        "auth_type": auth_type,
        "identifier": identifier,
        "auto_relogin": parse_bool(raw.get("auto_relogin"), True),
    }
    if password:
        payload["password"] = password
    if totp:
        payload["totp_secret"] = totp
    if onemail_base:
        payload["onemail_base"] = onemail_base
    if onemail_jwt:
        payload["onemail_jwt"] = onemail_jwt
    if code_api_url and code_api_token:
        payload["code_api_url"] = code_api_url
        payload["code_api_token"] = code_api_token
    if raw.get("region"):
        payload["region"] = str(raw["region"]).strip()
    if raw.get("region_strict") not in (None, ""):
        payload["region_strict"] = parse_bool(raw["region_strict"], False)
    if raw.get("egress"):
        payload["egress"] = str(raw["egress"]).strip()
    proxy_server = str(raw.get("proxy_server") or "").strip()
    if proxy_server:
        proxy: dict = {"server": proxy_server}
        if raw.get("proxy_username"):
            proxy["username"] = str(raw["proxy_username"]).strip()
        if raw.get("proxy_password"):
            proxy["password"] = str(raw["proxy_password"])
        payload["proxy"] = proxy
    return identifier, payload


def load_state(state_path: Path) -> dict[str, dict]:
    state: dict[str, dict] = {}
    if not state_path.exists():
        return state
    for line in state_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except json.JSONDecodeError:
            continue
        h = rec.get("id_hash")
        if h:
            state[h] = rec
    return state


def append_state(state_path: Path, rec: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(state_path), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.write(fd, (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(state_path, 0o600)
    except OSError:
        pass


def http_json(method: str, url: str, api_key: str, body: dict | None = None,
              timeout: int = 180) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {api_key}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"detail": raw[:300]}
        return exc.code, parsed


def preflight_tetherpool(base: str, api_key: str) -> None:
    code, data = http_json("GET", f"{base}/admin/tetherpool/status", api_key, timeout=15)
    if code != 200:
        raise RuntimeError(f"TetherPool 状态检查失败 (HTTP {code}): {str(data)[:180]}")
    if data.get("enabled") and not data.get("control_plane_alive"):
        endpoints = data.get("endpoints") or []
        if not any(ep.get("alive") for ep in endpoints):
            raise RuntimeError("TetherPool 已启用但无存活控制面，已中止批量导入以防直连风险")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Serial resumable Muse account batch importer")
    p.add_argument("--base", default=os.environ.get("MUSE2API_BASE", "http://127.0.0.1:18610"))
    p.add_argument("--input", required=True, help="CSV or JSONL account list")
    p.add_argument("--state", default="", help="Resumable JSONL state file (chmod 0600, secret-free)")
    p.add_argument("--delay", type=float, default=8.0, help="Seconds between serial account imports")
    p.add_argument("--timeout", type=int, default=180, help="HTTP timeout per account (seconds)")
    p.add_argument("--limit", type=int, default=0, help="Max pending accounts to process (0 = all)")
    p.add_argument("--retry-failed", action="store_true", help="Retry previously failed accounts")
    p.add_argument("--retry-manual", action="store_true", help="Retry accounts marked needs_manual")
    p.add_argument("--no-preflight", action="store_true", help="Skip TetherPool health preflight")
    p.add_argument("--dry-run", action="store_true", help="Validate input and print plan without calling server")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    in_path = Path(args.input).expanduser().resolve()
    if not in_path.is_file():
        print(f"输入文件不存在: {in_path}", file=sys.stderr)
        return 2
    state_path = Path(args.state).expanduser().resolve() if args.state else Path(f"{in_path}.state.jsonl")
    base = args.base.rstrip("/")
    api_key = os.environ.get("MUSE2API_KEY", "").strip()

    raw_rows = load_rows(in_path)
    items: list[tuple[str, str, dict]] = []
    seen_hashes: set[str] = set()
    for idx, r in enumerate(raw_rows, 1):
        ident, payload = normalize_row(r, idx)
        h = id_hash(ident)
        if h in seen_hashes:
            print(f"[SKIP-INPUT-DUP] #{idx} {mask_identifier(ident)}")
            continue
        seen_hashes.add(h)
        items.append((h, ident, payload))

    prev = load_state(state_path)
    skip_statuses = {"ok", "duplicate"}
    if not args.retry_failed:
        skip_statuses.add("failed")
    if not args.retry_manual:
        skip_statuses.add("needs_manual")

    todo = [(h, ident, payload) for (h, ident, payload) in items if (prev.get(h) or {}).get("status") not in skip_statuses]
    if args.limit and args.limit > 0:
        todo = todo[:args.limit]

    print(f"总计={len(items)} 历史已跳过={len(items) - len(todo)} 本轮待处理={len(todo)} state={state_path}")
    if args.dry_run:
        for i, (h, ident, payload) in enumerate(todo, 1):
            print(f"  [{i}/{len(todo)}] {mask_identifier(ident)} auth_type={payload['auth_type']} "
                  f"label={payload['label']} has_code_api={bool(payload.get('code_api_token'))} "
                  f"has_jwt={bool(payload.get('onemail_jwt'))} "
                  f"has_pw={bool(payload.get('password'))} has_totp={bool(payload.get('totp_secret'))}")
        return 0

    if not api_key:
        print("请通过环境变量 MUSE2API_KEY 提供管理 Key", file=sys.stderr)
        return 2
    if not todo:
        return 0
    if not args.no_preflight:
        preflight_tetherpool(base, api_key)

    counts = {"ok": 0, "duplicate": 0, "needs_manual": 0, "failed": 0}
    for i, (h, ident, payload) in enumerate(todo, 1):
        masked = mask_identifier(ident)
        print(f"[{i}/{len(todo)}] 导入 {masked} ({payload['auth_type']})...", flush=True)
        t0 = time.monotonic()
        try:
            code, data = http_json(
                "POST",
                f"{base}/admin/accounts/create-with-login",
                api_key,
                payload,
                timeout=args.timeout,
            )
        except Exception as exc:  # noqa: BLE001
            code, data = 0, {"detail": f"{type(exc).__name__}: {str(exc)[:160]}"}
        elapsed = round(time.monotonic() - t0, 1)

        if code == 200:
            login = data.get("login") or {}
            acc = data.get("account") or {}
            aid = acc.get("id") or ""
            binding = acc.get("binding") or {}
            node = binding.get("node_id") or binding.get("node_name") or ""
            region = binding.get("region") or ""
            if login.get("ok"):
                status, stage, err = "ok", "verified", ""
            elif login.get("needs_manual"):
                status, stage, err = "needs_manual", str(login.get("stage") or ""), str(login.get("error") or "")
            else:
                status, stage, err = "failed", str(login.get("stage") or ""), str(login.get("error") or "")
            rec = {
                "id_hash": h,
                "identifier_masked": masked,
                "status": status,
                "http": code,
                "account_id": aid,
                "stage": stage,
                "error": err[:240],
                "node": node,
                "region": region,
                "elapsed_s": elapsed,
                "ts": int(time.time()),
            }
        elif code == 409:
            status = "duplicate"
            detail = data.get("detail") if isinstance(data, dict) else str(data)
            rec = {
                "id_hash": h,
                "identifier_masked": masked,
                "status": status,
                "http": code,
                "account_id": "",
                "stage": "duplicate",
                "error": str(detail)[:240],
                "elapsed_s": elapsed,
                "ts": int(time.time()),
            }
        else:
            status = "failed"
            detail = data.get("detail") if isinstance(data, dict) else str(data)
            rec = {
                "id_hash": h,
                "identifier_masked": masked,
                "status": status,
                "http": code,
                "account_id": "",
                "stage": f"http_{code}",
                "error": str(detail)[:240],
                "elapsed_s": elapsed,
                "ts": int(time.time()),
            }

        counts[status] += 1
        append_state(state_path, rec)
        extra = f" aid={rec['account_id']}" if rec.get("account_id") else ""
        if rec.get("node"):
            extra += f" node={rec['node']}({rec.get('region', '')})"
        if rec.get("error"):
            extra += f" msg={rec['error']}"
        print(f"  -> {status} ({elapsed}s){extra}", flush=True)

        if i < len(todo) and args.delay > 0:
            time.sleep(args.delay)

    print(f"完成汇总: {counts}")
    return 0 if counts["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
