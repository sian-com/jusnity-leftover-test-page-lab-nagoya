"""教材用の架空ボランティア登録ポータル（solution：多層修正済みの構成）。

実在のシステムの再現ではありません。データはすべて架空です。
修正の要点：
  1. コード層：開発時の動作確認用ページ（/portal/member/）を本番のアプリから取り除いた
  2. 構成層：入口（gateway/nginx.conf）が公開パスだけを転送し、アプリ直通ポートを閉じた（docker-compose.yml）
  3. 権限層：個人情報を出す画面で「ログイン済みか」に加えて「誰に見せてよいか」を毎回確かめ、既定は拒否
  4. 運用層：個人情報を出す画面の許可・拒否を、値を含めずに access_audit_logs へ記録する
"""
import hashlib
import html
import logging
import os
import secrets
from typing import Optional
from urllib.parse import parse_qs

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from psycopg.rows import dict_row

DATABASE_URL = os.environ["DATABASE_URL"]
SERVICE_ID = "jusnity-volunteer-portal-lab"
VARIANT = "hardened-solution"
SESSION_COOKIE = "lab_session"
SESSION_HOURS = 8
MAX_FORM_BYTES = 4096

logger = logging.getLogger("portal_app")
# API 仕様書の自動公開も本番では切る
app = FastAPI(title="Demo Volunteer Portal (lab)", docs_url=None, redoc_url=None, openapi_url=None)

MYPAGE_COLUMNS = [("display_name", "氏名"), ("email", "メールアドレス"), ("phone", "電話番号"), ("activity_area", "活動希望地区")]
ROSTER_COLUMNS = [("account_id", "登録番号"), ("display_name", "氏名"), ("email", "メールアドレス"), ("phone", "電話番号"), ("activity_area", "活動希望地区")]

DENIED_RESPONSES = {
    "denied_unauthenticated": (401, "authentication_required"),
    "denied_forbidden": (403, "forbidden"),
}


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    # 応答がアプリから来たことを示す目印（演習の検査で、入口がどのパスをアプリへ渡したかを見分けるのに使う）
    response.headers["X-Lab-Upstream"] = "portal-api"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/portal/"):
        # 個人情報を含む画面はブラウザや中継のキャッシュに残さない
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(psycopg.Error)
async def handle_db_error(_request: Request, exc: psycopg.Error):
    logger.error("database error: sqlstate=%s", getattr(exc, "sqlstate", "unknown"))
    return JSONResponse(status_code=500, content={"detail": "internal_server_error"})


def get_conn() -> psycopg.Connection:
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def current_account(conn: psycopg.Connection, request: Request) -> Optional[dict]:
    token = request.cookies.get(SESSION_COOKIE)
    if not token or len(token) > 128:
        return None
    return conn.execute(
        """
        SELECT a.account_id, a.role, a.display_name, a.email, a.phone, a.activity_area
        FROM portal_sessions s
        JOIN portal_accounts a ON a.account_id = s.account_id
        WHERE s.session_hash = %s AND s.expires_at > now()
        """,
        (hash_token(token),),
    ).fetchone()


def authorize(account: Optional[dict], required_role: Optional[str]) -> str:
    """誰に見せてよいかを判定する。条件に当てはまらなければ拒否（既定は拒否）。"""
    if account is None:
        return "denied_unauthenticated"
    if required_role is not None and account["role"] != required_role:
        return "denied_forbidden"
    return "allowed"


def record_audit(conn, actor_id, endpoint_kind, decision, returned_count) -> None:
    # 誰が・どの画面を・許可か拒否か・何件返したかだけを残す（メールアドレス等の値やセッションの値は残さない）
    conn.execute(
        "INSERT INTO access_audit_logs (actor_account_id, endpoint_kind, decision, returned_count) VALUES (%s, %s, %s, %s)",
        (actor_id, endpoint_kind, decision, returned_count),
    )


def denied_response(decision: str) -> JSONResponse:
    status, detail = DENIED_RESPONSES[decision]
    return JSONResponse(status_code=status, content={"detail": detail})


def render_page(title: str, inner_html: str) -> str:
    return (
        "<!doctype html><html lang='ja'><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title></head><body>"
        f"<h1>{html.escape(title)}</h1>{inner_html}</body></html>"
    )


def render_table(rows: list[dict], columns: list[tuple[str, str]]) -> str:
    head = "".join(f"<th>{html.escape(label)}</th>" for _, label in columns)
    body = "".join(
        "<tr>" + "".join(f"<td>{html.escape(str(r[key]))}</td>" for key, _ in columns) + "</tr>"
        for r in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


@app.get("/ready")
def ready():
    with get_conn() as conn:
        cnt = conn.execute("SELECT count(*) AS cnt FROM portal_accounts WHERE role = 'registrant'").fetchone()["cnt"]
    return {"status": "ok", "service": SERVICE_ID, "variant": VARIANT, "registrants_seeded": cnt}


@app.get("/", response_class=HTMLResponse)
def top_page():
    return render_page("ボランティア登録ポータル（デモ）", "<p><a href='/portal/member/login'>登録者ログイン</a></p>")


@app.get("/portal/member/login", response_class=HTMLResponse)
def login_form():
    form = (
        "<form method='post' action='/portal/member/login'>"
        "<label>メールアドレス <input type='email' name='email' required></label> "
        "<label>パスワード <input type='password' name='password' required></label> "
        "<button type='submit'>ログイン</button></form>"
    )
    return render_page("登録者ログイン", form)


@app.post("/portal/member/login")
async def login(request: Request):
    raw = await request.body()
    if len(raw) > MAX_FORM_BYTES:
        return JSONResponse(status_code=413, content={"detail": "payload_too_large"})
    form = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
    email = (form.get("email") or [""])[0].strip()
    password = (form.get("password") or [""])[0]
    if not email or not password or len(email) > 254 or len(password) > 128:
        return JSONResponse(status_code=401, content={"detail": "invalid_credentials"})
    with get_conn() as conn:
        row = conn.execute(
            "SELECT account_id FROM portal_accounts WHERE email = %s AND password_hash = crypt(%s, password_hash)",
            (email, password),
        ).fetchone()
        if row is None:
            return JSONResponse(status_code=401, content={"detail": "invalid_credentials"})
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO portal_sessions (session_hash, account_id, expires_at) "
            "VALUES (%s, %s, now() + make_interval(hours => %s))",
            (hash_token(token), row["account_id"], SESSION_HOURS),
        )
    response = RedirectResponse("/portal/member/mypage", status_code=303)
    # 本番（HTTPS）では secure=True も付ける。演習は 127.0.0.1 の HTTP のため付けていない
    response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax", path="/", max_age=SESSION_HOURS * 3600)
    return response


@app.post("/portal/member/logout")
def logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if token and len(token) <= 128:
        with get_conn() as conn:
            conn.execute("DELETE FROM portal_sessions WHERE session_hash = %s", (hash_token(token),))
    response = RedirectResponse("/portal/member/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@app.get("/portal/member/mypage", response_class=HTMLResponse)
def mypage(request: Request):
    with get_conn() as conn:
        account = current_account(conn, request)
        decision = authorize(account, None)
        actor_id = account["account_id"] if account else None
        if decision != "allowed":
            record_audit(conn, actor_id, "member_mypage", decision, 0)
            return denied_response(decision)
        # 本人の情報だけを返す（ほかの登録者を指定する入力は受け取らない）
        record_audit(conn, actor_id, "member_mypage", "allowed", 1)
    return render_page("マイページ", render_table([account], MYPAGE_COLUMNS))


@app.get("/portal/staff/registrants", response_class=HTMLResponse)
def staff_registrants(request: Request):
    with get_conn() as conn:
        account = current_account(conn, request)
        decision = authorize(account, "staff")
        actor_id = account["account_id"] if account else None
        if decision != "allowed":
            record_audit(conn, actor_id, "staff_registrants", decision, 0)
            return denied_response(decision)
        rows = conn.execute(
            "SELECT account_id, display_name, email, phone, activity_area "
            "FROM portal_accounts WHERE role = 'registrant' ORDER BY account_id"
        ).fetchall()
        record_audit(conn, actor_id, "staff_registrants", "allowed", len(rows))
    return render_page("登録者一覧（事務局用）", render_table(rows, ROSTER_COLUMNS))


# 開発時の動作確認用ページ（/portal/member/）は本番のアプリから削除した。
# 開発中に確認用の画面が要るときは、本番の構成に含まれない別のアプリ・別の起動設定に置き、
# 公開前の点検（scripts/verify_fixed.sh）で「公開パス以外が 404 になること」を確かめる。
