"""教材用の架空ボランティア登録ポータル（main：脆弱性のある構成）。

実在のシステムの再現ではありません。公表された構造（開発時の動作確認用ページの残存、
ログイン用URLから一部を削ったURLでの到達、ログイン済みかだけの確認）を、
教材として最小構成で作ったものです。データはすべて架空です。
"""
import hashlib
import html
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
VARIANT = "vulnerable-main"
SESSION_COOKIE = "lab_session"
SESSION_HOURS = 8
MAX_FORM_BYTES = 4096

app = FastAPI(title="Demo Volunteer Portal (lab)")

MYPAGE_COLUMNS = [("display_name", "氏名"), ("email", "メールアドレス"), ("phone", "電話番号"), ("activity_area", "活動希望地区")]
ROSTER_COLUMNS = [("account_id", "登録番号"), ("display_name", "氏名"), ("email", "メールアドレス"), ("phone", "電話番号"), ("activity_area", "活動希望地区")]
DEVCHECK_COLUMNS = [("account_id", "登録番号"), ("display_name", "氏名"), ("email", "メールアドレス"), ("registered_at", "登録日時")]


@app.middleware("http")
async def mark_upstream(request: Request, call_next):
    # 応答がアプリから来たことを示す目印（演習の検査で、入口がどのパスをアプリへ渡したかを見分けるのに使う）
    response = await call_next(request)
    response.headers["X-Lab-Upstream"] = "portal-api"
    return response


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


def unauthenticated() -> JSONResponse:
    return JSONResponse(status_code=401, content={"detail": "authentication_required"})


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
    if account is None:
        return unauthenticated()
    return render_page("マイページ", render_table([account], MYPAGE_COLUMNS))


@app.get("/portal/staff/registrants", response_class=HTMLResponse)
def staff_registrants(request: Request):
    with get_conn() as conn:
        # ログイン済みかだけを確かめている（事務局の担当者かどうか＝誰に見せてよいかは確かめていない）
        account = current_account(conn, request)
        if account is None:
            return unauthenticated()
        rows = conn.execute(
            "SELECT account_id, display_name, email, phone, activity_area "
            "FROM portal_accounts WHERE role = 'registrant' ORDER BY account_id"
        ).fetchall()
    return render_page("登録者一覧（事務局用）", render_table(rows, ROSTER_COLUMNS))


# ---------------------------------------------------------------------------
# 開発時の動作確認用ページ（登録処理の確認に使ったものが、本番の構成にも残っている）
# 画面からはリンクされていないが、ログイン用URL /portal/member/login から
# 末尾の login を削った /portal/member/ で開ける。ログイン済みかだけを確かめ、
# 誰がログインしていても登録者全員の情報を表示する。
# ---------------------------------------------------------------------------
@app.get("/portal/member/", response_class=HTMLResponse)
def devcheck_registrants(request: Request):
    with get_conn() as conn:
        account = current_account(conn, request)
        if account is None:
            return unauthenticated()
        rows = conn.execute(
            "SELECT account_id, display_name, email, registered_at "
            "FROM portal_accounts WHERE role = 'registrant' ORDER BY account_id"
        ).fetchall()
    inner = "<p>登録処理の動作確認用（開発用）</p>" + render_table(rows, DEVCHECK_COLUMNS)
    return render_page("動作確認用ページ", inner)
