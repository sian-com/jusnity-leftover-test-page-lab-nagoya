-- 教材用の架空ボランティア登録ポータルのデータベース（データはすべて架空）
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE portal_accounts (
    account_id     INTEGER PRIMARY KEY,
    role           TEXT NOT NULL CHECK (role IN ('registrant', 'staff')),
    display_name   TEXT NOT NULL,
    email          TEXT NOT NULL UNIQUE,
    phone          TEXT NOT NULL,
    activity_area  TEXT NOT NULL,
    password_hash  TEXT NOT NULL,
    registered_at  TIMESTAMPTZ NOT NULL DEFAULT TIMESTAMPTZ '2026-01-15 10:00:00+09'
);

CREATE TABLE portal_sessions (
    session_hash  TEXT PRIMARY KEY,
    account_id    INTEGER NOT NULL REFERENCES portal_accounts (account_id),
    expires_at    TIMESTAMPTZ NOT NULL
);

-- 個人情報を出す画面の閲覧記録（誰が・どの画面を・許可か拒否か・何件返したか）。値そのものは記録しない
CREATE TABLE access_audit_logs (
    log_id            BIGSERIAL PRIMARY KEY,
    occurred_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor_account_id  INTEGER,
    endpoint_kind     TEXT NOT NULL CHECK (char_length(endpoint_kind) BETWEEN 1 AND 64),
    decision          TEXT NOT NULL CHECK (char_length(decision) BETWEEN 1 AND 64),
    returned_count    INTEGER NOT NULL DEFAULT 0 CHECK (returned_count >= 0)
);

-- 架空の登録者6名と架空の事務局担当1名（パスワードは演習用の固定値。bcrypt で保存）
INSERT INTO portal_accounts (account_id, role, display_name, email, phone, activity_area, password_hash) VALUES
    (101, 'registrant', '山田 太郎', 'taro.yamada@example.invalid',   '090-0000-0011', '東京都サンプル区 北地区', crypt('demo-pass-yamada', gen_salt('bf', 8))),
    (102, 'registrant', '佐藤 花子', 'hanako.sato@example.invalid',   '090-0000-0012', '東京都サンプル区 南地区', crypt('demo-pass-sato', gen_salt('bf', 8))),
    (103, 'registrant', '鈴木 一郎', 'ichiro.suzuki@example.invalid', '090-0000-0013', '東京都サンプル区 東地区', crypt('demo-pass-suzuki', gen_salt('bf', 8))),
    (104, 'registrant', '高橋 美咲', 'misaki.takahashi@example.invalid', '090-0000-0014', '東京都サンプル区 西地区', crypt('demo-pass-takahashi', gen_salt('bf', 8))),
    (105, 'registrant', '田中 健太', 'kenta.tanaka@example.invalid',  '090-0000-0015', '東京都サンプル区 中央地区', crypt('demo-pass-tanaka', gen_salt('bf', 8))),
    (106, 'registrant', '伊藤 彩',   'aya.ito@example.invalid',       '090-0000-0016', '東京都サンプル区 北地区', crypt('demo-pass-ito', gen_salt('bf', 8))),
    (901, 'staff',      '中村 誠',   'staff.desk@example.invalid',    '090-0000-0090', '東京都サンプル区 事務局', crypt('demo-pass-staff', gen_salt('bf', 8)));

-- アプリ接続ロール（スーパーユーザーではない）
CREATE ROLE portal_app LOGIN PASSWORD 'portal_app_demo_pass';
REVOKE ALL ON DATABASE lab_portal FROM PUBLIC;
GRANT CONNECT ON DATABASE lab_portal TO portal_app;
GRANT USAGE ON SCHEMA public TO portal_app;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC;

GRANT SELECT ON portal_accounts TO portal_app;
GRANT SELECT, INSERT, DELETE ON portal_sessions TO portal_app;
-- 閲覧記録は追記（INSERT）のみ。アプリロールからの閲覧・書き換え・削除はできない
GRANT INSERT (actor_account_id, endpoint_kind, decision, returned_count) ON access_audit_logs TO portal_app;
GRANT USAGE ON SEQUENCE access_audit_logs_log_id_seq TO portal_app;
