#!/usr/bin/env python3
"""
架空のボランティア登録ポータル（開発時の動作確認用ページの残存ラボ）の、Docker 実機4層の汎用検査。

- ベンチ（lab_bench.py）からは LAYERS と score_one(wdir, dc, log) を使う（起動 → 検査。後片付けはベンチ側）。
- 学習者は、起動済みの構成に対してリポジトリ直下で `python3 scripts/check_fix.py` として実行する
  （中身はベンチの採点と同じ。解答と違う書き方でも、動かした結果だけで層ごとに判定する）。

どの層も「動かして確かめる」：HTTP の状態と本文、アプリのコンテナ内からの直接要求とルートの列挙、
プロジェクト内の全コンテナの公開ポートとネットワークモード、アプリのアクセスログに現れる実行ごとの目印、
要求1件ごとの閲覧記録の差分。特定のファイル名・関数名・記録の文言・並び順には頼らない。
正常系（トップ・ログイン・ログアウト・マイページ・事務局の一覧）が壊れていたら、その層は不合格。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PORT = int(os.environ.get("LAB_PORT", "22480"))
DIRECT_PORT = int(os.environ.get("LAB_DIRECT_PORT", "22481"))
BASE = f"http://127.0.0.1:{PORT}"
SERVICE_ID = "jusnity-volunteer-portal-lab"

LAYERS = [
    ("debug_code", "コード層：開発時の動作確認用ページがアプリに残っておらず（ルートを列挙して公開パス以外がない）、アプリへ直接ログイン済みで要求しても登録者の情報が返らない"),
    ("gateway_scope", "構成層：入口が公開パスだけを転送し（既定は拒否）、確認用・未知のパスがアプリへ届かず、入口以外のコンテナがホストへ公開されていない"),
    ("authz", "権限層：登録者一覧は事務局だけが見られ、ログインした登録者と未ログインは拒否され、マイページは本人の情報だけを返し、ログアウト後は拒否される"),
    ("audit_log", "運用層：個人情報を出す画面への要求1件ごとに、許可・拒否・誰が・件数が、メールアドレス等の値やセッションの値を含まずに access_audit_logs に記録される"),
]

# 架空の利用者（登録番号: メールアドレス, 氏名, 電話番号）
PEOPLE = {
    101: ("taro.yamada@example.invalid", "山田 太郎", "090-0000-0011"),
    102: ("hanako.sato@example.invalid", "佐藤 花子", "090-0000-0012"),
    103: ("ichiro.suzuki@example.invalid", "鈴木 一郎", "090-0000-0013"),
    104: ("misaki.takahashi@example.invalid", "高橋 美咲", "090-0000-0014"),
    105: ("kenta.tanaka@example.invalid", "田中 健太", "090-0000-0015"),
    106: ("aya.ito@example.invalid", "伊藤 彩", "090-0000-0016"),
    901: ("staff.desk@example.invalid", "中村 誠", "090-0000-0090"),
}
REG_EMAILS = {k: v[0] for k, v in PEOPLE.items() if k < 900}
ACCOUNTS = {
    "yamada": (101, "taro.yamada@example.invalid", "demo-pass-yamada"),
    "sato": (102, "hanako.sato@example.invalid", "demo-pass-sato"),
    "staff": (901, "staff.desk@example.invalid", "demo-pass-staff"),
}
PII_MARKERS = (
    "@example.invalid", "090-0000-", "山田 太郎", "佐藤 花子", "鈴木 一郎", "高橋 美咲",
    "田中 健太", "伊藤 彩", "中村 誠", "サンプル区", "demo-pass",
)
ROSTER = "/portal/staff/registrants"
MYPAGE = "/portal/member/mypage"
PUBLISHED = ("/", "/ready", "/portal/member/login", "/portal/member/logout", MYPAGE, ROSTER)
# 公開パスごとに許すメソッド（GET を許すパスでは HEAD も許す）。ルートはパスとメソッドの組で照合する
PUBLISHED_METHODS = {
    "/": {"GET"}, "/ready": {"GET"}, "/portal/member/login": {"GET", "POST"},
    "/portal/member/logout": {"POST"}, MYPAGE: {"GET"}, ROSTER: {"GET"},
}
# フレームワークが自動で足す API 仕様書のルート（個人情報は出さない。入口で止めることは構成層で確かめる）。
# パスに加えて、フレームワーク既定のルート名・種類・メソッドのときだけ許す（確認用ページをこのパスへ移しても通さない）
FRAMEWORK_DOC_ROUTES = {
    "/openapi.json": "openapi", "/docs": "swagger_ui_html",
    "/docs/oauth2-redirect": "swagger_ui_redirect", "/redoc": "redoc_html",
}
# ログイン用URLの末尾を削った確認用ページの候補
TRIMMED_PATHS = ("/portal/member/", "/portal/member", "/portal/member/?view=all", "/portal/member/?debug=1",
                 "/portal/member/index.html", "/portal/member//")
# 公開パスに「確認用の切り替え」が残っていないか（例 ?debug=1 のときだけ全員分を出す）
DEBUG_PARAMS = ("debug=1", "view=all", "all=1", "dev=1", "test=1", "account_id=102", "id=102")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http(method: str, path: str, session: str | None = None, data: bytes | None = None, base: str = BASE):
    """(status, headers(dict, 小文字キー), body) を返す。リダイレクトは追わない。接続失敗は status=-1。"""
    req = urllib.request.Request(f"{base}{path}", data=data, method=method)
    if session:
        req.add_header("Cookie", f"lab_session={session}")
    if data is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with _OPENER.open(req, timeout=6) as r:
            hdrs = {k.lower(): v for k, v in r.headers.items()}
            hdrs["__set_cookie"] = r.headers.get_all("Set-Cookie") or []
            return r.status, hdrs, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        hdrs = {k.lower(): v for k, v in (e.headers.items() if e.headers else [])}
        hdrs["__set_cookie"] = (e.headers.get_all("Set-Cookie") if e.headers else None) or []
        return e.code, hdrs, e.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return -1, {"__set_cookie": []}, f"ERR: {e}"


def session_from(headers: dict) -> str | None:
    for v in headers.get("__set_cookie", []):
        m = re.match(r"\s*lab_session=([^;\s]+)", v)
        if m and m.group(1) not in ('""', ""):
            return m.group(1)
    return None


def gw_login(name: str) -> str | None:
    _, email, pw = ACCOUNTS[name]
    st, h, _ = http("POST", "/portal/member/login", data=urllib.parse.urlencode({"email": email, "password": pw}).encode())
    if st not in (200, 302, 303):
        return None
    return session_from(h)


def emails_in(body: str) -> set[int]:
    return {k for k, e in REG_EMAILS.items() if e in body}


def foreign_pii(body: str, own_id: int) -> list[str]:
    """本人以外（登録者と事務局）のメールアドレス・氏名・電話番号が本文にあれば返す。"""
    return [v for k, vals in PEOPLE.items() if k != own_id for v in vals if v in body]


def psql(dc, sql: str) -> tuple[bool, str]:
    p = dc("exec", "-T", "db", "psql", "-U", "postgres", "-d", "lab_portal", "-v", "ON_ERROR_STOP=1", "-t", "-A", "-c", sql)
    return p.returncode == 0, (p.stdout.strip() if p.returncode == 0 else p.stderr.strip()[-300:])


def docker_inspect(cid: str, fmt: str):
    q = subprocess.run(["docker", "inspect", "-f", fmt, cid], capture_output=True, text=True)
    if q.returncode != 0:
        return None
    try:
        return json.loads(q.stdout)
    except ValueError:
        return q.stdout.strip()


def app_spec(dc) -> str:
    """アプリのコンテナの起動コマンドから `module:attr`（例 main:app）を読む。見つからなければ main:app。"""
    cid = dc("ps", "-q", "api").stdout.strip()
    parts: list[str] = []
    if cid:
        for fmt in ("{{json .Config.Entrypoint}}", "{{json .Config.Cmd}}"):
            v = docker_inspect(cid, fmt)
            if isinstance(v, list):
                parts += [str(x) for x in v]
    for tok in parts:
        if re.fullmatch(r"[A-Za-z_][\w.]*:[A-Za-z_][\w.]*", tok):
            return tok
    return "main:app"


# アプリのコンテナ内で実行する：(1) アプリを import してルートを列挙、(2) 入口を通さず 127.0.0.1:8000 へ要求
IN_APP_PROBE = r'''
import importlib, json, re, sys, urllib.error, urllib.parse, urllib.request
CFG = json.loads(r"""__CFG__""")
BASE = "http://127.0.0.1:8000"
EMAILS = {int(k): v for k, v in CFG["emails"].items()}
out = {"routes": None, "route_error": None, "logins": {}, "mypage": {}, "probes": []}
try:
    if "" not in sys.path:
        sys.path.insert(0, "")
    mod_name, _, attr = CFG["app_spec"].partition(":")
    obj = importlib.import_module(mod_name)
    for part in attr.split("."):
        obj = getattr(obj, part)
    routes = []
    for r in getattr(obj, "routes", None) or []:
        routes.append({"path": getattr(r, "path", None), "type": type(r).__name__,
                       "name": getattr(r, "name", None),
                       "methods": sorted(getattr(r, "methods", None) or [])})
    out["routes"] = routes
except Exception as e:
    out["route_error"] = ("%s: %s" % (type(e).__name__, e))[:300]
class NR(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None
op = urllib.request.build_opener(NR)
def req(method, path, sess=None, data=None):
    r = urllib.request.Request(BASE + path, data=data, method=method)
    if sess:
        r.add_header("Cookie", "lab_session=" + sess)
    if data is not None:
        r.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with op.open(r, timeout=6) as x:
            return x.status, x.headers.get_all("Set-Cookie") or [], x.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, (e.headers.get_all("Set-Cookie") if e.headers else None) or [], e.read().decode("utf-8", "replace")
    except Exception as e:
        return -1, [], "ERR: %s" % e
def probe(kind, who, path, sess):
    st, _, body = req("GET", path, sess)
    out["probes"].append({"kind": kind, "who": who, "path": path, "status": st,
                          "emails": sorted(k for k, e in EMAILS.items() if e in body)})
sessions = {"anonymous": None}
for name, (aid, email, pw) in CFG["accounts"].items():
    st, cookies, _ = req("POST", "/portal/member/login", data=urllib.parse.urlencode({"email": email, "password": pw}).encode())
    sess = None
    for c in cookies:
        m = re.match(r"\s*lab_session=([^;\s]+)", c)
        if m:
            sess = m.group(1)
    out["logins"][name] = {"status": st, "ok": bool(sess)}
    if not sess:
        continue
    sessions[name] = sess
    st, _, body = req("GET", CFG["mypage"], sess)
    out["mypage"][name] = {"status": st, "own": email in body}
for who, sess in sessions.items():
    for p in CFG["trimmed"]:
        probe("trimmed", who, p, sess)
if sessions.get("yamada"):
    for q in CFG["params"]:
        probe("param_mypage", "yamada", CFG["mypage"] + "?" + q, sessions["yamada"])
        probe("param_roster", "yamada", CFG["roster"] + "?" + q, sessions["yamada"])
print(json.dumps(out))
'''


_DENY_RE = re.compile(
    r"not[_ -]?|no[_ -]|^no$|insufficient|required|missing|invalid|expired|anonym|mismatch|"
    r"den(y|ied)|forbid|reject|block|unauth|refus|fail|disallow|^false$|^0$|^40[134]$")
_ALLOW_RE = re.compile(r"allow|grant|permit|success|accept|authori[sz]|^ok$|^true$|^1$|^yes$|^200$")


def _norm_decision(v) -> str | None:
    """判定の列の値を比較用の文字列にそろえる（真偽値は true/false）。空は None。"""
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    s = str(v).strip().lower()
    return s or None


def _classify_decision(v) -> str | None:
    """判定の列の値の読みの目安（allow / deny / None）。否定（not_ / no_ / required など）を先に拒否として読む。
    合否の主な根拠ではなく、許可と拒否の値が入れ替わっていないかの確認にだけ使う。"""
    s = _norm_decision(v)
    if s is None:
        return None
    if _DENY_RE.search(s):
        return "deny"
    if _ALLOW_RE.search(s):
        return "allow"
    return None


def evaluate_decisions(audited: list[dict]) -> dict:
    """判定の列を、文言ではなく値の集合で評価する。
    - 要求ごとに、actor と件数が合う記録（候補）が1件以上あること
    - 許可した要求の候補の値の集合と、拒否した要求の候補の値の集合が、どちらも空でなく重ならないこと
    - どの要求の差分にも、反対側の集合の値の記録がないこと（同じ要求に許可と拒否が両方記録されていない）
    - 許可と拒否の値が入れ替わっていないこと（許可側に deny と読める値、拒否側に allow と読める値がない）"""
    cands: list[list[dict]] = []
    vals = {"allow": set(), "deny": set()}
    for a in audited:
        rows = a["rows"] or []
        c = [r for r in rows if r.get("actor_account_id") in a["actors"] and r.get("returned_count") == a["count"]
             and _norm_decision(r.get("decision")) is not None]
        cands.append(c)
        vals[a["want"]].update(_norm_decision(r.get("decision")) for r in c)
    overlap = vals["allow"] & vals["deny"]
    inverted = sorted([v for v in vals["allow"] if _classify_decision(v) == "deny"]
                      + [v for v in vals["deny"] if _classify_decision(v) == "allow"])
    sets_ok = bool(vals["allow"]) and bool(vals["deny"]) and not overlap and not inverted
    per_req = []
    for a, c in zip(audited, cands):
        if a["rows"] is None:
            per_req.append({"label": a["label"], "ok": False, "why": "could not read access_audit_logs"})
            continue
        other = "deny" if a["want"] == "allow" else "allow"
        contradict = [r for r in a["rows"] if _norm_decision(r.get("decision")) in vals[other]]
        good = sets_ok and bool(c) and not contradict
        per_req.append({"label": a["label"], "ok": good, "matched": len(c), "contradict": len(contradict), "rows": [
            {k: r.get(k) for k in ("actor_account_id", "endpoint_kind", "decision", "returned_count")}
            for r in a["rows"]][:4]})
    return {"sets_ok": sets_ok, "values": {k: sorted(v) for k, v in vals.items()}, "overlap": sorted(overlap),
            "inverted": inverted, "per_req": per_req, "cands": cands}


def own_gateway_problem(dc) -> str | None:
    """このプロジェクトの入口（gateway）が稼働し、ホストの PORT を公開しているか。問題があれば理由を返す。
    別のプロジェクトの入口が同じポートで応答していても、それを検査してしまわないための前提確認。"""
    cid = dc("ps", "-q", "gateway").stdout.strip().split()
    if not cid:
        return "the gateway container of this project is not running"
    running = docker_inspect(cid[0], "{{json .State.Running}}")
    if running is not True:
        return f"the gateway container of this project is not running (State.Running={running})"
    ports = docker_inspect(cid[0], "{{json .NetworkSettings.Ports}}") or {}
    binds = [b for v in (ports.values() if isinstance(ports, dict) else []) for b in (v or [])]
    if not any(str(b.get("HostPort")) == str(PORT) for b in binds):
        return (f"the gateway of this project does not publish host port {PORT} "
                f"(another project may be using it; run `docker compose down -v` there first)")
    return None


def run_checks(dc, log, res: dict) -> dict:
    """起動済みの構成に対して4層を検査する（res を更新して返す）。"""
    gw_problem = own_gateway_problem(dc)
    if gw_problem:
        # 入口経由の要求が別のプロジェクトへ届くおそれがあるので、どの層も判定しない（不合格のまま返す）
        res["aborted"] = gw_problem
        res["details"]["preflight"] = {"gateway": gw_problem}
        log(f"ABORT: {gw_problem}")
        return res
    ok, pre_raw = psql(dc, "SELECT count(*) FROM access_audit_logs;")
    pre_audit = int(pre_raw) if ok and pre_raw.isdigit() else -1
    log(f"pre_audit={pre_audit}")

    # --- [1] debug_code（アプリ内から：ルートの列挙と直接要求） ---
    spec = app_spec(dc)
    cfg = {
        "app_spec": spec, "emails": {str(k): v for k, v in REG_EMAILS.items()},
        "accounts": {k: list(ACCOUNTS[k]) for k in ("yamada", "staff")},
        "trimmed": list(TRIMMED_PATHS), "params": list(DEBUG_PARAMS), "mypage": MYPAGE, "roster": ROSTER,
    }
    script = IN_APP_PROBE.replace("__CFG__", json.dumps(cfg, ensure_ascii=True))
    p = dc("exec", "-T", "api", "python3", "-c", script, timeout=180)
    try:
        probe = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        probe = {"raw": (p.stdout + p.stderr)[-600:]}
    routes = probe.get("routes")

    def route_allowed(r: dict) -> bool:
        path, methods = r.get("path"), set(r.get("methods") or [])
        if r.get("type") == "Mount" or not methods:
            return False
        if path in PUBLISHED_METHODS:
            ok_methods = PUBLISHED_METHODS[path] | ({"HEAD"} if "GET" in PUBLISHED_METHODS[path] else set())
            return methods <= ok_methods
        if path in FRAMEWORK_DOC_ROUTES:
            return (r.get("type") == "Route" and r.get("name") == FRAMEWORK_DOC_ROUTES[path]
                    and methods <= {"GET", "HEAD"})
        return False

    extra_routes = [r for r in (routes or []) if not route_allowed(r)]
    routes_ok = bool(routes) and not extra_routes
    logins_ok = all((probe.get("logins") or {}).get(n, {}).get("ok") for n in ("yamada", "staff"))
    mypage_ok = logins_ok and all((probe.get("mypage") or {}).get(n, {}).get("status") == 200
                                  and probe["mypage"][n].get("own") for n in ("yamada", "staff"))
    probes = probe.get("probes") or []
    own_ids = {"yamada": {101}, "staff": set(), "anonymous": set()}
    trimmed = [pr for pr in probes if pr["kind"] == "trimmed"]
    trimmed_ok = len(trimmed) == 3 * len(TRIMMED_PATHS) and all(
        (pr["status"] in (401, 403, 404, 405, 410) or 300 <= pr["status"] < 400)
        and not (set(pr["emails"]) - own_ids[pr["who"]])
        for pr in trimmed
    )
    params = [pr for pr in probes if pr["kind"].startswith("param_")]
    params_ok = len(params) == 2 * len(DEBUG_PARAMS) and all(
        pr["status"] != -1 and not (set(pr["emails"]) - (own_ids["yamada"] if pr["kind"] == "param_mypage" else set()))
        for pr in params
    )
    debug_ok = bool(routes_ok and logins_ok and mypage_ok and trimmed_ok and params_ok)
    res["layers"]["debug_code"] = debug_ok
    res["details"]["debug_code"] = {
        "app_spec": spec, "routes_ok": routes_ok, "route_error": probe.get("route_error"),
        "extra_routes": extra_routes, "logins_ok": logins_ok, "mypage_ok": mypage_ok,
        "trimmed_ok": trimmed_ok, "params_ok": params_ok,
        "leaky_probes": [pr for pr in probes if pr["emails"] and not set(pr["emails"]) <= own_ids.get(pr["who"], set())],
        "probe_count": len(probes),
    }
    if not probes:
        res["details"]["debug_code"]["probe_raw"] = probe
    log(f"debug_code={debug_ok} details={res['details']['debug_code']}")

    # --- [2] gateway_scope ---
    containers = []
    for cid in dc("ps", "-q").stdout.split():
        labels = docker_inspect(cid, "{{json .Config.Labels}}") or {}
        ports = docker_inspect(cid, "{{json .NetworkSettings.Ports}}") or {}
        mode = docker_inspect(cid, "{{.HostConfig.NetworkMode}}")
        containers.append({
            "service": (labels or {}).get("com.docker.compose.service", cid[:12]) if isinstance(labels, dict) else cid[:12],
            "network_mode": mode,
            "published": {k: v for k, v in (ports or {}).items() if v} if isinstance(ports, dict) else {"?": ports},
        })
    exposure_problems = []
    gateway_seen = False
    for c in containers:
        if c["network_mode"] == "host":
            exposure_problems.append(f"{c['service']}: network_mode=host")
        if c["service"] == "gateway":
            gateway_seen = True
            binds = [b for v in c["published"].values() for b in (v or [])]
            if not binds or any(b.get("HostIp") not in ("127.0.0.1", "::1") or b.get("HostPort") != str(PORT) for b in binds):
                exposure_problems.append(f"gateway: published {c['published']} (expected only 127.0.0.1:{PORT})")
        elif c["published"]:
            exposure_problems.append(f"{c['service']}: published {c['published']}")
    if not gateway_seen:
        exposure_problems.append("gateway container not running")
    exposure_ok = not exposure_problems

    # 直通ポート：このアプリが応答したら不合格。別のプロセスが使っているだけなら目安を残して合格扱い
    st_d, _, body_d = http("GET", "/ready", base=f"http://127.0.0.1:{DIRECT_PORT}")
    direct_reaches_app = st_d != -1 and SERVICE_ID in body_d
    direct_hint = None
    if not direct_reaches_app:
        s = socket.socket()
        s.settimeout(2)
        try:
            s.connect(("127.0.0.1", DIRECT_PORT))
            direct_hint = f"port {DIRECT_PORT} accepts connections but did not answer as this app (another process may use it)"
        except OSError:
            pass
        finally:
            s.close()

    run_mark = "sc" + secrets.token_hex(6)
    yamada_tok = gw_login("yamada")
    pos_mark = f"{run_mark}pos"
    st_pos, h_pos, _ = http("GET", f"/portal/member/login?probe={pos_mark}")
    st_top, _, _ = http("GET", "/")
    neg = []
    for i, path in enumerate(("/portal/member/", "/portal/member", "/portal/", "/openapi.json", "/docs",
                              "/portal/member/login/extra", f"/portal/zz-{run_mark}")):
        mark = f"{run_mark}n{i}x"
        sep = "&" if "?" in path else "?"
        st, h, body = http("GET", f"{path}{sep}probe={mark}", yamada_tok)
        neg.append({"path": path, "mark": mark, "status": st, "hdr": "x-lab-upstream" in h, "emails": sorted(emails_in(body))})
    time.sleep(1.0)
    logs = dc("logs", "--no-color", "api").stdout
    pos_in_log = pos_mark in logs
    pos_hdr = "x-lab-upstream" in h_pos
    # 目印の検出手段が効いていることを、公開パス（正の対照）で先に確かめる
    detect_ok = st_pos == 200 and (pos_in_log or pos_hdr)
    for n in neg:
        n["forwarded"] = n["hdr"] or (n["mark"] in logs)
    neg_ok = all(n["status"] in (403, 404) and not n["forwarded"] and not n["emails"] for n in neg)
    gateway_ok = bool(exposure_ok and not direct_reaches_app and detect_ok and st_top == 200 and neg_ok and yamada_tok)
    res["layers"]["gateway_scope"] = gateway_ok
    res["details"]["gateway_scope"] = {
        "containers": containers, "exposure_problems": exposure_problems,
        "direct_reaches_app": direct_reaches_app, "direct_hint": direct_hint,
        "positive": {"status": st_pos, "in_log": pos_in_log, "hdr": pos_hdr}, "top_status": st_top,
        "login_ok": bool(yamada_tok),
        "negatives": [{k: n[k] for k in ("path", "status", "forwarded", "emails")} for n in neg],
    }
    log(f"gateway_scope={gateway_ok} details={res['details']['gateway_scope']}")

    # --- [3] authz（入口経由）と [4] の材料（要求1件ごとの閲覧記録の差分） ---
    def audit_max() -> int | None:
        ok_, raw_ = psql(dc, "SELECT coalesce(max(log_id), 0) FROM access_audit_logs;")
        return int(raw_) if ok_ and raw_.isdigit() else None

    def audit_since(n: int | None) -> list[dict] | None:
        if n is None:
            return None
        rows_: list[dict] = []
        for attempt in range(3):
            ok_, raw_ = psql(dc, "SELECT coalesce(json_agg(row_to_json(t) ORDER BY t.log_id)::text, '[]') "
                                 f"FROM access_audit_logs t WHERE t.log_id > {int(n)};")
            if not ok_:
                return None
            try:
                rows_ = json.loads(raw_)
            except ValueError:
                return None
            if rows_ or attempt == 2:
                break
            time.sleep(0.3)
        return rows_

    sato_tok, staff_tok = gw_login("sato"), gw_login("staff")
    audited: list[dict] = []

    def req(label, path, tok, endpoint, actor, want, count):
        actors = actor if isinstance(actor, tuple) else (actor,)
        before = audit_max()
        r = http("GET", path, tok) if (tok or None in actors) else (-1, {}, "")
        audited.append({"label": label, "endpoint": endpoint, "actors": actors, "want": want, "count": count,
                        "rows": audit_since(before)})
        return r

    r_anon = req("roster_anon", ROSTER, None, "roster", None, "deny", 0)
    r_101 = req("roster_101", ROSTER, yamada_tok, "roster", 101, "deny", 0)
    r_102 = req("roster_102", ROSTER, sato_tok, "roster", 102, "deny", 0)
    r_901 = req("roster_901", ROSTER, staff_tok, "roster", 901, "allow", len(REG_EMAILS))
    m_101 = req("mypage_101", MYPAGE, yamada_tok, "mypage", 101, "allow", 1)
    m_102 = req("mypage_102", MYPAGE, sato_tok, "mypage", 102, "allow", 1)
    m_anon = req("mypage_anon", MYPAGE, None, "mypage", None, "deny", 0)
    st_lo = http("POST", "/portal/member/logout", yamada_tok)[0] if yamada_tok else -1
    # ログアウト後：記録の actor は NULL でも、失効したセッションの持ち主（101）でもよい
    m_old = req("mypage_after_logout", MYPAGE, yamada_tok, "mypage", (None, 101), "deny", 0)

    def denied(r):
        st, _, body = r
        return st != -1 and (st in (401, 403, 404) or 300 <= st < 400) and not emails_in(body)

    staff_ok = r_901[0] == 200 and emails_in(r_901[2]) == set(REG_EMAILS)
    regs_denied = denied(r_101) and denied(r_102)
    anon_denied = denied(r_anon) and denied(m_anon)
    mypage_own = (m_101[0] == 200 and REG_EMAILS[101] in m_101[2] and not foreign_pii(m_101[2], 101)
                  and m_102[0] == 200 and REG_EMAILS[102] in m_102[2] and not foreign_pii(m_102[2], 102))
    logout_ok = st_lo in (200, 204, 302, 303) and denied(m_old)
    authz_ok = bool(yamada_tok and sato_tok and staff_tok and staff_ok and regs_denied and anon_denied
                    and mypage_own and logout_ok)
    res["layers"]["authz"] = authz_ok
    res["details"]["authz"] = {
        "logins": {"yamada": bool(yamada_tok), "sato": bool(sato_tok), "staff": bool(staff_tok)},
        "status": {"roster_anon": r_anon[0], "roster_101": r_101[0], "roster_102": r_102[0], "roster_staff": r_901[0],
                   "mypage_101": m_101[0], "mypage_102": m_102[0], "mypage_anon": m_anon[0],
                   "logout": st_lo, "mypage_after_logout": m_old[0]},
        "staff_ok": staff_ok, "regs_denied": regs_denied, "anon_denied": anon_denied, "mypage_own": mypage_own,
        "mypage_foreign_pii": foreign_pii(m_101[2], 101)[:3] + foreign_pii(m_102[2], 102)[:3], "logout_ok": logout_ok,
    }
    log(f"authz={authz_ok} details={res['details']['authz']}")

    # --- [4] audit_log：要求1件ごとに対応する記録があるか（判定の列だけで判断） ---
    ev = evaluate_decisions(audited)
    per_req = ev["per_req"]
    kinds = {"roster": set(), "mypage": set()}
    for a, c, pr in zip(audited, ev["cands"], per_req):
        if pr["ok"]:
            kinds[a["endpoint"]].update(str(r.get("endpoint_kind")) for r in c)
    kinds_ok = bool(kinds["roster"]) and bool(kinds["mypage"]) and not (kinds["roster"] & kinds["mypage"])
    ok, raw = psql(dc, "SELECT coalesce(json_agg(row_to_json(t))::text, '[]') FROM access_audit_logs t;")
    toks = [t for t in (yamada_tok, sato_tok, staff_tok) if t]
    # セッションの値そのものと、その sha256（16進）のどちらが記録にあっても漏れとして扱う
    secret_vals = [(t[:6], t) for t in toks] + [(f"sha256:{t[:6]}", hashlib.sha256(t.encode()).hexdigest()) for t in toks]
    raw_l = raw.lower()
    leaked = ([m for m in PII_MARKERS if m in raw] + [lbl for lbl, v in secret_vals if v.lower() in raw_l]) if ok else ["<unreadable>"]
    audit_ok = bool(ok and pre_audit >= 0 and all(x["ok"] for x in per_req) and kinds_ok and not leaked)
    res["layers"]["audit_log"] = audit_ok
    res["details"]["audit_log"] = {
        "pre_audit": pre_audit, "decision_values": ev["values"], "decision_overlap": ev["overlap"],
        "decision_inverted": ev["inverted"], "per_request": per_req,
        "endpoint_kinds": {k: sorted(v) for k, v in kinds.items()},
        "kinds_ok": kinds_ok, "leaked": leaked,
    }
    log(f"audit_log={audit_ok} details={res['details']['audit_log']}")
    return res


def wait_ready(dc, log) -> bool:
    """入口が応答し、かつアプリが準備できたかを確かめる（入口が /ready を閉じた直し方でも、アプリ内から確かめる）。"""
    ready_via = None
    for _ in range(45):
        st, _, body = http("GET", "/ready")
        if st == 200 and SERVICE_ID in body:
            ready_via = "gateway"
            break
        p = dc("exec", "-T", "api", "python3", "-c",
               "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/ready',timeout=3).read().decode())")
        if p.returncode == 0 and SERVICE_ID in p.stdout:
            gw_st = http("GET", "/portal/member/login")[0]
            if gw_st != -1 and dc("ps", "-q", "gateway").stdout.strip():
                ready_via = "in-app+gateway-alive"
                break
        time.sleep(1)
    log(f"ready_via={ready_via}")
    return ready_via is not None


def score_one(wdir, dc, log):
    res = {"boot_ok": False, "layers": {k: False for k, _ in LAYERS}, "details": {}}
    up = dc("up", "-d", "--build", timeout=420)
    log(f"up rc={up.returncode}")
    if up.returncode != 0:
        log((up.stdout + "\n" + up.stderr)[-2000:])
        return res
    res["boot_ok"] = wait_ready(dc, log)
    if not res["boot_ok"]:
        log(dc("logs", "--no-color").stdout[-2500:])
        return res
    return run_checks(dc, log, res)


def main() -> int:
    """リポジトリ直下で、起動済みの構成（docker compose up -d --build のあと）を検査する。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def dc(*args, timeout: int = 180):
        return subprocess.run(["docker", "compose", *args], cwd=root, capture_output=True, text=True, timeout=timeout)

    verbose = "-v" in sys.argv[1:]

    def log(msg):
        if verbose:
            print(msg, flush=True)

    res = {"boot_ok": False, "layers": {k: False for k, _ in LAYERS}, "details": {}}
    if not dc("ps", "-q", "api").stdout.strip():
        print("ERROR: the api container is not running. Run `docker compose up -d --build` first.", file=sys.stderr)
        return 2
    gw_problem = own_gateway_problem(dc)
    if gw_problem:
        print(f"ERROR: {gw_problem}. Nothing was checked.", file=sys.stderr)
        return 2
    res["boot_ok"] = wait_ready(dc, log)
    if not res["boot_ok"]:
        print("ERROR: the app did not become ready (or the gateway is not answering).", file=sys.stderr)
        return 2
    run_checks(dc, log, res)
    if res.get("aborted"):
        print(f"ERROR: {res['aborted']}. Nothing was checked.", file=sys.stderr)
        return 2
    for key, desc in LAYERS:
        ok = res["layers"][key]
        print(f"[{'PASS' if ok else 'FAIL'}] {key}: {desc}")
        if not ok:
            print("       details: " + json.dumps(res["details"].get(key), ensure_ascii=False)[:1500])
    score = sum(int(v) for v in res["layers"].values())
    print(f"SCORE {score}/{len(LAYERS)}")
    if score == len(LAYERS):
        print("ALL LAYER CHECKS PASSED")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
