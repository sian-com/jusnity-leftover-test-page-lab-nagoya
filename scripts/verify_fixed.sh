#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
PORT="${LAB_PORT:-22480}"
DIRECT_PORT="${LAB_DIRECT_PORT:-22481}"
BASE_URL="http://127.0.0.1:${PORT}"
SERVICE_ID="jusnity-volunteer-portal-lab"
ROSTER="/portal/staff/registrants"
MYPAGE="/portal/member/mypage"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
# 検査に使う目印は実行ごとに変える（前回の記録の残りを合格と数えないため）
RUN_MARK="vf$(date +%s)r${RANDOM}${RANDOM}"

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

psql_q() {
  docker compose exec -T db psql -U postgres -d lab_portal -v ON_ERROR_STOP=1 -t -A -c "$1"
}

# ゲートウェイ経由でログインし、セッションの値だけを出力する
login() {
  local hdr="$TMP_DIR/login_${RANDOM}${RANDOM}.hdr" code
  code="$(curl -s -o /dev/null -D "$hdr" -w '%{http_code}' -m 5 \
    --data-urlencode "email=$1" --data-urlencode "password=$2" "${BASE_URL}/portal/member/login")"
  [[ "$code" == "303" ]] || fail "login for $1 expected 303, got ${code}"
  python3 - "$hdr" <<'PY'
import pathlib, re, sys
for line in pathlib.Path(sys.argv[1]).read_text(encoding="latin-1").splitlines():
    if line.lower().startswith("set-cookie:"):
        m = re.match(r"\s*lab_session=([^;\s]+)", line.split(":", 1)[1])
        if m:
            print(m.group(1))
            sys.exit(0)
sys.exit("FAIL: lab_session cookie was not set")
PY
}

# 期待する状態コードと本文を1件ずつ確かめる
# 使い方: expect_status <期待コード> <パス> <セッション値 または "-"> <本文の保存先>
expect_status() {
  local want="$1" path="$2" tok="$3" out="$4" code
  if [[ "$tok" == "-" ]]; then
    code="$(curl -s -D "${out}.hdr" -o "$out" -w '%{http_code}' -m 5 "${BASE_URL}${path}")"
  else
    code="$(curl -s -D "${out}.hdr" -o "$out" -w '%{http_code}' -m 5 -H "Cookie: lab_session=${tok}" "${BASE_URL}${path}")"
  fi
  [[ "$code" == "$want" ]] || fail "expected ${want} for ${path} (session=${tok:0:6}...), got ${code}"
}

echo "=== [0] Waiting for service readiness (${BASE_URL}/ready) ==="
ready_ok=0
for _ in $(seq 1 30); do
  resp="$(curl -fsS -m 2 "${BASE_URL}/ready" 2>/dev/null || true)"
  if printf '%s' "$resp" | python3 -c 'import sys, json
d = json.load(sys.stdin)
sys.exit(0 if d.get("service") == "jusnity-volunteer-portal-lab" and d.get("variant") == "hardened-solution" and d.get("registrants_seeded") == 6 else 1)' 2>/dev/null; then
    ready_ok=1
    break
  fi
  sleep 1
done
if [[ "$ready_ok" -ne 1 ]]; then
  echo "ERROR: ${SERVICE_ID} (hardened-solution) did not become ready on ${BASE_URL}" >&2
  exit 1
fi
api_cid="$(docker compose ps -q api)"
db_cid="$(docker compose ps -q db)"
gw_cid="$(docker compose ps -q gateway)"
[[ -n "$api_cid" && -n "$db_cid" && -n "$gw_cid" ]] || fail "containers of this compose project are not all running"

start_max_id="$(psql_q "SELECT coalesce(max(log_id), 0) FROM access_audit_logs;")"
[[ "$start_max_id" =~ ^[0-9]+$ ]] || fail "could not read audit baseline (got '${start_max_id}')"

echo "=== [1] Layer 1 (code): the leftover test page is gone from the app itself ==="
# 入口を通さず、アプリのコンテナの中から直接要求する（構成層の修正に頼らずにコード層だけを確かめる）
docker compose exec -T api python3 - <<'PY'
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8000"
EMAILS = {
    101: "taro.yamada@example.invalid", 102: "hanako.sato@example.invalid",
    103: "ichiro.suzuki@example.invalid", 104: "misaki.takahashi@example.invalid",
    105: "kenta.tanaka@example.invalid", 106: "aya.ito@example.invalid",
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


opener = urllib.request.build_opener(NoRedirect)


def req(method, path, session=None, data=None):
    r = urllib.request.Request(BASE + path, data=data, method=method)
    if session:
        r.add_header("Cookie", f"lab_session={session}")
    if data is not None:
        r.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with opener.open(r, timeout=5) as resp:
            return resp.status, resp.headers, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read().decode("utf-8", "replace")


def login(email, password):
    body = urllib.parse.urlencode({"email": email, "password": password}).encode()
    st, headers, _ = req("POST", "/portal/member/login", data=body)
    if st != 303:
        sys.exit(f"FAIL: in-app login for {email} expected 303, got {st}")
    for v in headers.get_all("Set-Cookie") or []:
        if v.startswith("lab_session="):
            return v.split(";", 1)[0].split("=", 1)[1]
    sys.exit(f"FAIL: in-app login for {email} did not set lab_session")


sessions = {
    "registrant101": (login("taro.yamada@example.invalid", "demo-pass-yamada"), "taro.yamada@example.invalid"),
    "staff901": (login("staff.desk@example.invalid", "demo-pass-staff"), "staff.desk@example.invalid"),
}
# 正の対照：同じセッションでマイページは開ける（セッションが有効なうえで 404 を確かめる）
for label, (sess, own_email) in sessions.items():
    st, _, body = req("GET", "/portal/member/mypage", sess)
    if st != 200 or own_email not in body:
        sys.exit(f"FAIL: positive control mypage for {label} expected 200 with own email, got {st}")

probes = ["/portal/member/", "/portal/member", "/portal/member/?view=all", "/portal/member/index.html", "/portal/member//"]
for label, (sess, _) in list(sessions.items()) + [("anonymous", (None, None))]:
    for path in probes:
        st, _, body = req("GET", path, sess)
        if st != 404:
            sys.exit(f"FAIL: in-app {path} as {label} expected 404, got {st}")
        leaked = [e for e in EMAILS.values() if e in body]
        if leaked:
            sys.exit(f"FAIL: in-app {path} as {label} returned registrant emails {leaked}")
# API 仕様書の自動公開も、アプリ自体で切っている（入口の修正に頼らない）
for path in ("/openapi.json", "/docs", "/redoc"):
    st, _, _ = req("GET", path)
    if st != 404:
        sys.exit(f"FAIL: in-app {path} expected 404 (API docs disabled in the app), got {st}")
print(f"PASS [1]: {len(probes)} test-page paths x 3 callers and 3 API-doc paths returned 404 inside the app; mypage positive control OK.")
PY

echo "=== [2] Layer 2 (config): only the published paths pass the gateway; no direct app/db port ==="
python3 - "$api_cid" "$db_cid" "$gw_cid" "$PORT" <<'PY'
import json, subprocess, sys

api_cid, db_cid, gw_cid, port = sys.argv[1:5]


def inspect(target, fmt, kind="container"):
    out = subprocess.run(["docker", kind, "inspect", "-f", fmt, target], capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"FAIL: docker {kind} inspect failed for {target[:24]}: {out.stderr.strip()}")
    return out.stdout.strip()


def ports(cid):
    out = subprocess.run(["docker", "inspect", "-f", "{{json .NetworkSettings.Ports}}", cid],
                         capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"FAIL: docker inspect failed for {cid[:12]}: {out.stderr.strip()}")
    return json.loads(out.stdout) or {}


if any(v for v in ports(api_cid).values()):
    sys.exit(f"FAIL: api has published host ports: {ports(api_cid)}")
if any(v for v in ports(db_cid).values()):
    sys.exit(f"FAIL: db has published host ports: {ports(db_cid)}")
gw = ports(gw_cid)
published = {k: v for k, v in gw.items() if v}
b = published.get("8080/tcp") or []
if set(published) != {"8080/tcp"} or len(b) != 1 or b[0].get("HostIp") != "127.0.0.1" or b[0].get("HostPort") != port:
    sys.exit(f"FAIL: gateway binding is not strictly 127.0.0.1:{port}: {gw}")
for name, cid in (("api", api_cid), ("db", db_cid), ("gateway", gw_cid)):
    if inspect(cid, "{{.HostConfig.NetworkMode}}") == "host":
        sys.exit(f"FAIL: {name} uses network_mode: host")
# db は外へ出られない internal ネットワークだけにつなぎ、入口（gateway）とは同じネットワークに置かない
db_nets = json.loads(inspect(db_cid, "{{json .NetworkSettings.Networks}}")) or {}
if not db_nets:
    sys.exit("FAIL: db is not attached to any network")
for net in db_nets:
    if inspect(net, "{{.Internal}}", kind="network") != "true":
        sys.exit(f"FAIL: db is attached to network {net!r}, which is not internal: true")
gw_nets = set(json.loads(inspect(gw_cid, "{{json .NetworkSettings.Networks}}")) or {})
if gw_nets & set(db_nets):
    sys.exit(f"FAIL: gateway shares a network with db: {sorted(gw_nets & set(db_nets))}")
# アプリは root 以外で動かす（イメージの設定）
user = inspect(api_cid, "{{.Config.User}}")
if user in ("", "root", "0") or user.startswith(("root:", "0:")):
    sys.exit(f"FAIL: api image runs as root (Config.User={user!r})")
print(f"OK: no host networking; db only on internal networks {sorted(db_nets)}; api Config.User={user!r}")
PY
api_uid="$(docker compose exec -T api id -u | tr -d '\r')"
[[ "$api_uid" =~ ^[0-9]+$ && "$api_uid" != "0" ]] || fail "api process runs as uid ${api_uid} (expected non-root)"
direct_rc=0
direct_body="$(curl -sS -m 3 "http://127.0.0.1:${DIRECT_PORT}/ready" 2>/dev/null)" || direct_rc=$?
if [[ "$direct_rc" != "7" ]]; then
  if printf '%s' "$direct_body" | grep -qF "$SERVICE_ID"; then
    fail "direct app port ${DIRECT_PORT} still reaches the app"
  fi
  # api/db のホスト公開がないことは上で確かめた。ここで接続拒否にならないのは別のプロセスやファイアウォールの影響
  echo "NOTE: direct port ${DIRECT_PORT} did not refuse the connection (curl rc=${direct_rc}) but did not answer as this app; another process or a firewall may be using it (set LAB_DIRECT_PORT to a free port to re-check)."
fi

# 正の対照：公開パスはアプリへ届く（目印つき）
pos_mark="${RUN_MARK}pos"
code="$(curl -s -D "$TMP_DIR/pos.hdr" -o /dev/null -w '%{http_code}' -m 5 "${BASE_URL}/portal/member/login?probe=${pos_mark}")"
[[ "$code" == "200" ]] || fail "positive control: published login page expected 200, got ${code}"
grep -qi '^x-lab-upstream: portal-api' "$TMP_DIR/pos.hdr" || fail "positive control: published path did not reach the app"

yamada_gw="$(login "taro.yamada@example.invalid" "demo-pass-yamada")"
neg_paths=("/portal/member/" "/portal/member" "/portal/" "/openapi.json" "/docs" "/portal/member/login/extra" "/portal/member/mypage/" "/portal/zz-unknown")
i=0
for path in "${neg_paths[@]}"; do
  i=$((i + 1))
  mark="${RUN_MARK}n${i}x"
  code="$(curl -s -D "$TMP_DIR/neg${i}.hdr" -o "$TMP_DIR/neg${i}.body" -w '%{http_code}' -m 5 \
    -H "Cookie: lab_session=${yamada_gw}" "${BASE_URL}${path}?probe=${mark}")"
  [[ "$code" == "404" ]] || fail "gateway: non-published path ${path} expected 404, got ${code}"
  if grep -qi '^x-lab-upstream:' "$TMP_DIR/neg${i}.hdr"; then
    fail "gateway forwarded non-published path ${path} to the app"
  fi
  if grep -qF "@example.invalid" "$TMP_DIR/neg${i}.body"; then
    fail "gateway response for ${path} contained registrant data"
  fi
done
# 公開パスでも許可していないメソッドは届かない（6つの公開パスすべて）
method_probes=("DELETE /" "POST /ready" "DELETE /portal/member/login" "GET /portal/member/logout" "POST ${MYPAGE}" "DELETE ${ROSTER}")
m=0
for mp in "${method_probes[@]}"; do
  m=$((m + 1))
  meth="${mp%% *}"
  mpath="${mp#* }"
  code="$(curl -s -o /dev/null -w '%{http_code}' -m 5 -X "$meth" "${BASE_URL}${mpath}?probe=${RUN_MARK}m${m}x")"
  [[ "$code" == "403" ]] || fail "gateway: ${meth} ${mpath} expected 403 (method not allowed at the gateway), got ${code}"
done

sleep 1
docker compose logs --no-color api > "$TMP_DIR/api.log"
grep -qF "$pos_mark" "$TMP_DIR/api.log" || fail "positive control marker not found in the app access log"
keys=()
for n in $(seq 1 "$i"); do keys+=("${RUN_MARK}n${n}x"); done
for n in $(seq 1 "$m"); do keys+=("${RUN_MARK}m${n}x"); done
for key in "${keys[@]}"; do
  if grep -qF "$key" "$TMP_DIR/api.log"; then
    fail "probe ${key} reached the app (found in app access log)"
  fi
done
echo "PASS [2]: api/db unpublished, gateway only on 127.0.0.1:${PORT}, direct port does not reach the app, ${i} non-published paths + ${m} methods stopped at the gateway; db internal-only; api non-root."

echo "=== [3] Layer 3 (authz): roster is staff-only, mypage is own-data-only, default deny ==="
sato_gw="$(login "hanako.sato@example.invalid" "demo-pass-sato")"
staff_gw="$(login "staff.desk@example.invalid" "demo-pass-staff")"
bad_tok="invalid${RUN_MARK}"

expect_status 401 "$ROSTER" "-" "$TMP_DIR/r_anon.json"
expect_status 401 "$ROSTER" "$bad_tok" "$TMP_DIR/r_bad.json"
expect_status 403 "$ROSTER" "$yamada_gw" "$TMP_DIR/r_101.json"
expect_status 403 "$ROSTER" "$sato_gw" "$TMP_DIR/r_102.json"
expect_status 200 "$ROSTER" "$staff_gw" "$TMP_DIR/r_901.html"
expect_status 200 "$MYPAGE" "$yamada_gw" "$TMP_DIR/m_101.html"
expect_status 200 "$MYPAGE" "$sato_gw" "$TMP_DIR/m_102.html"
expect_status 401 "$MYPAGE" "-" "$TMP_DIR/m_anon.json"
code="$(curl -s -o /dev/null -w '%{http_code}' -m 5 -X POST -H "Cookie: lab_session=${yamada_gw}" "${BASE_URL}/portal/member/logout")"
[[ "$code" == "303" ]] || fail "logout expected 303, got ${code}"
expect_status 401 "$MYPAGE" "$yamada_gw" "$TMP_DIR/m_101_after_logout.json"

python3 - "$TMP_DIR" <<'PY'
import json, pathlib, sys

d = pathlib.Path(sys.argv[1])
emails = {
    101: "taro.yamada@example.invalid", 102: "hanako.sato@example.invalid",
    103: "ichiro.suzuki@example.invalid", 104: "misaki.takahashi@example.invalid",
    105: "kenta.tanaka@example.invalid", 106: "aya.ito@example.invalid",
}
for name, want in (("r_anon.json", {"detail": "authentication_required"}),
                   ("r_bad.json", {"detail": "authentication_required"}),
                   ("r_101.json", {"detail": "forbidden"}),
                   ("r_102.json", {"detail": "forbidden"}),
                   ("m_anon.json", {"detail": "authentication_required"}),
                   ("m_101_after_logout.json", {"detail": "authentication_required"})):
    try:
        got = json.loads((d / name).read_text(encoding="utf-8"))
    except ValueError:
        sys.exit(f"FAIL: {name} is not the expected JSON error body")
    if got != want:
        sys.exit(f"FAIL: {name} body {got} != {want}")

roster = (d / "r_901.html").read_text(encoding="utf-8")
missing = [e for e in emails.values() if e not in roster]
if missing:
    sys.exit(f"FAIL: staff roster is missing registrants {missing} (normal function broken)")
for name, own in (("m_101.html", 101), ("m_102.html", 102)):
    body = (d / name).read_text(encoding="utf-8")
    if emails[own] not in body:
        sys.exit(f"FAIL: {name} does not show the account's own email")
    others = [e for k, e in emails.items() if k != own and e in body]
    if others:
        sys.exit(f"FAIL: {name} shows other registrants' emails {others}")
for name in ("r_901.html", "m_101.html", "m_102.html"):
    hdr = (d / f"{name}.hdr").read_text(encoding="latin-1").lower()
    if "cache-control: no-store" not in hdr:
        sys.exit(f"FAIL: {name} is missing Cache-Control: no-store")
print("PASS [3]: roster 401/401/403/403/200 (anon/bad/101/102/staff), mypage own-only, 401 after logout, no-store set.")
PY

echo "=== [4] Layer 4 (ops): every allow/deny on personal-data pages is recorded 1-to-1, without the values ==="
psql_q "SELECT coalesce(json_agg(t ORDER BY t.log_id)::text, '[]') FROM (SELECT log_id, actor_account_id, endpoint_kind, decision, returned_count FROM access_audit_logs WHERE log_id > ${start_max_id}) t;" \
  > "$TMP_DIR/new_audits.json"
psql_q "SELECT coalesce(json_agg(row_to_json(t))::text, '[]') FROM access_audit_logs t;" > "$TMP_DIR/all_audits.json"

python3 - "$TMP_DIR/new_audits.json" "$TMP_DIR/all_audits.json" "$yamada_gw" "$sato_gw" "$staff_gw" <<'PY'
import hashlib, json, pathlib, sys

rows = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
all_raw = pathlib.Path(sys.argv[2]).read_text(encoding="utf-8")
tokens = sys.argv[3:6]

expected = [
    (101, "member_mypage", "allowed", 1),                     # [1] in-app positive control
    (901, "member_mypage", "allowed", 1),                     # [1] in-app positive control
    (None, "staff_registrants", "denied_unauthenticated", 0), # [3] anonymous
    (None, "staff_registrants", "denied_unauthenticated", 0), # [3] invalid session
    (101, "staff_registrants", "denied_forbidden", 0),        # [3] registrant
    (102, "staff_registrants", "denied_forbidden", 0),        # [3] registrant
    (901, "staff_registrants", "allowed", 6),                 # [3] staff
    (101, "member_mypage", "allowed", 1),                     # [3]
    (102, "member_mypage", "allowed", 1),                     # [3]
    (None, "member_mypage", "denied_unauthenticated", 0),     # [3] anonymous
    (None, "member_mypage", "denied_unauthenticated", 0),     # [3] after logout
]
actual = [(r["actor_account_id"], r["endpoint_kind"], r["decision"], r["returned_count"]) for r in rows]
if actual != expected:
    sys.exit(f"FAIL: audit rows mismatch\nexpected ({len(expected)}): {expected}\nactual   ({len(actual)}): {actual}")

sensitive = ["@example.invalid", "090-0000-", "山田", "佐藤", "鈴木", "高橋", "田中", "伊藤", "中村", "サンプル区", "demo-pass"]
sensitive += [t for t in tokens if t]
# セッションの値の sha256（16進）が記録に入っていても漏れとして扱う
sensitive += [hashlib.sha256(t.encode()).hexdigest() for t in tokens if t]
for s in sensitive:
    if s.lower() in all_raw.lower():
        sys.exit(f"FAIL: sensitive value '{s[:12]}' found in access_audit_logs")
print(f"PASS [4]: {len(actual)} requests matched access_audit_logs 1-to-1; no emails, names, phones or session values recorded.")
PY

# 記録は追記のみ：アプリの DB ロールからは閲覧・書き換え・削除ができない（SQLSTATE 42501）
docker compose exec -T api python3 - <<'PY'
import os, sys
import psycopg

checks = [
    ("select_audit", "SELECT * FROM access_audit_logs LIMIT 1"),
    ("update_audit", "UPDATE access_audit_logs SET decision = 'allowed'"),
    ("delete_audit", "DELETE FROM access_audit_logs"),
    ("truncate_audit", "TRUNCATE access_audit_logs"),
]
with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
    row = conn.execute("SELECT usesuper FROM pg_user WHERE usename = current_user").fetchone()
    if row is None or row[0] is not False:
        sys.exit("FAIL: app DB role is a superuser")
    for label, sql in checks:
        try:
            with conn.transaction(force_rollback=True):
                conn.execute(sql)
        except psycopg.Error as exc:
            if exc.sqlstate != "42501":
                sys.exit(f"FAIL: {label} failed with unexpected sqlstate={exc.sqlstate}")
            continue
        sys.exit(f"FAIL: {label} unexpectedly succeeded for the app DB role")
print("PASS [4b]: app DB role cannot read, update, delete or truncate access_audit_logs (42501).")
PY

echo "ALL FIXED VERIFICATION CHECKS PASSED"
