"""게스트 신청 · 관리자 서버 (http://127.0.0.1:8790)

- public/ 폴더의 화면을 내보내고, /api/* 로 신청·입금확인·통계·설정을 처리한다
- 저장소: data/badminton.db (SQLite)
- 게스트는 키 없이 바로 접속. REQUIRE_KEY=1 이면 외부 접속에 키 필요 (data/access_key.txt, 링크에 ?key=키)
- 관리자 로그인: data/admin.json (처음 실행 때 아이디 admin, 비밀번호를 새로 만들어 콘솔에 한 번 출력)
"""
import hashlib, json, os, re, secrets, sqlite3, threading
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import club

BASE = os.path.dirname(os.path.abspath(__file__))
PUBLIC = os.path.join(BASE, 'public')
# 화면 버전: 배포(서버 재시작) 때마다 index.html 내용으로 정함. 앱이 예전 화면이면 스스로 새로고침
with open(os.path.join(PUBLIC, 'index.html'), 'rb') as _f:
    INDEX_HTML = _f.read()
APP_VER = hashlib.sha1(INDEX_HTML).hexdigest()[:10]
INDEX_HTML = INDEX_HTML.replace(b'__APP_VER__', APP_VER.encode())
# 데이터 폴더: DATA_DIR > Railway 볼륨 경로 > ./data
DATA = os.environ.get('DATA_DIR') or os.environ.get('RAILWAY_VOLUME_MOUNT_PATH') or os.path.join(BASE, 'data')
# 서버 주소: HOST 지정 없으면 Railway에선 0.0.0.0, 로컬에선 127.0.0.1
HOST = os.environ.get('HOST') or ('0.0.0.0' if os.environ.get('RAILWAY_ENVIRONMENT') else '127.0.0.1')
DB_FILE = os.path.join(DATA, 'badminton.db')
KEY_FILE = os.path.join(DATA, 'access_key.txt')
ADMIN_FILE = os.path.join(DATA, 'admin.json')
PORT = int(os.environ.get('PORT', 8790))
KST = timezone(timedelta(hours=9))
os.makedirs(DATA, exist_ok=True)

DEFAULT_SETTINGS = {
    'meet_date': '', 'meet_title': '정기운동', 'meet_time': '19:30–21:30', 'meet_place': '상도초등학교',
    'fee': '5000', 'max_guests': '10',
    'bank_name': '', 'account_no': '', 'holder': '', 'kakao_link': '',
    'club_fee': '25000',          # 클럽 월 회비 (입금 금액 ÷ 이 금액 = 개월 수)
    'apply_until': '',            # 게스트 신청 마감 시각 HH:MM (이 시각부터 오늘 신청 마감, 비우면 없음)
}
SETTING_KEYS = list(DEFAULT_SETTINGS)
PUBLIC_KEYS = [k for k in SETTING_KEYS if k != 'club_fee']   # 게스트 화면에 보내는 설정
LOCK = threading.Lock()
SESSIONS = {}   # sid → {'id', 'super', 'must_change'}


def today():
    return datetime.now(KST).strftime('%Y-%m-%d')


def now():
    return datetime.now(KST).strftime('%Y-%m-%d %H:%M:%S')


# ── 저장소 ─────────────────────────────────────────
def db():
    con = sqlite3.connect(DB_FILE)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.executescript('''
        CREATE TABLE IF NOT EXISTS setting (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS guest (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meet_date TEXT NOT NULL,          -- 운동 날짜 YYYY-MM-DD
            name TEXT NOT NULL, phone4 TEXT NOT NULL,
            age TEXT NOT NULL, gender TEXT NOT NULL, level TEXT NOT NULL,
            pay_name TEXT NOT NULL, fee INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT '입금대기',   -- 입금대기 | 신청완료
            token TEXT NOT NULL,              -- 신청자 본인 확인용
            created_at TEXT NOT NULL, paid_at TEXT
        );
        CREATE INDEX IF NOT EXISTS ix_guest_date ON guest(meet_date);
        CREATE TABLE IF NOT EXISTS deposit (    -- 폰 알림으로 들어온 입금 기록
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            received_at TEXT NOT NULL, raw TEXT NOT NULL,
            sender TEXT, amount INTEGER,
            guest_id INTEGER                     -- 자동으로 맞춘 신청 (없으면 NULL)
        );
        CREATE TABLE IF NOT EXISTS admin_user (  -- 슈퍼 관리자가 추가한 관리자
            id TEXT PRIMARY KEY,
            salt TEXT NOT NULL, hash TEXT NOT NULL,
            must_change INTEGER NOT NULL DEFAULT 1,  -- 1이면 처음 비밀번호(0000) 상태 → 로그인 후 바로 바꿔야 함
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS meet_day (   -- 캘린더에서 따로 정한 날: 연 날(주말 등)·정보 바꾼 날·쉬는 날(off=1)
            date TEXT PRIMARY KEY,
            title TEXT NOT NULL, time TEXT NOT NULL, place TEXT NOT NULL,
            fee TEXT NOT NULL, max_guests TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS member (     -- 클럽 회원
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL, role TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '활동',      -- 활동 | 병가 | 출장 | 탈퇴
            exempt INTEGER NOT NULL DEFAULT 0,        -- 1 = 회비 면제 (총무·재무 등)
            sort INTEGER NOT NULL DEFAULT 0, since TEXT, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS fee (        -- 회원별 월 회비 기록 (한 달에 한 줄)
            member_id INTEGER NOT NULL, ym TEXT NOT NULL,   -- YYYY-MM
            kind TEXT NOT NULL,                             -- 납부 | 병가 | 출장 | 탈퇴
            paid_on TEXT, amount INTEGER, deposit_id INTEGER,
            PRIMARY KEY (member_id, ym)
        );
        CREATE TABLE IF NOT EXISTS member_back (    -- 탈퇴했다가 복귀한 기록 (여러 번이면 여러 줄)
            id INTEGER PRIMARY KEY AUTOINCREMENT, member_id INTEGER NOT NULL,
            left_ym TEXT NOT NULL, back_on TEXT NOT NULL    -- 탈퇴한 달 YYYY-MM, 복귀한 날 YYYY-MM-DD
        );
        CREATE TABLE IF NOT EXISTS push_sub (   -- 관리자 폰 알림 주소 (로그아웃해도 유지)
            endpoint TEXT PRIMARY KEY,
            p256dh TEXT NOT NULL, auth TEXT NOT NULL,
            admin_id TEXT NOT NULL, created_at TEXT NOT NULL
        );
        ''')
        con.execute('''CREATE TABLE IF NOT EXISTS ledger (   -- 통장관리: 날짜별 수입·지출 (결산서 내역)
            id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL,
            kind TEXT NOT NULL,                  -- 수입 | 지출
            title TEXT NOT NULL, amount INTEGER NOT NULL,
            src TEXT NOT NULL DEFAULT 'manual',  -- manual = 관리자가 적음, bank = 출금 알림 (잔액 계산에 씀)
            at TEXT, raw TEXT, created_at TEXT NOT NULL)''')
        con.execute('''CREATE TABLE IF NOT EXISTS month_close (   -- 달별 확정 잔액 (그 달 말일 기준, 달이 끝나면 자동으로 넣음)
            ym TEXT PRIMARY KEY, balance INTEGER NOT NULL, at TEXT NOT NULL,
            auto INTEGER NOT NULL DEFAULT 1)''')     # 1 = 자동 계산, 0 = 관리자가 고침
        if 'in_bal' not in [r[1] for r in con.execute('PRAGMA table_info(ledger)')]:
            con.execute('ALTER TABLE ledger ADD COLUMN in_bal INTEGER NOT NULL DEFAULT 1')   # 직접 적은 줄: 1 = 잔액에 반영, 0 = 이미 은행 알림으로 잡힌 돈
        if 'dep_id' not in [r[1] for r in con.execute('PRAGMA table_info(ledger)')]:
            con.execute('ALTER TABLE ledger ADD COLUMN dep_id INTEGER')   # 이자·캐시백 입금 알림에서 온 수입이면 그 입금
        if 'refund_at' not in [r[1] for r in con.execute('PRAGMA table_info(guest)')]:
            con.execute('ALTER TABLE guest ADD COLUMN refund_at TEXT')   # 환불한 시각 (status='환불', 명단엔 남김)
        if 'gtype' not in [r[1] for r in con.execute('PRAGMA table_info(guest)')]:
            con.execute("ALTER TABLE guest ADD COLUMN gtype TEXT NOT NULL DEFAULT ''")   # 게스트 유형: 회원 | 소모임 | 당근 | 기타 (게스트 화면에선 '회원'을 '상도초회원게스트'로 보여줌)
        con.execute("UPDATE guest SET gtype='회원' WHERE gtype='상도초회원게스트'")
        gcols = [r[1] for r in con.execute('PRAGMA table_info(guest)')]
        if 'grp' not in gcols:
            con.execute("ALTER TABLE guest ADD COLUMN grp TEXT NOT NULL DEFAULT ''")         # 회원전용 묶음 신청 번호 ('' = 혼자 신청)
        if 'by_member' not in gcols:
            con.execute("ALTER TABLE guest ADD COLUMN by_member TEXT NOT NULL DEFAULT ''")   # 묶음을 신청한 회원 이름   # 잠깐 '상도초회원게스트'로 저장된 것 되돌림
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fee'").fetchone():
            sync_since(con)
        if not con.execute("SELECT 1 FROM setting WHERE key='interest_moved'").fetchone():
            for r in con.execute('SELECT id, received_at, sender, amount, raw FROM deposit WHERE amount IS NOT NULL').fetchall():
                t = bank_income_title(r['sender'])
                if t: con.execute("INSERT INTO ledger(date, kind, title, amount, src, at, raw, created_at, dep_id) VALUES (?,'수입',?,?,'bank',?,?,?,?)",
                                  (r['received_at'][:10], t, r['amount'], r['received_at'], r['raw'], r['received_at'], r['id']))
            con.execute("INSERT INTO setting(key, value) VALUES ('interest_moved', '1')")
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='withdrawal'").fetchone():
            con.execute('''INSERT INTO ledger(date, kind, title, amount, src, at, raw, created_at)
                           SELECT substr(received_at,1,10), '지출', COALESCE(receiver,'출금'), amount, 'bank', received_at, raw, received_at FROM withdrawal''')
            con.execute('DROP TABLE withdrawal')
        for k, v in DEFAULT_SETTINGS.items():
            con.execute('INSERT OR IGNORE INTO setting(key, value) VALUES (?, ?)', (k, v))
        if 'fee_note' not in [r[1] for r in con.execute('PRAGMA table_info(deposit)')]:
            con.execute('ALTER TABLE deposit ADD COLUMN fee_note TEXT')     # 회비로 처리된 내용 ('홍길동 11월')
        if 'grp' not in [r[1] for r in con.execute('PRAGMA table_info(deposit)')]:
            con.execute("ALTER TABLE deposit ADD COLUMN grp TEXT")     # 묶음 신청 전체를 한 번에 맞춘 입금이면 그 묶음 번호
        if 'linked' not in [r[1] for r in con.execute('PRAGMA table_info(deposit)')]:
            con.execute('ALTER TABLE deposit ADD COLUMN linked INTEGER NOT NULL DEFAULT 0')   # 1 = 관리자가 게스트 명단과 직접 연결
        if 'viewer' not in [r[1] for r in con.execute('PRAGMA table_info(admin_user)')]:
            con.execute('ALTER TABLE admin_user ADD COLUMN viewer INTEGER NOT NULL DEFAULT 0')   # 1 = 보기만
        if 'off' not in [r[1] for r in con.execute('PRAGMA table_info(meet_day)')]:
            con.execute('ALTER TABLE meet_day ADD COLUMN off INTEGER NOT NULL DEFAULT 0')   # 1 = 그날 쉼
        # 예전 '날짜 지정'(하루만 지정) → 캘린더에서 연 날로 옮기고 지정 값은 비움
        old = con.execute("SELECT value FROM setting WHERE key='meet_date'").fetchone()
        if old and old['value']:
            if old['value'] >= today():
                d = {r['key']: r['value'] for r in con.execute('SELECT key, value FROM setting')}
                con.execute('INSERT OR IGNORE INTO meet_day(date,title,time,place,fee,max_guests,created_at) VALUES (?,?,?,?,?,?,?)',
                            (old['value'], d['meet_title'], d['meet_time'], d['meet_place'], d['fee'], d['max_guests'], now()))
            con.execute("UPDATE setting SET value='' WHERE key='meet_date'")
        # 한 번만: 주말 휴무 전(2026-11-23 이전)에 주말 날짜로 들어온 신청 → 다음 월요일 명단으로 옮김
        if not con.execute("SELECT 1 FROM setting WHERE key='weekend_moved'").fetchone():
            for r in con.execute("SELECT id, meet_date, pay_name FROM guest WHERE meet_date < '2026-11-23'"
                                 " AND strftime('%w', meet_date) IN ('0','6')").fetchall():
                d = datetime.strptime(r['meet_date'], '%Y-%m-%d')
                mon = (d + timedelta(days=7 - d.weekday())).strftime('%Y-%m-%d')
                pay, i = r['pay_name'], 2
                while con.execute('SELECT 1 FROM guest WHERE meet_date=? AND pay_name=? AND id<>?', (mon, pay, r['id'])).fetchone():
                    pay = f"{r['pay_name']}{i}"; i += 1
                con.execute('UPDATE guest SET meet_date=?, pay_name=? WHERE id=?', (mon, pay, r['id']))
            con.execute("INSERT INTO setting(key, value) VALUES ('weekend_moved', ?)", (now(),))


def settings(defaults=False):
    """운동 정보. 운동일은 항상 오늘(한국시간 자정에 바뀜).
    평일(월~금)은 기본으로 열림(캘린더에서 쉬는 날로 닫을 수 있음), 주말 등은 캘린더에서 연 날만 열림 (사용자 결정 2026-11-24).
    연 날은 그날 정보(이름·시간·장소·게스트비·정원)로 덮어씀. defaults=True 면 기본값 그대로."""
    with db() as con:
        s = {r['key']: r['value'] for r in con.execute('SELECT key, value FROM setting')}
        day = con.execute('SELECT * FROM meet_day WHERE date=?', (today(),)).fetchone()
    s['meet_date'] = today()
    if defaults: return s
    if day and day['off']:
        s['closed'] = True
    elif day:
        s.update(meet_title=day['title'], meet_time=day['time'], meet_place=day['place'],
                 fee=day['fee'], max_guests=day['max_guests'])
        s['closed'] = False
    else:
        s['closed'] = datetime.now(KST).weekday() >= 5
    return s


def counts(meet_date):
    with db() as con:
        rows = con.execute('SELECT status, gender, COUNT(*) n FROM guest WHERE meet_date=? GROUP BY status, gender', (meet_date,)).fetchall()
    c = {'confirmed': 0, 'pending': 0, 'male': 0, 'female': 0}
    for r in rows:
        if r['status'] == '신청완료':
            c['confirmed'] += r['n']
            c['male' if r['gender'] == '남' else 'female'] += r['n']
        elif r['status'] == '입금대기':     # '환불'은 자리 수에 안 셈
            c['pending'] += r['n']
    return c


# ── 접속 키 · 관리자 ───────────────────────────────
def access_key():
    if os.environ.get('ACCESS_KEY'):
        return os.environ['ACCESS_KEY']
    if not os.path.exists(KEY_FILE):
        with open(KEY_FILE, 'w', encoding='utf-8') as f:
            f.write(secrets.token_urlsafe(6))
    with open(KEY_FILE, encoding='utf-8') as f:
        return f.read().strip()


HOOK_KEY_FILE = os.path.join(DATA, 'hook_key.txt')


def hook_key():
    """폰 알림 전달 앱이 쓰는 비밀키 (환경변수 HOOK_KEY 또는 data/hook_key.txt)"""
    if os.environ.get('HOOK_KEY'):
        return os.environ['HOOK_KEY']
    if not os.path.exists(HOOK_KEY_FILE):
        with open(HOOK_KEY_FILE, 'w', encoding='utf-8') as f:
            f.write(secrets.token_urlsafe(16))
    with open(HOOK_KEY_FILE, encoding='utf-8') as f:
        return f.read().strip()


def hash_pw(pw, salt):
    return hashlib.pbkdf2_hmac('sha256', pw.encode(), bytes.fromhex(salt), 200_000).hex()


DEFAULT_ADMIN = ('admin', 'admin1234')   # 기본 관리자 계정 (설정 탭에서 비밀번호 변경 가능)


def write_admin(uid, pw):
    salt = secrets.token_hex(16)
    conf = {'id': uid, 'salt': salt, 'hash': hash_pw(pw, salt)}
    with open(ADMIN_FILE, 'w', encoding='utf-8') as f:
        json.dump(conf, f)
    return conf


_ENV_ADMIN = {}


def env_admin():
    """Railway 환경변수 ADMIN_ID / ADMIN_PW 가 있으면 그 계정만 사용 (비밀번호 변경도 Railway에서)"""
    # 값 앞뒤 공백·따옴표는 무시 (Railway에 붙여넣을 때 섞여 들어가는 경우)
    uid = (os.environ.get('ADMIN_ID') or '').strip().strip('"\'').strip()
    pw = (os.environ.get('ADMIN_PW') or '').strip().strip('"\'').strip()
    if not (uid and pw):
        return None
    if _ENV_ADMIN.get('key') != (uid, pw):
        salt = secrets.token_hex(16)
        _ENV_ADMIN.update(key=(uid, pw), conf={'id': uid, 'salt': salt, 'hash': hash_pw(pw, salt), 'env': True})
    return _ENV_ADMIN['conf']


def admin_conf():
    if env_admin():
        return env_admin()
    if not os.path.exists(ADMIN_FILE):
        write_admin(*DEFAULT_ADMIN)
        print(f'[처음 실행] 관리자 계정 생성: {DEFAULT_ADMIN[0]}  (data/admin.json 에 암호화 저장)', flush=True)
    with open(ADMIN_FILE, encoding='utf-8') as f:
        conf = json.load(f)
    # 예전 시험용 계정(test / test1234)을 그대로 쓰고 있으면 기본 계정으로 바꿈. 비밀번호를 바꿨으면 손대지 않음
    if conf.get('id') == 'test' and secrets.compare_digest(hash_pw('test1234', conf['salt']), conf['hash']):
        conf = write_admin(*DEFAULT_ADMIN)
        print(f'관리자 계정을 기본 계정({DEFAULT_ADMIN[0]})으로 바꿨어요', flush=True)
    return conf


def set_admin_pw(new_pw):
    conf = admin_conf()
    conf['salt'] = secrets.token_hex(16)
    conf['hash'] = hash_pw(new_pw, conf['salt'])
    with open(ADMIN_FILE, 'w', encoding='utf-8') as f:
        json.dump(conf, f)


KEY_PAGE = '''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>게스트 신청</title><style>body{font-family:-apple-system,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;background:#fff;display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}
form{width:min(340px,90vw)}h1{font-size:20px;margin:0 0 6px}p{color:#8E8E93;font-size:14px;margin:0 0 18px}
input{width:100%;box-sizing:border-box;border:0;background:#F5F5F7;border-radius:12px;padding:15px;font-size:16px}
button{margin-top:10px;width:100%;border:0;border-radius:12px;padding:15px;background:#FFE300;color:#1E1E1E;font-size:16px;font-weight:700;cursor:pointer}
.e{color:#E8836C}</style></head><body><form method="get" action="/"><h1>게스트 신청</h1><p>MSG</p>
<input name="key" placeholder="접속 키" autofocus><button>들어가기</button></form></body></html>'''


# ── 주소 이사 (2026-12-08) ─────────────────────────────
# 옛날 주소(OLD_HOST)로 들어오면 새 주소로 바로 넘김 (데이터는 2026-12-08 백업으로 옮김).
# 입금 알림(/api/hook/)은 새 서버로 그대로 전달. 관리자가 옛 서버를 다시 봐야 하면 /?stay 로 들어옴.
OLD_HOST = os.environ.get('OLD_HOST') or 'badminton-production-6ec38252.up.railway.app'
NEW_URL = os.environ.get('NEW_URL') or 'https://badminton-production-8cf8da51.up.railway.app'
MOVING_PAGE = '''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark"><meta name="theme-color" content="#FFE300"><title>새 주소로 옮기는 중</title>
<meta http-equiv="refresh" content="3;url=__HREF__">
<style>body{font-family:-apple-system,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;background:#fff;color:#1E1E1E;display:grid;place-items:center;height:100vh;height:100dvh;margin:0;text-align:center}
@media (prefers-color-scheme: dark){body{background:#121212;color:#F2F2F2}.bar{background:#2A2A2A !important}}
main{width:min(300px,82vw);word-break:keep-all}h1{font-size:20px;margin:0 0 6px}p{margin:0;font-size:14px;color:#8E8E93}
.road{position:relative;margin:34px 0 10px;height:34px}
.bar{position:absolute;left:0;right:0;bottom:0;height:8px;border-radius:99px;background:#EFEFF1;overflow:hidden}
.fill{height:100%;width:0;background:#FFE300;border-radius:99px;animation:f 1.2s cubic-bezier(.4,0,.2,1) forwards}
.shut{position:absolute;bottom:4px;left:0;font-size:26px;transform:translateX(-50%);animation:m 1.2s cubic-bezier(.4,0,.2,1) forwards}
.ends{display:flex;justify-content:space-between;font-size:12px;color:#8E8E93;font-weight:600}
@keyframes f{to{width:100%}}@keyframes m{0%{left:0}50%{bottom:16px}100%{left:100%;bottom:4px}}
a{display:inline-block;margin-top:26px;font-size:13px;color:#8E8E93}</style></head>
<body><main><h1>새 주소로 이동 중이에요</h1><p>옛날 주소로 들어오셨어요<br>잠깐만 기다려 주세요</p>
<div class="road"><div class="bar"><div class="fill"></div></div><div class="shut">🏸</div></div>
<div class="ends"><span>옛날 주소</span><span>새 주소</span></div>
<a href="__HREF__">안 넘어가면 여기를 눌러주세요</a></main>
<script>setTimeout(function(){location.replace(__TO__)},1200)</script></body></html>'''


def html_esc(t):
    return str(t).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;').replace('>', '&gt;')


def is_old_host(h):
    return (h.headers.get('Host') or '').split(':')[0] == OLD_HOST


def moved(h):
    """옛날 주소로 들어왔으면 True → 새 주소로 넘김 (관리자가 /?stay 로 들어온 경우는 제외)"""
    return is_old_host(h) and h.cookie('stay_old') != '1'


class ApiError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


def clean(v, maxlen=40):
    return str(v or '').strip()[:maxlen]


# ── 요청 처리 ──────────────────────────────────────
class H(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=PUBLIC, **kw)

    def log_message(self, fmt, *args):
        pass

    def list_directory(self, path):
        self.send_error(404)

    def end_headers(self):
        # 화면 파일은 매번 새로 확인 → 배포 후 앱을 다시 열면 바로 새 화면 (아이콘 등 이미지는 그대로 캐시)
        p = self.path.split('?')[0]
        if p == '/' or p.endswith(('.html', '.js', '.json', '.webmanifest')):
            if not any(h.startswith(b'Cache-Control') for h in getattr(self, '_headers_buffer', [])):
                self.send_header('Cache-Control', 'no-cache')
        super().end_headers()

    # 접속 키
    def cookie(self, name):
        for part in (self.headers.get('Cookie') or '').split(';'):
            k, _, v = part.strip().partition('=')
            if k == name:
                return v
        return None

    def is_local(self):
        return self.client_address[0] == '127.0.0.1' and 'Cf-Connecting-Ip' not in self.headers

    def moving(self):
        """옛 주소 이사 처리. 응답을 보냈으면 True"""
        if is_old_host(self) and urlparse(self.path).query == 'stay':     # 관리자용: 옛 서버 계속 보기
            self.send_response(302)
            self.send_header('Set-Cookie', 'stay_old=1; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=86400')
            self.send_header('Location', '/')
            self.end_headers()
            return True
        if self.path.split('?')[0] == '/sw.js' or not moved(self):   # 서비스 워커는 옛 주소에서 계속 받아야 업데이트됨
            return False
        if self.path.startswith('/api/hook/'):           # 입금 알림은 새 서버로 그대로 전달
            import urllib.request, urllib.error
            n = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(n) if self.command == 'POST' else None
            req = urllib.request.Request(NEW_URL + self.path, data=raw, method=self.command,
                                         headers={'Content-Type': self.headers.get('Content-Type') or 'application/json'})
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    code, body = r.status, r.read()
            except urllib.error.HTTPError as e:
                code, body = e.code, e.read()
            except Exception as e:  # noqa
                code, body = 502, json.dumps({'error': f'새 서버로 전달 실패: {e}'}, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return True
        if self.command == 'GET' and not self.path.startswith('/api/'):
            # 화면 요청: 302 대신 '새 주소로 옮기는 중' 화면을 주고 바로 넘김
            # (옛날 주소에 설치된 앱의 예전 서비스 워커도 이 화면은 받을 수 있어서 '인터넷 연결 안 됨'이 안 뜸)
            to = json.dumps(NEW_URL + self.path)
            body = MOVING_PAGE.replace('__TO__', to).replace('__HREF__', html_esc(NEW_URL + self.path)).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)
            return True
        self.send_response(307)                          # API: POST 도 그대로 새 서버로
        self.send_header('Location', NEW_URL + self.path)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', '0')
        self.end_headers()
        return True

    def gate(self):
        """접속 키 통과면 True. 아니면 응답을 보내고 False
        게스트는 바로 들어와야 하므로 기본은 열어둠. 환경변수 REQUIRE_KEY=1 일 때만 키를 받음"""
        if not os.environ.get('REQUIRE_KEY'):
            return True
        if self.is_local() or self.cookie('gp_key') == access_key():
            return True
        if self.path.startswith('/api/hook/'):      # 폰 알림 전달은 자체 비밀키로 확인
            return True
        if self.path.startswith('/api/'):
            self.json({'error': '접속 키가 필요해요'}, 401)
            return False
        qk = parse_qs(urlparse(self.path).query).get('key', [None])[0]
        if qk == access_key():
            self.send_response(302)
            self.send_header('Set-Cookie', f'gp_key={access_key()}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=2592000')
            self.send_header('Location', '/')
            self.end_headers()
            return False
        msg = '<span class="e">접속 키가 맞지 않아요. 다시 입력해주세요.</span>' if qk else '총무에게 받은 접속 키를 입력해주세요.'
        body = KEY_PAGE.replace('MSG', msg).encode('utf-8')
        self.send_response(401)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)
        return False

    def session(self):
        return SESSIONS.get(self.cookie('gp_admin') or '')

    # 응답
    def json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get('Content-Length') or 0)
        if self.path.startswith('/api/admin/club/import') or self.path.startswith('/api/admin/backup/restore'):     # 파일 그대로
            if n > 100_000_000: raise ApiError('파일이 너무 커요')
            return {'_raw': self.rfile.read(n)}
        if n > 20000:
            raise ApiError('요청이 너무 커요')
        raw = self.rfile.read(n) or b'{}'
        if 'application/x-www-form-urlencoded' in (self.headers.get('Content-Type') or ''):
            return {k: v[0] for k, v in parse_qs(raw.decode('utf-8', 'replace')).items()}
        try:
            return json.loads(raw)
        except ValueError:
            if self.path.startswith('/api/hook/'):   # 알림 앱이 본문을 그냥 글자로 보낸 경우
                return {'text': raw.decode('utf-8', 'replace')}
            raise ApiError('요청 형식이 잘못됐어요')

    def do_GET(self):
        if self.moving():
            return
        if not self.gate():
            return
        if self.path.startswith('/api/'):
            return self.api('GET')
        if self.path.split('?')[0] in ('/', '/index.html'):
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(INDEX_HTML)))
            self.send_header('Cache-Control', 'no-cache')
            # 옛날 주소에 설치된 앱의 예전 서비스 워커가 새 주소 화면을 받을 수 있게 (없으면 '인터넷 연결 안 됨'이 먼저 뜸, 2026-12-08)
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            return self.wfile.write(INDEX_HTML)
        return super().do_GET()

    def do_POST(self):
        if self.moving():
            return
        if not self.gate():
            return
        if self.path.startswith('/api/'):
            return self.api('POST')
        self.send_error(404)

    def api(self, method):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        try:
            data = self.body() if method == 'POST' else {}
            if p.startswith('/api/admin/') and p != '/api/admin/login':
                sess = self.session()
                if not sess:
                    raise ApiError('관리자 로그인이 필요해요', 401)
                if sess['must_change'] and p not in ('/api/admin/me', '/api/admin/logout', '/api/admin/password'):
                    raise ApiError('처음 비밀번호를 먼저 바꿔주세요', 403)
                if (p.startswith('/api/admin/users') or p in ('/api/admin/deposits/delete', '/api/admin/club/import', '/api/admin/backup', '/api/admin/backup/restore')) and not sess['super']:
                    raise ApiError('슈퍼 관리자만 할 수 있어요', 403)
                if sess.get('viewer') and method == 'POST' and p not in VIEWER_OK:
                    raise ApiError('보기 전용 관리자예요. 수정은 할 수 없어요', 403)
            handler = ROUTES.get((method, p))
            if not handler:
                raise ApiError('없는 주소예요', 404)
            return handler(self, q, data)
        except ApiError as e:
            return self.json({'error': str(e)}, e.code)
        except Exception as e:  # noqa
            return self.json({'error': f'서버 오류: {e}'}, 500)


# ── 게스트 API ─────────────────────────────────────
def apply_late(s):
    """설정 › 모임 '게스트 신청 마감 시간'이 지났으면 True (오늘 신청 마감, 사용자 결정 2026-12-09)"""
    t = str(s.get('apply_until') or '')
    return bool(re.fullmatch(r'\d{2}:\d{2}', t)) and now()[11:16] >= t


def late_guard(s):
    if apply_late(s): raise ApiError(f"오늘 게스트 신청 시간({s['apply_until']})이 마감됐어요. 내일 신청해주세요", 409)


def public_info(h, q, d):
    s = settings()
    h.json({'settings': {k: s[k] for k in PUBLIC_KEYS}, 'counts': counts(s['meet_date']), 'closed': s['closed'], 'late': apply_late(s), 'ver': APP_VER, 'restored': bool(s.get('restored_at'))})


def mask_name(n):
    """김민수 → 김**  (성만 보이게)"""
    n = str(n or '').strip()
    return (n[:1] + '*' * max(len(n) - 1, 2)) if n else '***'


def public_guests(h, q, d):
    """오늘 입금 완료된 게스트 목록 (이름은 성만, 성별·나이대·급수·유형만 공개)"""
    s = settings()
    with db() as con:
        rows = con.execute("""SELECT name, gender, age, level, gtype FROM guest
                              WHERE meet_date=? AND status='신청완료' ORDER BY paid_at, id""", (s['meet_date'],)).fetchall()
    h.json({'date': s['meet_date'], 'guests': [
        {'name': mask_name(r['name']), 'gender': r['gender'], 'age': r['age'], 'level': r['level'], 'gtype': r['gtype']} for r in rows]})


def apply(h, q, d):
    name = clean(d.get('name'), 10)
    age, gender, level = clean(d.get('age')), clean(d.get('gender')), clean(d.get('level'))
    if not name: raise ApiError('이름을 입력해주세요')
    if age not in ('10대', '20대', '30대', '40대', '50대', '60대'): raise ApiError('나이대를 골라주세요')
    if gender not in ('남', '여'): raise ApiError('성별을 골라주세요')
    if level not in ('A', 'B', 'C', 'D', '초심'): raise ApiError('급수를 골라주세요')
    gtype = clean(d.get('gtype'))
    if gtype not in ('회원', '소모임', '당근', '기타'): raise ApiError('게스트 유형을 골라주세요')
    s = settings()
    if s['closed']: raise ApiError('오늘은 운동이 없어요. 운동하는 날에 신청해주세요')
    late_guard(s)
    by_member = ''
    if gtype == '회원':      # 상도초회원게스트: 어느 회원의 게스트인지 골라야 함 (사용자 결정 2026-12-09)
        with db() as con:
            m = con.execute("SELECT name FROM member WHERE id=? AND status<>'탈퇴'", (str(d.get('member_id') or ''),)).fetchone()
        if not m: raise ApiError('어느 회원의 게스트인지 골라주세요')
        by_member = m['name']
    if not s['account_no']: raise ApiError('아직 입금 계좌가 설정되지 않았어요. 총무에게 알려주세요')
    with LOCK, db() as con:
        # 같은 날 이름만 같아도 막음 (다른 브라우저로 다시 신청하는 것 방지, 사용자 결정 2026-11-18)
        dup = con.execute("SELECT 1 FROM guest WHERE meet_date=? AND REPLACE(name,' ','')=? AND status<>'환불'",
                          (s['meet_date'], name.replace(' ', ''))).fetchone()
        if dup:
            raise ApiError('이미 같은 이름으로 신청한 사람이 있어요. 게스트 본인이 신청해주세요', 409)
        n = con.execute('SELECT COUNT(*) FROM guest WHERE meet_date=?', (s['meet_date'],)).fetchone()[0]
        if n >= int(s['max_guests'] or 0): raise ApiError('오늘 게스트 자리가 다 찼어요')
        token = secrets.token_urlsafe(12)
        # 입금자명 = 신청한 이름. 같은 날 같은 이름이 이미 있으면 홍길동2, 홍길동3 처럼 번호를 붙임
        pay_name, n = name, 1
        while con.execute('SELECT 1 FROM guest WHERE meet_date=? AND pay_name=?', (s['meet_date'], pay_name)).fetchone():
            n += 1
            pay_name = f'{name}{n}'
        cur = con.execute('''INSERT INTO guest(meet_date,name,phone4,age,gender,level,gtype,pay_name,fee,token,created_at,by_member)
                             VALUES (?,?,'',?,?,?,?,?,?,?,?,?)''',
                          (s['meet_date'], name, age, gender, level, gtype, pay_name, int(s['fee']), token, now(), by_member))
    h.json({'id': cur.lastrowid, 'token': token, 'pay_name': pay_name, 'meet_date': s['meet_date']})


def my_rows(con, gid, token):
    """신청자 본인 기록: 혼자 신청은 id+토큰, 회원전용 묶음은 같은 토큰을 가진 게스트 전부"""
    rows = con.execute('SELECT id, status, meet_date, grp, name FROM guest WHERE token=? ORDER BY id', (str(token or ''),)).fetchall()
    return [r for r in rows if r['grp'] or str(r['id']) == str(gid)]


def my_status(h, q, d):
    with db() as con:
        rows = my_rows(con, q.get('id'), q.get('token'))
    if not rows: raise ApiError('신청 내역을 찾을 수 없어요', 404)
    done = all(r['status'] == '신청완료' for r in rows)     # 묶음은 전원 입금완료여야 완료
    h.json({'status': '신청완료' if done else '입금대기', 'meet_date': rows[0]['meet_date'], 'counts': counts(rows[0]['meet_date']),
            'guests': [{'name': r['name'], 'status': r['status']} for r in rows]})


def cancel(h, q, d):
    with db() as con:
        for r in my_rows(con, d.get('id'), d.get('token')):
            con.execute("DELETE FROM guest WHERE id=? AND status='입금대기'", (r['id'],))
    h.json({'ok': True})


def public_members(h, q, d):
    """회원전용 신청의 회원 이름 찾기: 입력한 글자가 들어간 회원(탈퇴 제외) 이름 최대 6명.
    명단 전체가 보이지 않게 한 글자 이상 입력해야 하고 이름만 돌려줌"""
    word = re.sub(r'\s+', '', clean(q.get('q'), 10))
    if not word: return h.json({'names': []})
    with db() as con:
        rows = con.execute("""SELECT DISTINCT name FROM member WHERE status<>'탈퇴' AND INSTR(REPLACE(name,' ',''), ?) > 0
                              ORDER BY INSTR(REPLACE(name,' ',''), ?), name LIMIT 6""", (word, word)).fetchall()
    h.json({'names': [r['name'] for r in rows]})


def pick_mask(name, word):
    """회원 고르기 검색 결과: 입력한 글자와 맞는 부분만 보이고 나머지는 * (이름 전체를 쳤으면 그대로)"""
    n = re.sub(r'\s', '', name)
    i = n.find(word)
    if i < 0: return '*' * len(n)
    return ''.join(c if i <= k < i + len(word) else '*' for k, c in enumerate(n))


def public_member_pick(h, q, d):
    """게스트 신청 '상도초회원게스트' → 어느 회원의 게스트인지 실시간 검색 (탈퇴 제외, 최대 8명).
    개인정보 때문에 입력한 글자 말고는 가려서 보냄 — 이름 전체를 맞게 쳐야 다 보임"""
    word = re.sub(r'\s+', '', clean(q.get('q'), 10))
    if not word: return h.json({'members': []})
    with db() as con:
        rows = con.execute("""SELECT id, name FROM member WHERE status<>'탈퇴' AND INSTR(REPLACE(name,' ',''), ?) > 0
                              ORDER BY REPLACE(name,' ','')<>?, INSTR(REPLACE(name,' ',''), ?), name LIMIT 8""", (word, word, word)).fetchall()
    h.json({'members': [{'id': r['id'], 'label': pick_mask(r['name'], word)} for r in rows]})


def admin_member_pick(h, q, d):
    """관리자 수기 입력 '어느 회원의 게스트' 찾기: 관리자 화면이라 이름을 가리지 않음 (탈퇴 제외, 최대 8명)"""
    word = re.sub(r'\s+', '', clean(q.get('q'), 10))
    if not word: return h.json({'members': []})
    with db() as con:
        rows = con.execute("""SELECT id, name FROM member WHERE status<>'탈퇴' AND INSTR(REPLACE(name,' ',''), ?) > 0
                              ORDER BY REPLACE(name,' ','')<>?, INSTR(REPLACE(name,' ',''), ?), name LIMIT 8""", (word, word, word)).fetchall()
    h.json({'members': [{'id': r['id'], 'name': r['name']} for r in rows]})


def apply_group(h, q, d):
    """회원전용 게스트 신청: 회원 명단에 있는 회원이 게스트 여러 명을 한 번에 (회원 본인은 안 넣음).
    남은 자리만큼까지. 입금자명 = 회원 이름 하나, 금액 = 인원 × 게스트비 (사용자 결정 2026-12-03)"""
    member = clean(d.get('member'), 10)
    if not member: raise ApiError('신청하는 회원 이름을 입력해주세요')
    raw = d.get('guests') if isinstance(d.get('guests'), list) else []
    if not raw: raise ApiError('게스트를 한 명 이상 적어주세요')
    if len(raw) > 50: raise ApiError('인원이 너무 많아요')
    guests, seen = [], set()
    for i, g in enumerate(raw, 1):
        g = g if isinstance(g, dict) else {}
        name = clean(g.get('name'), 10)
        age, gender, level, gtype = clean(g.get('age')), clean(g.get('gender')), clean(g.get('level')), clean(g.get('gtype'))
        if not name: raise ApiError(f'게스트 {i} 이름을 입력해주세요')
        if age not in ('10대', '20대', '30대', '40대', '50대', '60대'): raise ApiError(f'{name}님 나이대를 골라주세요')
        if gender not in ('남', '여'): raise ApiError(f'{name}님 성별을 골라주세요')
        if level not in ('A', 'B', 'C', 'D', '초심'): raise ApiError(f'{name}님 급수를 골라주세요')
        if gtype not in ('회원', '소모임', '당근', '기타'): raise ApiError(f'{name}님 게스트 유형을 골라주세요')
        key = name.replace(' ', '')
        if key == member.replace(' ', ''): raise ApiError('회원 본인은 빼고 게스트만 적어주세요')
        if key in seen: raise ApiError(f'{name}님이 두 번 적혀 있어요')
        seen.add(key)
        guests.append((name, age, gender, level, gtype))
    s = settings()
    if s['closed']: raise ApiError('오늘은 운동이 없어요. 운동하는 날에 신청해주세요')
    late_guard(s)
    if not s['account_no']: raise ApiError('아직 입금 계좌가 설정되지 않았어요. 총무에게 알려주세요')
    with LOCK, db() as con:
        if not con.execute("SELECT 1 FROM member WHERE REPLACE(name,' ','')=? AND status<>'탈퇴'", (member.replace(' ', ''),)).fetchone():
            raise ApiError('회원 명단에 없는 이름이에요. 회원 이름을 확인해주세요', 404)
        for name, *_ in guests:
            if con.execute("SELECT 1 FROM guest WHERE meet_date=? AND REPLACE(name,' ','')=? AND status<>'환불'", (s['meet_date'], name.replace(' ', ''))).fetchone():
                raise ApiError(f'{name}님은 오늘 이미 신청돼 있어요', 409)
        used = con.execute('SELECT COUNT(*) FROM guest WHERE meet_date=?', (s['meet_date'],)).fetchone()[0]
        left = int(s['max_guests'] or 0) - used
        if left <= 0: raise ApiError('오늘 게스트 자리가 다 찼어요')
        if len(guests) > left: raise ApiError(f'남은 자리가 {left}명이에요. 인원을 줄여주세요')
        token, grp = secrets.token_urlsafe(12), secrets.token_hex(5)
        pay_name, n = member, 1      # 같은 날 같은 입금자명이 있으면 홍길동2 처럼 번호
        while con.execute('SELECT 1 FROM guest WHERE meet_date=? AND pay_name=?', (s['meet_date'], pay_name)).fetchone():
            n += 1; pay_name = f'{member}{n}'
        ids = []
        for name, age, gender, level, gtype in guests:
            ids.append(con.execute('''INSERT INTO guest(meet_date,name,phone4,age,gender,level,gtype,pay_name,fee,token,created_at,grp,by_member)
                                      VALUES (?,?,'',?,?,?,?,?,?,?,?,?,?)''',
                                   (s['meet_date'], name, age, gender, level, gtype, pay_name, int(s['fee']), token, now(), grp, member)).lastrowid)
    h.json({'id': ids[0], 'ids': ids, 'token': token, 'pay_name': pay_name, 'meet_date': s['meet_date'],
            'total': int(s['fee']) * len(ids), 'member': member})


# ── 입금 알림 자동 확인 ─────────────────────────────
def parse_deposit(text):
    """카카오뱅크 입금 알림 해석 → (보낸 사람 표시, 금액 또는 None, 잔액 또는 None, 통장 끝번호)
    예) 제목+본문 '입금 3,000원 김운지 게스트1 → 입출금통장(5128) 잔액 7,059,788원'
        본문만   '조한균 → 입출금통장(8322) 잔액 50,936원'  (알림 앱이 제목을 못 넘긴 경우)
    입금은 '보낸사람 → 내 통장(끝번호)' 모양. 출금(내 통장 → 받는사람)·광고는 None"""
    t = ' '.join(str(text).split())
    m_amt = re.search(r'입금\s*([\d,]+)\s*원', t)
    body = t[m_amt.end():] if m_amt else t
    m = re.search(r'(.+?)\s*→\s*([^→]*?\((\d{3,4})\))', body)
    if not m:
        return None, None, None, None
    sender, acct = m.group(1).strip(), m.group(3)
    if re.search(r'\(\d{3,4}\)', sender):          # 왼쪽이 내 통장이면 출금
        return None, None, None, None
    bal = re.search(r'잔액\s*([\d,]+)\s*원', body)
    amount = int(m_amt.group(1).replace(',', '')) if m_amt else None
    balance = int(bal.group(1).replace(',', '')) if bal else None
    return sender, amount, balance, acct


def bank_income_title(sender):
    """보낸 사람 표시가 이자·캐시백이면 장부 항목 이름 ('이자' / '캐시백'), 아니면 None
    이름에 '이자'가 들어간 사람(이자영 등)은 빼려고 '이자'로 끝나는 짧은 표시만 봄 (예금이자, 결산이자)"""
    t = re.sub(r'\s', '', str(sender or ''))
    if '캐시백' in t: return '캐시백'
    if t.endswith('이자') and len(t) <= 6 or re.fullmatch(r'(예금|결산|세모으기|저금통)?이자(입금|지급)?', t): return '이자'
    return None


def parse_bank_income(text):
    """'→ 내 통장' 모양이 아닌 이자·캐시백 알림 (예: '이자 375원 입금') → (항목, 금액) 또는 None"""
    t = ' '.join(str(text).split())
    kind = '캐시백' if '캐시백' in t else '이자' if re.search(r'(예금|결산)?이자\s*(입금|지급|[\d,]+\s*원)', t) else None
    if not kind: return None
    amts = [m for m in re.finditer(r'([\d,]+)\s*원', t) if not re.search(r'잔액\s*$', t[:m.start()])]
    if not amts: return None
    return kind, int(amts[0].group(1).replace(',', ''))


def parse_withdraw(text):
    """카카오뱅크 출금 알림 → (받는 사람, 금액) 또는 None
    예) '출금 50,000원 입출금통장(5128) → 홍길동 잔액 1,234,567원' (내 통장 → 받는 사람)"""
    t = ' '.join(str(text).split())
    m_amt = re.search(r'출금\s*([\d,]+)\s*원', t)
    if not m_amt: return None
    m = re.search(r'\(\d{3,4}\)\s*→\s*(.+?)(?:\s*잔액\s*[\d,]+\s*원.*)?$', t[m_amt.end():])
    if not m: return None
    return m.group(1).strip()[:60], int(m_amt.group(1).replace(',', ''))


# ── 통장 잔액: 관리자가 한 번 맞춘 잔액(기준) + 그 뒤 입금 − 출금 ─────────
def bal_base(con):
    r = {x['key']: x['value'] for x in con.execute("SELECT key, value FROM setting WHERE key IN ('bank_base','bank_base_at')")}
    return (int(r['bank_base']), r['bank_base_at']) if r.get('bank_base_at') else (None, None)


def bal_flow(con, a, b):
    """a 초과 ~ b 이하 사이 들어온 돈 합계·건수, 나간 돈 합계·건수
    들어온 돈 = 입금 알림 + 통장관리에 직접 적은 수입, 나간 돈 = 출금 알림 + 직접 적은 지출
    (직접 적은 줄은 적은 시각 기준, '이미 은행 알림으로 잡힌 돈'(in_bal=0)은 빼서 두 번 안 셈)"""
    d = con.execute('SELECT COALESCE(SUM(amount),0) s, COUNT(amount) n FROM deposit WHERE amount IS NOT NULL AND received_at>? AND received_at<=?', (a, b)).fetchone()
    mi = con.execute("SELECT COALESCE(SUM(amount),0) s, COUNT(*) n FROM ledger WHERE src='manual' AND in_bal=1 AND kind='수입' AND created_at>? AND created_at<=?", (a, b)).fetchone()
    w = con.execute("SELECT COALESCE(SUM(amount),0) s, COUNT(*) n FROM ledger WHERE kind='지출' AND (src='bank' OR in_bal=1) AND COALESCE(at, created_at)>? AND COALESCE(at, created_at)<=?", (a, b)).fetchone()
    return d['s'] + mi['s'], d['n'] + mi['n'], w['s'], w['n']


def balance_at(con, t):
    """t 시각의 통장 잔액 (기준이 없으면 None). 기준보다 앞이면 거꾸로 계산"""
    base, at = bal_base(con)
    if base is None: return None
    if t >= at:
        d, _, w, _ = bal_flow(con, at, t); return base + d - w
    d, _, w, _ = bal_flow(con, t, at); return base - d + w


def close_months(con):
    """잔액을 맞춘 달부터 끝난 달까지, 아직 확정 안 된 달은 말일 기준 잔액(다음 달 1일 0시 직전)으로 자동 확정"""
    base, at = bal_base(con)
    if base is None: return
    ym, cur = at[:7], now()[:7]
    while ym < cur:
        if not con.execute('SELECT 1 FROM month_close WHERE ym=?', (ym,)).fetchone():
            con.execute('INSERT INTO month_close(ym, balance, at, auto) VALUES (?,?,?,1)',
                        (ym, balance_at(con, club.ym_add(ym, 1) + '-01 00:00:00'), now()))
        ym = club.ym_add(ym, 1)


def closed_guard(con, ym):
    """잔액이 확정된 달(month_close 에 있는 달)의 입금·장부는 지울 수 없음 — 확정 잔액이 바뀌면 안 됨 (사용자 결정 2026-12-08)"""
    close_months(con)
    if con.execute('SELECT 1 FROM month_close WHERE ym=?', (ym,)).fetchone():
        raise ApiError(f'{int(ym[5:])}월은 잔액이 확정된 달이라 지울 수 없어요')


def month_end_balance(con, ym):
    """그 달 말 잔액: 확정된 값이 있으면 그것, 없으면 계산 (이번 달이면 지금)"""
    r = con.execute('SELECT balance FROM month_close WHERE ym=?', (ym,)).fetchone()
    if r: return r['balance']
    return balance_at(con, min(club.ym_add(ym, 1) + '-01 00:00:00', now()))


def admin_balance_months(h, q, d):
    """달별 확정 잔액 목록 (최근 달 먼저) + 이번 달은 진행 중(지금 잔액)"""
    with db() as con:
        close_months(con)
        rows = [dict(r) for r in con.execute('SELECT ym, balance, at, auto FROM month_close ORDER BY ym DESC')]
        base, at = bal_base(con)
        live = None if base is None else {'ym': now()[:7], 'balance': balance_at(con, now())}
    h.json({'months': rows, 'live': live})


def admin_balance_month_set(h, q, d):
    """확정 잔액을 관리자가 고침 (통장 말일 잔액과 다를 때)"""
    ym = clean(d.get('ym'), 7)
    v = re.sub(r'[,\s원]', '', str(d.get('amount') or ''))
    if not re.fullmatch(r'\d{4}-\d{2}', ym) or ym >= now()[:7]: raise ApiError('끝난 달만 고칠 수 있어요')
    if not re.fullmatch(r'\d{1,12}', v): raise ApiError('잔액을 숫자로 넣어주세요')
    with db() as con:
        con.execute('INSERT OR REPLACE INTO month_close(ym, balance, at, auto) VALUES (?,?,?,0)', (ym, int(v), now()))
    h.json({'ok': True})


def admin_balance(h, q, d):
    """계좌 관리: 지금 계좌 + 현재 잔액 (기준 잔액 + 그 뒤 입금 − 출금) + 최근 출금"""
    s = settings(defaults=True)
    with db() as con:
        base, at = bal_base(con)
        dep = dn = wd = wn = 0
        if base is not None: dep, dn, wd, wn = bal_flow(con, at, now())
        last = con.execute("""SELECT received_at, raw FROM (SELECT received_at, raw FROM deposit UNION ALL SELECT at AS received_at, raw FROM ledger WHERE src='bank')
                              WHERE raw LIKE '%잔액%' ORDER BY received_at DESC LIMIT 1""").fetchone()
        outs = [dict(r) for r in con.execute("SELECT at AS received_at, title AS receiver, amount FROM ledger WHERE src='bank' AND kind='지출' ORDER BY at DESC LIMIT 10")]
    bank = None
    if last:
        m = re.search(r'잔액\s*([\d,]+)\s*원', last['raw'])
        if m: bank = {'amount': int(m.group(1).replace(',', '')), 'at': last['received_at']}
    h.json({'bank_name': s['bank_name'], 'account_no': s['account_no'], 'holder': s['holder'],
            'base': base, 'base_at': at, 'dep': dep, 'dep_n': dn, 'wd': wd, 'wd_n': wn,
            'balance': None if base is None else base + dep - wd, 'bank': bank, 'outs': outs})


def admin_book(h, q, d):
    """통장관리: 그날 수입·지출 목록 + 그날·그 달 합계"""
    date = q.get('date') or today()
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date): raise ApiError('날짜가 잘못됐어요')
    with db() as con:
        items = [dict(r) for r in con.execute('SELECT id, date, kind, title, amount, src, at, in_bal FROM ledger WHERE date=? ORDER BY id', (date,))]
        balance = balance_at(con, now())
        mon = {r['kind']: r['s'] for r in con.execute('SELECT kind, SUM(amount) s FROM ledger WHERE substr(date,1,7)=? GROUP BY kind', (date[:7],))}
        # 월별 수입·지출 (내역 있는 달 + 이번 달, 최근 순)
        months = {this_ym(): {'ym': this_ym(), 'in': 0, 'out': 0}}
        for r in con.execute('SELECT substr(date,1,7) ym, kind, SUM(amount) s FROM ledger GROUP BY 1, 2'):
            months.setdefault(r['ym'], {'ym': r['ym'], 'in': 0, 'out': 0})['in' if r['kind'] == '수입' else 'out'] = r['s']
    h.json({'date': date, 'items': items,
            'in': sum(i['amount'] for i in items if i['kind'] == '수입'), 'out': sum(i['amount'] for i in items if i['kind'] == '지출'),
            'month_in': mon.get('수입', 0), 'month_out': mon.get('지출', 0), 'balance': balance,
            'months': sorted(months.values(), key=lambda m: m['ym'], reverse=True)[:24]})


def admin_book_month(h, q, d):
    """통장관리: 한 달 수입·지출 전체 목록 (월별 모달)"""
    month = q.get('month') or this_ym()
    if not re.fullmatch(r'\d{4}-\d{2}', month): raise ApiError('달이 잘못됐어요')
    with db() as con:
        items = [dict(r) for r in con.execute('SELECT id, date, kind, title, amount, src, at, in_bal FROM ledger WHERE substr(date,1,7)=? ORDER BY date, id', (month,))]
    h.json({'month': month, 'items': items,
            'in': sum(i['amount'] for i in items if i['kind'] == '수입'), 'out': sum(i['amount'] for i in items if i['kind'] == '지출')})


def admin_book_save(h, q, d):
    """통장관리 한 줄 추가·수정. 출금 알림으로 들어온 줄은 항목 이름만 고침 (금액·날짜는 은행 기준)"""
    title = clean(d.get('title'), 40)
    if not title: raise ApiError('항목을 적어주세요')
    with db() as con:
        if d.get('id'):
            row = con.execute('SELECT src FROM ledger WHERE id=?', (d.get('id'),)).fetchone()
            if not row: raise ApiError('내역을 찾을 수 없어요', 404)
            if row['src'] == 'bank':
                con.execute('UPDATE ledger SET title=? WHERE id=?', (title, d.get('id')))
                return h.json({'ok': True})
        kind, date = d.get('kind'), clean(d.get('date'), 10)
        amount = re.sub(r'[,\s원]', '', str(d.get('amount') or ''))
        if kind not in ('수입', '지출'): raise ApiError('수입인지 지출인지 골라주세요')
        in_bal = 0 if d.get('skip') else 1
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date): raise ApiError('날짜가 잘못됐어요')
        if not re.fullmatch(r'\d{1,11}', amount) or int(amount) <= 0: raise ApiError('금액을 숫자로 넣어주세요')
        if d.get('id'):
            con.execute('UPDATE ledger SET date=?, kind=?, title=?, amount=?, in_bal=? WHERE id=?', (date, kind, title, int(amount), in_bal, d.get('id')))
        else:
            con.execute("INSERT INTO ledger(date, kind, title, amount, src, created_at, in_bal) VALUES (?,?,?,?,'manual',?,?)", (date, kind, title, int(amount), now(), in_bal))
    h.json({'ok': True})


def admin_book_delete(h, q, d):
    with db() as con:
        row = con.execute('SELECT date FROM ledger WHERE id=?', (d.get('id'),)).fetchone()
        if row: closed_guard(con, row['date'][:7])
        con.execute('DELETE FROM ledger WHERE id=?', (d.get('id'),))
    h.json({'ok': True})


def admin_balance_set(h, q, d):
    """지금 통장 잔액을 기준으로 맞춤 — 이 시각 뒤로 들어온 입금은 더하고 출금은 뺌"""
    v = re.sub(r'[,\s원]', '', str(d.get('amount') or ''))
    if not re.fullmatch(r'\d{1,12}', v): raise ApiError('잔액을 숫자로 입력해주세요')
    with db() as con:
        for k, val in (('bank_base', v), ('bank_base_at', now())):
            con.execute('INSERT OR REPLACE INTO setting(key, value) VALUES (?, ?)', (k, val))
    h.json({'ok': True})


def match_deposit(con, sender, amount):
    """입금대기 중인 신청 가운데 금액이 같고 보낸 사람 표시에 이름이 들어 있는 것을 찾음.
    금액을 모르면(None) 이름만으로 찾음. 최근 3일 신청만 보고,
    입금자명(동명이인 구분 숫자 포함)이 맞는 쪽을 먼저, 그다음 먼저 신청한 순"""
    if amount is None:          # 금액을 확인할 수 없으면 자동 확인하지 않음 (관리자가 직접 확인)
        return [], None
    since = (datetime.now(KST) - timedelta(days=3)).strftime('%Y-%m-%d')
    s = sender.replace(' ', '')
    # 회원전용 묶음: 전원 입금대기 + 합계 = 금액 + 입금자명(회원 이름)이 보낸 사람에 들어 있으면 묶음 전체.
    # 1명분만 오면 나누지 않음 → 관리자가 입금 알림에서 고름 (사용자 결정 2026-12-03)
    for gr in con.execute("""SELECT grp, pay_name FROM guest WHERE grp<>'' AND meet_date>=? GROUP BY grp
                              HAVING COUNT(*)=SUM(status='입금대기') AND SUM(fee)=? ORDER BY MIN(id)""", (since, amount)).fetchall():
        if gr['pay_name'].replace(' ', '') in s:
            return [r[0] for r in con.execute('SELECT id FROM guest WHERE grp=? ORDER BY id', (gr['grp'],))], gr['grp']
    rows = con.execute("""SELECT id, name, pay_name, grp FROM guest
                          WHERE status='입금대기' AND fee=? AND meet_date>=? ORDER BY id""", (amount, since)).fetchall()
    exact = [r for r in rows if not r['grp'] and r['pay_name'].replace(' ', '') in s and r['pay_name'] != r['name']]
    by_name = [r for r in rows if r['name'].replace(' ', '') in s]     # 묶음 게스트가 자기 이름으로 1명분 보낸 것도 그 사람만
    pick = (exact or by_name or [None])[0]
    return ([pick['id']], None) if pick else ([], None)


def hook_log(msg):
    """알림 전달이 왜 안 맞는지 볼 수 있게 모든 요청을 data/hook.log 에 남김"""
    with open(os.path.join(DATA, 'hook.log'), 'a', encoding='utf-8') as f:
        f.write(f'{now()} {msg}\n')


def hook_deposit(h, q, d):
    raw = ' '.join(str(d.get(k) or '') for k in ('title', 'text', 'big_text')).strip() or str(d)
    if not secrets.compare_digest(str(q.get('k') or d.get('k') or ''), hook_key()):
        hook_log(f'키 틀림 | {raw[:200]}')
        raise ApiError('키가 맞지 않아요', 403)
    h.json(process_hook(raw))


def process_hook(raw, at=None):
    """입금·출금·이자 알림 한 건 처리. at: 다시 처리할 때 원래 받은 시각"""
    sender, amount, balance, acct = parse_deposit(raw)
    # 입금은 '모임통장' 알림만 봄 (예: 제목 '모임통장 입금 25,000원' 본문 '홍길동 → 모임통장(9473)')
    # 개인 통장 입금('입금 100,000원 홍길동 → 입출금통장(8322)')은 무시. 출금도 아래에서 모임통장 것만 (사용자 결정 2026-12-01)
    if sender is not None and '모임통장' not in raw:
        hook_log(f'무시(모임통장 아님 {acct}) | {raw[:200]}')
        return ({'ok': True, 'result': '모임통장 입금이 아니라서 무시했어요'})
    if sender is None:
        bi = parse_bank_income(raw)
        if bi and '모임통장' not in raw:     # 이자·캐시백도 모임통장 것만 (사용자 결정 2026-12-01)
            hook_log(f'무시(모임통장 이자 아님) | {raw[:200]}')
            return ({'ok': True, 'result': '모임통장 이자가 아니라서 무시했어요'})
        if bi:
            sender, amount, balance, acct = bi[0], bi[1], None, None
    if sender is not None and bank_income_title(sender) and amount:
        t = (at or now())
        with LOCK, db() as con:
            cur = con.execute('INSERT INTO deposit(received_at, raw, sender, amount) VALUES (?,?,?,?)', (t, raw[:500], sender, amount))
            con.execute("INSERT INTO ledger(date, kind, title, amount, src, at, raw, created_at, dep_id) VALUES (?,'수입',?,?,'bank',?,?,?,?)",
                        (t[:10], bank_income_title(sender), amount, t, raw[:500], t, cur.lastrowid))
        hook_log(f'{bank_income_title(sender)} | 금액={amount} | {raw[:200]}')
        return ({'ok': True, 'result': f'{bank_income_title(sender)} {amount:,}원을 수입으로 기록했어요'})
    if sender is None:
        w = parse_withdraw(raw)
        if w and '모임통장' not in raw:      # 출금도 모임통장 것만 (개인 통장 출금은 무시, 사용자 결정 2026-12-01)
            hook_log(f'무시(모임통장 출금 아님) | {raw[:200]}')
            return ({'ok': True, 'result': '모임통장 출금이 아니라서 무시했어요'})
        if w:
            with LOCK, db() as con:
                t = (at or now())
                # 앱에서 먼저 '환불'을 누른 줄이 있으면 새로 넣지 않고 그 줄을 은행 출금으로 바꿈 (두 번 안 빠지게)
                since = (datetime.strptime(t, '%Y-%m-%d %H:%M:%S') - timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S')
                rf = [r for r in con.execute("SELECT id, raw FROM ledger WHERE kind='지출' AND src='manual' AND raw LIKE 'refund:%' AND amount=? AND created_at>=? ORDER BY id",
                                            (w[1], since)) if name_hit(w[0], refund_names(r['raw']))]
                if rf:
                    con.execute("UPDATE ledger SET src='bank', at=?, raw=? WHERE id=?", (t, raw[:500], rf[0]['id']))
                    hook_log(f'출금(환불과 합침) | 받는사람={w[0]} 금액={w[1]} | {raw[:200]}')
                    return ({'ok': True, 'result': f'출금 {w[1]:,}원을 게스트 환불로 기록했어요'})
                con.execute("INSERT INTO ledger(date, kind, title, amount, src, at, raw, created_at) VALUES (?,'지출',?,?,'bank',?,?,?)",
                            (t[:10], w[0], w[1], t, raw[:500], t))
            hook_log(f'출금 | 받는사람={w[0]} 금액={w[1]} | {raw[:200]}')
            return ({'ok': True, 'result': f'출금 {w[1]:,}원을 기록했어요 (잔액 계산용)'})
        hook_log(f'무시(입금 아님) | {raw[:200]}')
        return ({'ok': True, 'result': '입금 알림이 아니라서 무시했어요'})
    with LOCK, db() as con:
        # 금액은 알림 제목('입금 3,000원')에서만 읽음. 제목이 없으면 기록만 하고 자동 확인하지 않음
        hook_log(f'수신 | 보낸사람={sender} 금액={amount} 잔액={balance} | {raw[:200]}')
        gids, grp = match_deposit(con, sender, amount)
        for x in gids:
            con.execute("UPDATE guest SET status='신청완료', paid_at=? WHERE id=?", ((at or now()), x))
        gid = gids[0] if gids else None
        cur = con.execute('INSERT INTO deposit(received_at, raw, sender, amount, guest_id, grp) VALUES (?,?,?,?,?,?)',
                          ((at or now()), raw[:500], sender, amount, gid, grp))
        # 게스트비로 안 맞고 회비 이상이면: 이름·금액으로 누구의 몇 월 회비인지 판단 (못 하면 '미정'으로 남김)
        note = None if gid else auto_fee(con, cur.lastrowid, sender, amount)
    if grp: notify_group(grp)
    elif gid: notify_paid(gid)
    if note: push_all('💰 회비 입금', note)
    hook_log(f"결과 | 게스트={gid} 회비={note or '-'}")
    return ({'ok': True, 'sender': sender, 'amount': amount, 'matched_guest_id': gid, 'matched_guest_ids': gids, 'fee': note,
            'result': f'자동으로 입금 확인했어요 (게스트 {len(gids)}명)' if grp else '자동으로 입금 확인했어요' if gid else f'회비로 처리했어요: {note}' if note else '맞는 신청이 없어서 기록만 했어요'})


def admin_deposits(h, q, d):
    """폰에서 넘어온 입금 알림 기록 — 받은 날짜별 (최신순, 페이지). date 없으면 오늘"""
    size = max(1, min(int(q.get('size') or 8), 50))
    page = max(1, int(q.get('page') or 1))
    date = q.get('date') or today()
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date): raise ApiError('날짜 형식이 맞지 않아요')
    with db() as con:
        total = con.execute('SELECT COUNT(*) FROM deposit WHERE substr(received_at,1,10)=?', (date,)).fetchone()[0]
        matched = con.execute('SELECT COUNT(*) FROM deposit WHERE substr(received_at,1,10)=? AND (guest_id IS NOT NULL OR fee_note IS NOT NULL OR id IN (SELECT dep_id FROM ledger WHERE dep_id IS NOT NULL))', (date,)).fetchone()[0]
        pages = max(1, -(-total // size)); page = min(page, pages)
        rows = [dict(r) for r in con.execute(
            '''SELECT d.id, d.received_at, d.sender, d.amount, d.guest_id, d.fee_note, d.linked, g.name guest_name, g.gtype guest_gtype, g.status guest_status, g.token LIKE 'manual-%' guest_manual,
                      g.by_member, CASE WHEN d.grp IS NOT NULL THEN (SELECT GROUP_CONCAT(x.name || CASE WHEN x.status='환불' THEN '(환불)' ELSE '' END, ' · ') FROM guest x WHERE x.grp=d.grp) END grp_names,
                      (SELECT b.title FROM ledger b WHERE b.dep_id=d.id LIMIT 1) book_title
               FROM deposit d LEFT JOIN guest g ON g.id=d.guest_id WHERE substr(d.received_at,1,10)=?
               ORDER BY d.id DESC LIMIT ? OFFSET ?''',
            (date, size, (page - 1) * size))]
    h.json({'deposits': rows, 'date': date, 'page': page, 'pages': pages, 'total': total, 'matched': matched, 'today': today(), 'club_fee': club_fee()})


def admin_link_guests(h, q, d):
    """입금 ↔ 게스트 명단 연결용: 그날 게스트 전부 (상태 상관없이) + 이미 다른 입금과 연결됐는지"""
    date = q.get('date') or today()
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date): raise ApiError('날짜 형식이 맞지 않아요')
    with db() as con:
        rows = [dict(r) for r in con.execute(
            '''SELECT g.id, g.name, g.age, g.gender, g.level, g.gtype, g.pay_name, g.status, g.fee,
                      (EXISTS(SELECT 1 FROM deposit d WHERE d.guest_id=g.id) OR (g.grp<>'' AND EXISTS(SELECT 1 FROM deposit d WHERE d.grp=g.grp))) linked, g.by_member
               FROM guest g WHERE g.meet_date=? ORDER BY g.id''', (date,))]
    h.json({'date': date, 'guests': rows})


def admin_deposit_link(h, q, d):
    """입금 알림을 게스트 명단의 한 사람 또는 여러 사람과 직접 연결 (관리자가 고름).
    여러 명이면 한 묶음(grp)으로 묶어 입금 하나에 연결 → 입금 알림에 'A · B' 로 표시 (사용자 결정 2026-12-17).
    입금대기였던 사람은 입금완료로 바꾸고(입금 시각 그대로) 관리자 폰 알림, 이미 입금완료면 연결만"""
    dep_id = d.get('deposit_id')
    ids = d.get('guest_ids') or ([d.get('guest_id')] if d.get('guest_id') else [])
    try: ids = list(dict.fromkeys(int(x) for x in ids))
    except (TypeError, ValueError): raise ApiError('게스트를 다시 골라주세요')
    if not ids: raise ApiError('게스트를 골라주세요')
    if len(ids) > 20: raise ApiError('한 번에 20명까지 연결할 수 있어요')
    with LOCK, db() as con:
        dep = con.execute('SELECT id, received_at, guest_id, fee_note FROM deposit WHERE id=?', (dep_id,)).fetchone()
        if not dep: raise ApiError('입금 알림을 찾을 수 없어요', 404)
        if dep['guest_id'] or dep['fee_note']: raise ApiError('이미 처리된 입금이에요', 409)
        gs = []
        for gid in ids:
            g = con.execute('SELECT id, name, status, grp FROM guest WHERE id=?', (gid,)).fetchone()
            if not g: raise ApiError('게스트를 찾을 수 없어요', 404)
            if g['status'] == '환불': raise ApiError(f"{g['name']}님은 환불된 게스트예요", 409)
            if con.execute("SELECT 1 FROM deposit WHERE guest_id=? OR (grp IS NOT NULL AND grp=(SELECT grp FROM guest WHERE id=? AND grp<>''))", (gid, gid)).fetchone():
                raise ApiError(f"{g['name']}님은 이미 다른 입금과 연결돼 있어요", 409)
            gs.append(g)
        grp = None
        if len(gs) > 1:
            olds = {g['grp'] for g in gs}
            if olds == {''}:
                grp = secrets.token_hex(5)
                con.executemany('UPDATE guest SET grp=? WHERE id=?', [(grp, g['id']) for g in gs])
            elif len(olds) == 1:
                grp = olds.pop()      # 같은 회원전용 묶음끼리는 그 묶음 그대로
            else:
                raise ApiError('회원전용으로 함께 신청한 게스트는 그 일행끼리만 함께 연결할 수 있어요', 409)
        waiting = [g['id'] for g in gs if g['status'] == '입금대기']
        con.executemany("UPDATE guest SET status='신청완료', paid_at=? WHERE id=?", [(dep['received_at'], gid) for gid in waiting])
        con.execute('UPDATE deposit SET guest_id=?, grp=?, linked=1 WHERE id=?', (gs[0]['id'], grp, dep_id))
    if grp and waiting: notify_group(grp)
    elif waiting: notify_paid(waiting[0])
    names = ' · '.join(g['name'] for g in gs)
    h.json({'ok': True, 'name': names, 'count': len(gs), 'paid_now': len(waiting)})


def admin_deposit_search(h, q, d):
    """입금 알림 검색: 날짜 상관없이 입금자 이름(띄어쓰기 무시, 일부만 맞아도)으로, 최근 것부터 200건"""
    word = re.sub(r'\s+', '', clean(q.get('q'), 20))
    if not word: raise ApiError('찾을 이름을 입력해주세요')
    like = '%' + word.replace('\\', '').replace('%', '').replace('_', '') + '%'
    with db() as con:
        rows = [dict(r) for r in con.execute(
            '''SELECT d.id, d.received_at, d.sender, d.amount, d.guest_id, d.fee_note, d.linked, g.name guest_name, g.gtype guest_gtype, g.status guest_status,
                      g.token LIKE 'manual-%' guest_manual,
                      g.by_member, CASE WHEN d.grp IS NOT NULL THEN (SELECT GROUP_CONCAT(x.name || CASE WHEN x.status='환불' THEN '(환불)' ELSE '' END, ' · ') FROM guest x WHERE x.grp=d.grp) END grp_names,
                      (SELECT b.title FROM ledger b WHERE b.dep_id=d.id LIMIT 1) book_title
               FROM deposit d LEFT JOIN guest g ON g.id=d.guest_id
               WHERE REPLACE(d.sender,' ','') LIKE ? OR REPLACE(COALESCE(d.fee_note,''),' ','') LIKE ? OR REPLACE(COALESCE(g.name,''),' ','') LIKE ?
               ORDER BY d.id DESC LIMIT 201''', (like, like, like))]
    h.json({'deposits': rows[:200], 'more': len(rows) > 200, 'club_fee': club_fee()})


def admin_deposit_book(h, q, d):
    """미정 입금을 통장관리 수입 내역으로 (돈은 이미 입금 알림으로 잔액에 잡혀 있어 in_bal=0 — 두 번 안 셈)"""
    title = clean(d.get('title'), 40)
    if not title: raise ApiError('항목을 적어주세요')
    with LOCK, db() as con:
        x = con.execute('SELECT * FROM deposit WHERE id=?', (d.get('deposit_id'),)).fetchone()
        if not x: raise ApiError('입금 알림을 찾을 수 없어요', 404)
        if x['amount'] is None: raise ApiError('금액이 없는 알림이에요')
        if x['guest_id'] or x['fee_note'] or con.execute('SELECT 1 FROM ledger WHERE dep_id=?', (x['id'],)).fetchone():
            raise ApiError('이미 처리된 입금이에요')
        con.execute("INSERT INTO ledger(date, kind, title, amount, src, at, created_at, in_bal, dep_id) VALUES (?,'수입',?,?,'manual',?,?,0,?)",
                    (x['received_at'][:10], title, x['amount'], x['received_at'], now(), x['id']))
    h.json({'ok': True})


def admin_deposit_delete(h, q, d):
    """입금 알림 기록 한 줄 삭제 (슈퍼 관리자만). 잔액이 확정된 달(지난달 등)의 알림은 못 지움. 게스트 신청 상태는 그대로, 통장 잔액에서는 빠짐,
    이 알림으로 처리된 회비(fee.deposit_id)는 같이 지움 — 잘못 온 알림이면 회비 현황에서도 빠지게"""
    dep_id = d.get('id')
    with LOCK, db() as con:
        x = con.execute('SELECT received_at FROM deposit WHERE id=?', (dep_id,)).fetchone()
        if x: closed_guard(con, x['received_at'][:7])
        mids = [r[0] for r in con.execute("SELECT DISTINCT member_id FROM fee WHERE deposit_id=? AND kind='납부'", (dep_id,))]
        fees = con.execute("DELETE FROM fee WHERE deposit_id=? AND kind='납부'", (dep_id,)).rowcount
        con.execute('DELETE FROM deposit WHERE id=?', (dep_id,))           # 이번 달 잔액에서 빠짐 (확정된 달은 위에서 막음)
        con.execute('DELETE FROM ledger WHERE dep_id=?', (dep_id,))        # 이 입금으로 넣은 통장관리 수입도
        if mids: sync_since(con, mids)
    h.json({'ok': True, 'fees': fees})


# ── 관리자 폰 알림 (웹 푸시) ─────────────────────────
# 알림을 켠 관리자 폰에 '입금 완료된 게스트'만 알린다. 로그아웃해도 알림 주소는 남아서 계속 받음
try:
    from pywebpush import webpush, WebPushException
    from py_vapid import Vapid02
    from cryptography.hazmat.primitives import serialization
    import base64
    PUSH_OK = True
except ImportError:          # 라이브러리가 없으면 알림 기능만 꺼짐 (나머지는 그대로 동작)
    PUSH_OK = False
VAPID_FILE = os.path.join(DATA, 'vapid_private.pem')


def vapid():
    """푸시 서명 키 (처음에 만들어 볼륨에 보관 — 바뀌면 기존 알림 등록이 모두 무효가 되므로 유지)"""
    if not os.path.exists(VAPID_FILE):
        v = Vapid02(); v.generate_keys(); v.save_key(VAPID_FILE)
    return Vapid02.from_file(VAPID_FILE)


def vapid_public():
    raw = vapid().public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def push_log(msg):
    with open(os.path.join(DATA, 'push.log'), 'a', encoding='utf-8') as f:
        f.write(f'{now()} {msg}\n')


def push_kind(ep):
    return '아이폰' if 'push.apple.com' in ep else '안드로이드' if 'googleapis.com' in ep else '기타'


def push_tag(s):
    """알림 기록·등록 목록에서 같은 아이디의 등록을 구분하는 이름: sangdo(아이폰 ·OPw)"""
    return f"{s['admin_id']}({push_kind(s['endpoint'])} ·{s['endpoint'][-4:]})"


def push_send(s, title, body, key=None):
    """폰 하나에 알림 보내기 → (성공 여부, 실패 이유). 보냄/실패를 push.log 에 남김.
    Urgency: high — 안드로이드가 화면 꺼진 절전(Doze) 상태에서도 바로 띄우게 (보통이면 모았다가 늦게 보여줌)"""
    with db() as con:
        origin = (con.execute("SELECT value FROM setting WHERE key='push_origin'").fetchone() or {'value': ''})['value']
    claims_sub = origin if origin.startswith('https://') else 'mailto:admin@example.com'
    info = {'endpoint': s['endpoint'], 'keys': {'p256dh': s['p256dh'], 'auth': s['auth']}}
    try:
        webpush(info, json.dumps({'title': title, 'body': body}), vapid_private_key=key or vapid(),
                vapid_claims={'sub': claims_sub}, ttl=86400, headers={'Urgency': 'high'})
        push_log(f"보냄 {push_tag(s)} | {title} {body}")
        return True, ''
    except WebPushException as e:
        code = getattr(e.response, 'status_code', None)
        push_log(f"실패 {push_tag(s)} {code} | {title} {body} | {' '.join(str(e).split())[:150]}")
        if code in (404, 410):      # 폰에서 알림을 끊었거나 앱을 지운 경우
            with db() as con: con.execute('DELETE FROM push_sub WHERE endpoint=?', (s['endpoint'],))
            return False, 410
        return False, f'보내기 실패 ({code})'
    except Exception as e:
        push_log(f"실패 {push_tag(s)} | {title} {body} | {' '.join(str(e).split())[:150]}")
        return False, f'보내기 실패 ({str(e)[:60]})'


def push_all(title, body):
    """등록된 관리자 폰 전부에 알림 (응답을 늦추지 않게 따로 실행). 없어진 등록은 지움"""
    if not PUSH_OK: return
    with db() as con:
        subs = [dict(r) for r in con.execute('SELECT * FROM push_sub')]
    if not subs:
        push_log(f'안 보냄(등록된 폰 없음) | {title} {body}')
        return

    def run():
        key = vapid()
        for s in subs: push_send(s, title, body, key)
    threading.Thread(target=run, daemon=True).start()


def notify_group(grp):
    """회원전용 묶음이 한 번에 입금완료 → 알림 한 번: 🏸 게스트 2명 신청 완료 (홍길동 회원) / 이름 · 나이대 · 성별 · 급수"""
    with db() as con:
        rows = con.execute('SELECT name, age, gender, level, by_member FROM guest WHERE grp=? ORDER BY id', (grp,)).fetchall()
    if rows:
        push_all(f"🏸 게스트 {len(rows)}명 신청 완료" + (f" ({rows[0]['by_member']} 회원)" if rows[0]['by_member'] else ''),
                 ' / '.join(f"{g['name']} · {g['age']} · {g['gender']} · {g['level']}" for g in rows))


def notify_paid(gid):
    """입금 완료된 게스트 알림: 이름 · 나이대 · 성별 · 급수"""
    with db() as con:
        g = con.execute('SELECT name, age, gender, level, gtype, by_member FROM guest WHERE id=?', (gid,)).fetchone()
    if g:
        push_all('🏸 게스트 신청 완료', f"{g['name']} · {g['age']} · {g['gender']} · {g['level']}" + (f" · {g['gtype']}" if g['gtype'] else '')
                 + (f" ({g['by_member']} 회원)" if g['by_member'] else ''))


def push_key(h, q, d):
    if not PUSH_OK: raise ApiError('서버에 알림 기능이 아직 설치되지 않았어요', 503)
    h.json({'key': vapid_public()})


def push_subscribe(h, q, d):
    if not PUSH_OK: raise ApiError('서버에 알림 기능이 아직 설치되지 않았어요', 503)
    sub = d.get('sub') or {}
    ep, keys = str(sub.get('endpoint') or ''), sub.get('keys') or {}
    if not ep.startswith(('https://', 'http://127.0.0.1')) or not keys.get('p256dh') or not keys.get('auth'):
        raise ApiError('알림 등록 정보가 맞지 않아요')
    host = h.headers.get('X-Forwarded-Host') or h.headers.get('Host') or ''
    with db() as con:
        con.execute('INSERT OR REPLACE INTO push_sub(endpoint,p256dh,auth,admin_id,created_at) VALUES (?,?,?,?,?)',
                    (ep, keys['p256dh'], keys['auth'], h.session()['id'], now()))
        if host and not host.startswith(('127.', 'localhost')):
            con.execute("INSERT OR REPLACE INTO setting(key,value) VALUES ('push_origin', ?)", ('https://' + host,))
    h.json({'ok': True})


def push_unsubscribe(h, q, d):
    with db() as con:
        con.execute('DELETE FROM push_sub WHERE endpoint=?', (str(d.get('endpoint') or ''),))
    h.json({'ok': True})


def push_test(h, q, d):
    """설정 › 알림 '시험 알림 보내기': 등록된 관리자 폰 전부에 바로 보내고 결과를 알려줌 (사용자 결정 2026-12-09)
    누른 폰의 등록이 끊겨 있으면 410 → 화면이 새로 등록함"""
    if not PUSH_OK: raise ApiError('서버에 알림 기능이 아직 설치되지 않았어요', 503)
    me_ep = str(d.get('endpoint') or '')
    with db() as con:
        subs = [dict(r) for r in con.execute('SELECT * FROM push_sub ORDER BY admin_id, created_at')]
    if not any(x['endpoint'] == me_ep for x in subs):
        raise ApiError('서버에 이 폰이 등록돼 있지 않아요. 알림 받기를 다시 눌러주세요', 404)
    who = h.session()['id']
    key, sent, failed, me_gone = vapid(), 0, [], False
    for x in subs:
        ok, why = push_send(x, '🔔 시험 알림', f'{now()[11:16]} {who}님이 보낸 시험 알림이에요', key)
        if ok: sent += 1
        else:
            failed.append(push_tag(x))
            if why == 410 and x['endpoint'] == me_ep: me_gone = True
    if me_gone: raise ApiError('이 폰의 알림 등록이 끊겨 있었어요', 410)   # 화면이 새로 등록함
    h.json({'ok': True, 'sent': sent, 'failed': failed})


def push_log_view(h, q, d):
    """설정 › 알림 최근 알림 기록 (최신 10줄)"""
    path = os.path.join(DATA, 'push.log')
    lines = []
    if os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            lines = [x.rstrip('\n') for x in f.readlines()[-10:]]
    with db() as con:
        rows = [dict(r) for r in con.execute('SELECT admin_id, endpoint, created_at FROM push_sub ORDER BY admin_id, created_at')]
    # 등록 목록: 아이디 · 폰 종류 · 마지막 확인(앱을 열 때마다 다시 등록하며 갱신) — 주소 전체는 안 보냄
    subs = [{'tag': push_tag(r), 'kind': push_kind(r['endpoint']), 'tail': r['endpoint'][-12:], 'at': r['created_at']} for r in rows]
    h.json({'lines': lines[::-1], 'subs': len(subs), 'list': subs})


# ── 관리자 API ─────────────────────────────────────
USER_INIT_PW = '0000'   # 추가·초기화한 관리자의 처음 비밀번호


def pw_ok(pw, row):
    return secrets.compare_digest(hash_pw(pw, row['salt']), row['hash'])


# 보기 전용 관리자도 할 수 있는 것: 로그아웃·내 비밀번호·내 폰 알림
VIEWER_OK = ('/api/admin/logout', '/api/admin/password', '/api/admin/push/subscribe', '/api/admin/push/unsubscribe', '/api/admin/push/test')


def me_info(sess):
    return {'ok': True, 'id': sess['id'], 'super': sess['super'], 'must_change': sess['must_change'],
            'viewer': bool(sess.get('viewer')),
            'env': bool(sess['super'] and env_admin())}


def admin_login(h, q, d):
    uid, pw = clean(d.get('id')), str(d.get('pw') or '')
    conf = admin_conf()
    sess = None
    # 아이디는 대소문자 구분 없이 (휴대폰 키보드가 첫 글자를 대문자로 바꾸는 경우)
    if uid.lower() == conf['id'].lower():
        if pw_ok(pw, conf):
            sess = {'id': conf['id'], 'super': True, 'must_change': False}
    else:
        with db() as con:
            row = con.execute('SELECT * FROM admin_user WHERE lower(id)=lower(?)', (uid,)).fetchone()
        if row and pw_ok(pw, row):
            sess = {'id': row['id'], 'super': False, 'must_change': bool(row['must_change']), 'viewer': bool(row['viewer'])}
    if not sess: raise ApiError('아이디 또는 비밀번호가 맞지 않아요', 401)
    sid = secrets.token_urlsafe(24)
    SESSIONS[sid] = sess
    secure = '' if h.is_local() else ' Secure;'
    h.json(me_info(sess), headers={'Set-Cookie': f'gp_admin={sid}; Path=/; HttpOnly;{secure} SameSite=Lax; Max-Age=43200'})


def admin_me(h, q, d):
    h.json(me_info(h.session()))


def admin_logout(h, q, d):
    SESSIONS.pop(h.cookie('gp_admin') or '', None)
    h.json({'ok': True}, headers={'Set-Cookie': 'gp_admin=; Path=/; Max-Age=0'})


def drop_sessions(uid):
    """그 관리자의 로그인을 모두 끊음 (비밀번호 초기화·삭제 때)"""
    for sid in [s for s, v in SESSIONS.items() if v['id'] == uid and not v['super']]:
        SESSIONS.pop(sid, None)


# ── 관리자 관리 (슈퍼 관리자만) ─────────────────────
def users_list(h, q, d):
    with db() as con:
        rows = [dict(r) for r in con.execute('SELECT id, must_change, viewer, created_at FROM admin_user ORDER BY created_at')]
    h.json({'users': rows, 'super_id': admin_conf()['id']})


def users_add(h, q, d):
    uid = clean(d.get('id'), 20)
    if not re.fullmatch(r'[0-9A-Za-z가-힣_.-]{2,20}', uid):
        raise ApiError('아이디는 2~20자 한글·영문·숫자로 해주세요')
    if uid.lower() == admin_conf()['id'].lower():
        raise ApiError('슈퍼 관리자 아이디와 같아요')
    salt = secrets.token_hex(16)
    try:
        with db() as con:
            if con.execute('SELECT 1 FROM admin_user WHERE lower(id)=lower(?)', (uid,)).fetchone():
                raise sqlite3.IntegrityError
            con.execute('INSERT INTO admin_user(id, salt, hash, must_change, created_at) VALUES (?,?,?,1,?)',
                        (uid, salt, hash_pw(USER_INIT_PW, salt), now()))
    except sqlite3.IntegrityError:
        raise ApiError('이미 있는 아이디예요')
    h.json({'ok': True})


def users_reset(h, q, d):
    uid = clean(d.get('id'), 20)
    salt = secrets.token_hex(16)
    with db() as con:
        n = con.execute('UPDATE admin_user SET salt=?, hash=?, must_change=1 WHERE id=?',
                        (salt, hash_pw(USER_INIT_PW, salt), uid)).rowcount
    if not n: raise ApiError('없는 아이디예요', 404)
    drop_sessions(uid)
    h.json({'ok': True})


def users_perm(h, q, d):
    """슈퍼 관리자가 관리자 권한을 바꿈: viewer=1 이면 보기만, 0 이면 수정도 가능"""
    uid, viewer = clean(d.get('id'), 20), 1 if d.get('viewer') else 0
    with db() as con:
        n = con.execute('UPDATE admin_user SET viewer=? WHERE id=?', (viewer, uid)).rowcount
    if not n: raise ApiError('없는 아이디예요', 404)
    for s in SESSIONS.values():                      # 로그인 중이면 바로 적용
        if s['id'].lower() == uid.lower(): s['viewer'] = bool(viewer)
    h.json({'ok': True})


def users_delete(h, q, d):
    uid = clean(d.get('id'), 20)
    with db() as con:
        n = con.execute('DELETE FROM admin_user WHERE id=?', (uid,)).rowcount
        if n: con.execute('DELETE FROM push_sub WHERE lower(admin_id)=lower(?)', (uid,))   # 삭제된 관리자 폰 알림도 끊음
    if not n: raise ApiError('없는 아이디예요', 404)
    drop_sessions(uid)
    h.json({'ok': True})


def admin_guests(h, q, d):
    date = q.get('date') or settings()['meet_date']
    size = max(1, min(int(q.get('size') or 8), 50))
    page = max(1, int(q.get('page') or 1))
    status = q.get('status') or ''        # '' | 입금대기 | 신청완료
    where, args = 'meet_date=?', [date]
    if status in ('입금대기', '신청완료'):
        where += ' AND status=?'; args.append(status)
    with db() as con:
        total = con.execute(f'SELECT COUNT(*) FROM guest WHERE {where}', args).fetchone()[0]
        pages = max(1, -(-total // size)); page = min(page, pages)
        # 입금대기를 먼저, 그다음 신청 순서
        rows = [dict(r) for r in con.execute(
            f'''SELECT id,name,phone4,age,gender,level,gtype,pay_name,fee,status,created_at,paid_at,refund_at,token LIKE 'manual-%' manual,by_member,
                (SELECT COUNT(*) FROM guest x WHERE x.grp=guest.grp AND guest.grp<>'') grp_n FROM guest WHERE {where}
                ORDER BY CASE status WHEN '입금대기' THEN 0 WHEN '환불' THEN 2 ELSE 1 END, id LIMIT ? OFFSET ?''', args + [size, (page - 1) * size])]
        paid_sum = con.execute("SELECT COALESCE(SUM(fee),0) FROM guest WHERE meet_date=? AND status='신청완료'", (date,)).fetchone()[0]
    h.json({'date': date, 'guests': rows, 'counts': counts(date), 'paid_sum': paid_sum, 'page': page, 'pages': pages, 'total': total})


def admin_add(h, q, d):
    """관리자 수기 입력: 입금대기로 명단에 추가 (자리 수 제한·주말 휴무와 상관없이). 입금 알림에서 추가하면 입금완료"""
    date = clean(d.get('date'), 10)
    name = clean(d.get('name'), 10)
    age, gender, level = clean(d.get('age')), clean(d.get('gender')), clean(d.get('level'))
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date): raise ApiError('날짜가 잘못됐어요')
    if not name: raise ApiError('이름을 입력해주세요')
    if age not in ('10대', '20대', '30대', '40대', '50대', '60대'): raise ApiError('나이대를 골라주세요')
    if gender not in ('남', '여'): raise ApiError('성별을 골라주세요')
    if level not in ('A', 'B', 'C', 'D', '초심'): raise ApiError('급수를 골라주세요')
    gtype = clean(d.get('gtype'))
    if gtype not in ('회원', '소모임', '당근', '기타'): raise ApiError('게스트 유형을 골라주세요')
    try: fee = int(str(d.get('fee', '')).replace(',', ''))
    except ValueError: raise ApiError('금액을 숫자로 입력해주세요')
    if not 0 <= fee <= 1000000: raise ApiError('금액이 너무 커요')
    dep_id = d.get('deposit_id')
    with LOCK, db() as con:
        by_member = ''
        if gtype == '회원' and d.get('member_id'):   # 어느 회원의 게스트인지 (선택, 사용자 결정 2026-12-17)
            m = con.execute("SELECT name FROM member WHERE id=? AND status<>'탈퇴'", (str(d.get('member_id')),)).fetchone()
            if not m: raise ApiError('고른 회원을 찾을 수 없어요', 404)
            by_member = m['name']
        dep = None
        if dep_id:   # 입금 알림에서 바로 추가: 그 알림과 연결하고 입금 시각을 그대로 씀
            dep = con.execute('SELECT id, received_at, guest_id, fee_note FROM deposit WHERE id=?', (dep_id,)).fetchone()
            if not dep: raise ApiError('입금 알림을 찾을 수 없어요', 404)
            if dep['guest_id'] or dep['fee_note']: raise ApiError('이미 처리된 입금이에요', 409)
        if con.execute("SELECT 1 FROM guest WHERE meet_date=? AND REPLACE(name,' ','')=? AND status<>'환불'",
                       (date, name.replace(' ', ''))).fetchone():
            raise ApiError('이미 같은 이름이 이 날 명단에 있어요', 409)
        pay_name, n = name, 1
        while con.execute('SELECT 1 FROM guest WHERE meet_date=? AND pay_name=?', (date, pay_name)).fetchone():
            n += 1; pay_name = f'{name}{n}'
        # 수기 입력은 입금대기로 → 입금 알림과 연결하면 입금완료 (사용자 결정 2026-12-17). 입금 알림에서 바로 추가하면 입금완료
        cur = con.execute("INSERT INTO guest(meet_date,name,phone4,age,gender,level,gtype,pay_name,fee,status,token,created_at,paid_at,by_member)"
                          " VALUES (?,?,'',?,?,?,?,?,?,?,?,?,?,?)",
                          (date, name, age, gender, level, gtype, pay_name, fee, '신청완료' if dep else '입금대기',
                           'manual-' + secrets.token_urlsafe(9), now(), dep['received_at'] if dep else None, by_member))
        if dep: con.execute('UPDATE deposit SET guest_id=? WHERE id=?', (cur.lastrowid, dep['id']))
    h.json({'ok': True, 'id': cur.lastrowid})


def admin_mark(h, q, d):
    paid = bool(d.get('paid'))
    with db() as con:
        was = con.execute('SELECT status FROM guest WHERE id=?', (d.get('id'),)).fetchone()
        con.execute('UPDATE guest SET status=?, paid_at=? WHERE id=?',
                    ('신청완료' if paid else '입금대기', now() if paid else None, d.get('id')))
    if paid and was and was['status'] == '입금대기':
        notify_paid(d.get('id'))
    h.json({'ok': True})


def refund_names(raw):
    """환불 줄 raw('refund:이름|입금자명') → 받는 사람 후보 이름들"""
    return [x for x in str(raw or '')[7:].split('|') if x] if str(raw or '').startswith('refund:') else []


def name_hit(who, names):
    who = re.sub(r'\s', '', who or '')
    return any(n and (n in who or who in n) for n in (re.sub(r'\s', '', x) for x in names)) if who else False


def admin_delete(h, q, d):
    """게스트 삭제. refund=True 면 환불: 게스트비만큼 통장관리 지출 '게스트 환불 · 이름' 으로 넣어 잔액에서 뺌 (사용자 결정 2026-12-08)
    은행 출금 알림과 두 번 빠지지 않게: 최근 7일 안에 같은 금액·받는 사람 이름이 맞는 출금 알림이 있으면 그 줄을 환불로 바꿈
    (환불을 먼저 누르고 출금 알림이 나중에 오면 process_hook 에서 이 환불 줄에 합침)"""
    with LOCK, db() as con:
        g = con.execute('SELECT * FROM guest WHERE id=?', (d.get('id'),)).fetchone()
        if not g: raise ApiError('이미 지워진 게스트예요')
        msg = '삭제했어요'
        if d.get('refund'):
            if g['status'] != '신청완료' or not g['fee']: raise ApiError('입금완료된 게스트만 환불할 수 있어요')
            t, title = now(), f"게스트 환불 · {g['name']}"
            names = [g['name'], g['pay_name']]
            since = (datetime.strptime(t, '%Y-%m-%d %H:%M:%S') - timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S')
            bank = [r for r in con.execute("SELECT id, title FROM ledger WHERE kind='지출' AND src='bank' AND amount=? AND COALESCE(at, created_at)>=? AND title NOT LIKE '게스트 환불 · %' ORDER BY id DESC",
                                          (g['fee'], since)) if name_hit(r['title'], names)]
            if bank:
                con.execute('UPDATE ledger SET title=? WHERE id=?', (title, bank[0]['id']))
                msg = f"환불했어요 · 출금 알림({g['fee']:,}원)을 환불로 바꿨어요"
            else:
                con.execute("INSERT INTO ledger(date, kind, title, amount, src, at, raw, created_at, in_bal) VALUES (?,'지출',?,?,'manual',?,?,?,1)",
                            (t[:10], title, g['fee'], t, 'refund:' + '|'.join(names), t))
                msg = f"환불했어요 · 통장 잔액에서 {g['fee']:,}원 뺐어요"
            con.execute("UPDATE guest SET status='환불', refund_at=? WHERE id=?", (t, g['id']))   # 명단엔 '환불'로 남김 (사용자 결정 2026-12-08)
        else:
            con.execute('DELETE FROM guest WHERE id=?', (g['id'],))
    h.json({'ok': True, 'msg': msg})


PAID_SQL = "COALESCE(paid_on, ym || '-01')"   # 회비를 낸 날 (날짜 없는 예전 기록은 그 회비 달 1일)


def admin_stats_people(h, q, d):
    """통계에서 사람 수를 눌렀을 때: 누가 냈는지 이름 목록 (게스트비·회비 둘 다)
    key 가 있으면 그 줄(일별=날짜, 월별=YYYY-MM), 없으면 그 기간 전체(일별=month, 월별=year)"""
    kind, mode, key = q.get('kind') or '', q.get('mode') or 'day', q.get('key') or ''
    month, year = q.get('month') or today()[:7], q.get('year') or today()[:4]
    if not re.fullmatch(r'(\d{4}(-\d{2}(-\d{2})?)?)?', key) or not re.fullmatch(r'\d{4}-\d{2}', month) or not re.fullmatch(r'\d{4}', year):
        raise ApiError('조건이 잘못됐어요')
    out = []
    with db() as con:
        if kind == 'club':
            # 입금한 달 기준: 일별 줄 = 그 날 낸 사람, 월별 줄 = 그 달 낸 사람, 전체 = 그 기간 (선납분 포함)
            P = PAID_SQL.replace('paid_on', 'f.paid_on').replace('ym ||', 'f.ym ||')
            if mode == 'day':
                where, args = (f'{P}=?', [key]) if key else (f'substr({P},1,7)=?', [month])
            else:
                where, args = (f'substr({P},1,7)=?', [key]) if key else (f'substr({P},1,4)=?', [year])
            rows = con.execute(f'''SELECT m.name, m.role, f.ym, f.paid_on, f.amount FROM fee f JOIN member m ON m.id=f.member_id
                                   WHERE f.kind='납부' AND {where} ORDER BY m.sort, f.ym''', args).fetchall()
            per = {}
            for r in rows:
                p = per.setdefault(r['name'], {'name': r['name'], 'role': r['role'], 'yms': [], 'paid': set(), 'amount': 0})
                p['yms'].append(r['ym']); p['paid'].add(r['paid_on'] or r['ym'] + '-01'); p['amount'] += r['amount'] or 0
            for p in per.values():
                yms = p['yms']
                mon = lambda ym: f"{'' if ym[:4] == yms[0][:4] else ym[2:4] + '년 '}{int(ym[5:])}"
                months = f"{int(yms[0][5:])}월분" if len(yms) == 1 else f"{len(yms)}개월분 ({int(yms[0][5:])}~{mon(yms[-1])}월)"
                paid = sorted(p['paid'])
                pre = any(ym > paid[0][:7] for ym in yms)
                when = f" · {int(paid[0][5:7])}/{int(paid[0][8:10])} 납부" if len(paid) == 1 else f" · {len(paid)}번 납부"
                out.append({'name': p['name'], 'tag': p['role'], 'detail': months + when + (' (선납)' if pre else ''),
                            'amount': p['amount'], 'units': len(yms)})
        else:
            if mode == 'day':
                where, args = ('meet_date=?', [key]) if key else ('substr(meet_date,1,7)=?', [month])
            else:
                where, args = ('substr(meet_date,1,7)=?', [key]) if key else ('substr(meet_date,1,4)=?', [year])
            for r in con.execute(f'''SELECT name, age, gender, level, gtype, fee, meet_date FROM guest
                                     WHERE status='신청완료' AND {where} ORDER BY meet_date, paid_at, id''', args):
                lv = r['level'] + ('' if r['level'] == '초심' else '급')
                day = '' if (mode == 'day' and key) else f"{int(r['meet_date'][5:7])}/{int(r['meet_date'][8:10])} · "
                out.append({'name': r['name'], 'tag': r['gtype'], 'detail': f"{day}{r['age']} · {r['gender']} · {lv}", 'amount': r['fee']})
    h.json({'people': out, 'total': sum(p['amount'] or 0 for p in out), 'units': sum(p.get('units', 1) for p in out)})


def admin_stats(h, q, d):
    mode = q.get('mode', 'day')
    if q.get('kind') == 'club':
        # 회비는 '입금한 달' 기준 (사용자 결정 2026-11-24, 보고서 수입): 선납도 낸 달에 전부 잡음
        #  count = 낸 사람 수, units = 명분 (회비 1달 = 1명분, 3개월 선납이면 3명분)
        P = PAID_SQL
        if mode == 'month':
            key, rng = f'substr({P},1,7)', (f'substr({P},1,4)', q.get('year') or today()[:4])
        else:
            key, rng = P, (f'substr({P},1,7)', q.get('month') or today()[:7])
        with db() as con:
            rows = [{'key': r['k'], 'count': r['n'], 'units': r['u'], 'sum': r['s'] or 0} for r in con.execute(
                f"SELECT {key} k, COUNT(DISTINCT member_id) n, COUNT(*) u, SUM(amount) s FROM fee WHERE kind='납부' AND {rng[0]}=? GROUP BY k ORDER BY k", (rng[1],))]
            people = con.execute(f"SELECT COUNT(DISTINCT member_id) FROM fee WHERE kind='납부' AND {rng[0]}=?", (rng[1],)).fetchone()[0]
        return h.json({'mode': mode, 'kind': 'club', 'rows': rows, 'total_count': people,
                       'total_units': sum(r['units'] for r in rows), 'total_sum': sum(r['sum'] for r in rows)})
    if mode == 'month':
        year = q.get('year') or today()[:4]
        sql = '''SELECT substr(meet_date,1,7) k, COUNT(*) n, SUM(fee) s FROM guest
                 WHERE status='신청완료' AND substr(meet_date,1,4)=? GROUP BY k ORDER BY k'''
        arg = year
    else:
        month = q.get('month') or today()[:7]
        sql = '''SELECT meet_date k, COUNT(*) n, SUM(fee) s FROM guest
                 WHERE status='신청완료' AND substr(meet_date,1,7)=? GROUP BY k ORDER BY k'''
        arg = month
    with db() as con:
        rows = [{'key': r['k'], 'count': r['n'], 'sum': r['s'] or 0} for r in con.execute(sql, (arg,))]
    h.json({'mode': mode, 'rows': rows, 'total_count': sum(r['count'] for r in rows), 'total_sum': sum(r['sum'] for r in rows)})


def admin_settings_get(h, q, d):
    s = settings(defaults=True)
    out = {k: s[k] for k in SETTING_KEYS}
    out['today'] = today()
    h.json(out)


def admin_settings_save(h, q, d):
    vals = {k: clean(d.get(k), 300) for k in SETTING_KEYS if k in d and k != 'meet_date'}
    if 'account_no' in vals: vals['account_no'] = re.sub(r'\D', '', vals['account_no'])
    if 'fee' in vals and not vals['fee'].isdigit(): raise ApiError('게스트비는 숫자로 입력해주세요')
    if 'max_guests' in vals and not vals['max_guests'].isdigit(): raise ApiError('정원은 숫자로 입력해주세요')
    if vals.get('apply_until') and not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', vals['apply_until']): raise ApiError('마감 시간은 18:00 처럼 넣어주세요')
    if 'club_fee' in vals and (not vals['club_fee'].isdigit() or int(vals['club_fee']) <= 0): raise ApiError('회비는 0보다 큰 숫자로 입력해주세요')
    if vals.get('kakao_link') and not vals['kakao_link'].startswith('https://'): raise ApiError('카카오페이 링크는 https:// 로 시작해야 해요')
    with db() as con:
        for k, v in vals.items():
            con.execute('UPDATE setting SET value=? WHERE key=?', (v, k))
    h.json({'ok': True})


def admin_days(h, q, d):
    """캘린더: 그 달에 따로 연 날 목록"""
    month = q.get('month') or today()[:7]
    if not re.fullmatch(r'\d{4}-\d{2}', month): raise ApiError('달 형식이 잘못됐어요')
    with db() as con:
        rows = [dict(r) for r in con.execute('SELECT date,title,time,place,fee,max_guests,off FROM meet_day WHERE substr(date,1,7)=? ORDER BY date', (month,))]
    h.json({'month': month, 'today': today(), 'days': rows})


def admin_day_save(h, q, d):
    date = clean(d.get('date'), 10)
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date): raise ApiError('날짜가 잘못됐어요')
    if date < today(): raise ApiError('지난 날짜는 열 수 없어요')
    title, time_, place = clean(d.get('title'), 30), clean(d.get('time'), 30), clean(d.get('place'), 60)
    fee, mx = clean(d.get('fee')).replace(',', ''), clean(d.get('max_guests'))
    if not title: raise ApiError('모임 이름을 입력해주세요')
    if not fee.isdigit(): raise ApiError('게스트비는 숫자로 입력해주세요')
    if not mx.isdigit(): raise ApiError('정원은 숫자로 입력해주세요')
    with db() as con:
        con.execute('INSERT OR REPLACE INTO meet_day(date,title,time,place,fee,max_guests,created_at,off) VALUES (?,?,?,?,?,?,?,0)',
                    (date, title, time_, place, fee, mx, now()))
    h.json({'ok': True})


def admin_day_off(h, q, d):
    """그날 쉬는 날로 닫기. 평일은 '쉼' 표시를 남기고, 주말은 연 기록만 지움"""
    date = clean(d.get('date'), 10)
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date): raise ApiError('날짜가 잘못됐어요')
    if date < today(): raise ApiError('지난 날짜는 바꿀 수 없어요')
    with db() as con:
        if datetime.strptime(date, '%Y-%m-%d').weekday() < 5:
            con.execute("INSERT OR REPLACE INTO meet_day(date,title,time,place,fee,max_guests,created_at,off) VALUES (?,'','','','0','0',?,1)", (date, now()))
        else:
            con.execute('DELETE FROM meet_day WHERE date=?', (date,))
        n = con.execute('SELECT COUNT(*) FROM guest WHERE meet_date=?', (date,)).fetchone()[0]
    h.json({'ok': True, 'guests': n})


def admin_day_delete(h, q, d):
    with db() as con:
        con.execute('DELETE FROM meet_day WHERE date=?', (clean(d.get('date'), 10),))
    h.json({'ok': True})


# ── 클럽 회원·회비 ─────────────────────────────────
DEFAULT_ROLES = ['고문', '회장', '부회장', '총무', '부총무', '재무', '부재무']


def this_ym():
    return today()[:7]


def club_fee():
    try: return int(settings(defaults=True).get('club_fee') or 25000)
    except ValueError: return 25000


def get_roles(con):
    r = con.execute("SELECT value FROM setting WHERE key='roles'").fetchone()
    try: return json.loads(r['value']) if r else list(DEFAULT_ROLES)
    except ValueError: return list(DEFAULT_ROLES)


def set_roles(con, roles):
    con.execute("INSERT OR REPLACE INTO setting(key, value) VALUES ('roles', ?)", (json.dumps(roles, ensure_ascii=False),))


def back_to_active(con, ids):
    """회비가 들어온 병가·출장 회원은 상태를 '활동'으로 (사용자 결정 2026-12-01). 바꾼 사람이 있으면 ' (병가 해제: 홍길동)'"""
    done = []
    for mid in ids:
        m = con.execute("SELECT name, status FROM member WHERE id=? AND status IN ('병가','출장')", (mid,)).fetchone()
        if m:
            con.execute("UPDATE member SET status='활동' WHERE id=?", (mid,)); done.append(f"{m['status']} 해제: {m['name']}")
    return f" ({', '.join(done)})" if done else ''


def fill_status_months(con):
    """병가·출장 중인 회원은 그 상태가 이어지는 달을 기록으로 채움 (지난 달이 '미납'으로 보이지 않게)"""
    ym_now = this_ym()
    for m in con.execute("SELECT id, status FROM member WHERE status IN ('병가','출장')").fetchall():
        last = con.execute('SELECT MAX(ym) FROM fee WHERE member_id=?', (m['id'],)).fetchone()[0]
        ym = club.ym_add(last, 1) if last else ym_now
        while ym <= ym_now:
            con.execute('INSERT OR IGNORE INTO fee(member_id, ym, kind) VALUES (?,?,?)', (m['id'], ym, m['status']))
            ym = club.ym_add(ym, 1)


def sync_since(con, ids=None):
    """회원 시작 달(since)을 회비 기록에 맞춤 — 시작 달 전에는 '미납'이 안 뜸
    - 시작 달보다 먼저 낸 달이 있으면 그 달부터 회원
    - 그 달 15일 이후 가입했는데 가입한 달은 안 내고 다음 달 이후부터 냈으면(선납 등) 처음 낸 달부터 회원"""
    q = 'SELECT id, since, created_at FROM member' + (f" WHERE id IN ({','.join('?' * len(ids))})" if ids else '')
    for m in con.execute(q, tuple(ids or ())).fetchall():
        if not m['since']: continue
        yms = [r[0] for r in con.execute("SELECT ym FROM fee WHERE member_id=? AND kind='납부' ORDER BY ym", (m['id'],))]
        if not yms: continue
        new = m['since']
        if yms[0] < new:
            new = yms[0]
        elif yms[0] > new and club.first_due(new, m['created_at']) != new and not con.execute(
                'SELECT 1 FROM fee WHERE member_id=? AND ym=?', (m['id'], new)).fetchone():
            new = yms[0]
        if new != m['since']:
            con.execute('UPDATE member SET since=? WHERE id=?', (new, m['id']))


def member_rows(con):
    out = {}
    for r in con.execute('SELECT member_id, ym, kind FROM fee'):
        out.setdefault(r['member_id'], {})[r['ym']] = r['kind']
    return out


def member_backs(con):
    """{회원: [{left_ym, back_on, due}]} 복귀 기록 (오래된 순). due = 회비를 다시 내는 달"""
    out = {}
    for r in con.execute('SELECT member_id, left_ym, back_on FROM member_back ORDER BY back_on, id'):
        out.setdefault(r['member_id'], []).append(
            {'left_ym': r['left_ym'], 'back_on': r['back_on'], 'due': club.back_due(r['back_on'])})
    return out


def record_back(con, mid):
    """오늘 날짜로 복귀 기록. 예전 탈퇴 표시는 남기고, 이번 달부터의 탈퇴 표시만 지움"""
    ym = this_ym()
    rows = member_rows(con).get(mid, {})
    left = club.open_left(rows, member_backs(con).get(mid, []))
    if not left:      # 회비를 낸 달에 탈퇴하면 탈퇴 표시가 없음 → 마지막으로 낸 달을 탈퇴한 달로 봄
        left = max((y for y, k in rows.items() if k == '납부' and y <= ym), default=ym)
    con.execute("DELETE FROM fee WHERE member_id=? AND kind='탈퇴' AND ym>=?", (mid, ym))
    con.execute('INSERT INTO member_back(member_id, left_ym, back_on) VALUES (?,?,?)', (mid, min(left, ym), today()))


def auto_fee(con, dep_id, sender, amount):
    """입금 → 회비 자동 처리. 처리했으면 '홍길동 11월' 같은 설명, 판단이 안 서면 None (미정)"""
    fee = club_fee()
    if not amount or amount < fee:
        return None
    mems = [dict(r) for r in con.execute("SELECT id, name, status, since FROM member WHERE status<>'탈퇴'")]
    backs = member_backs(con)
    for m in mems:
        if m['id'] in backs: m['due'] = backs[m['id']][-1]['due']
    fill_status_months(con)      # 병가·출장 달을 먼저 기록 → 이번 달 회비면 그 칸을 납부로 바꿈
    plan = club.plan_fee(sender, amount, fee, mems, member_rows(con), this_ym(), today())
    if not plan:
        return None
    for mid, yms in plan:
        for ym in yms:
            con.execute('INSERT OR REPLACE INTO fee(member_id, ym, kind, paid_on, amount, deposit_id) VALUES (?,?,?,?,?,?)',
                        (mid, ym, '납부', today(), fee, dep_id))
    note = club.plan_text(plan, {m['id']: m['name'] for m in mems}, this_ym()) + back_to_active(con, [mid for mid, _ in plan])
    con.execute('UPDATE deposit SET fee_note=? WHERE id=?', (note, dep_id))
    sync_since(con, [mid for mid, _ in plan])
    return note


def admin_club(h, q, d):
    """회원·회비 화면에 필요한 것 한 번에: 회원, 모든 회비 기록, 역할 목록, 회비 금액"""
    with LOCK, db() as con:
        fill_status_months(con)
        members = [dict(r) for r in con.execute('SELECT id, name, role, status, exempt, sort, since FROM member ORDER BY sort, id')]
        backs = member_backs(con)
        for m in members: m['backs'] = backs.get(m['id'], [])
        fees = [dict(r) for r in con.execute('SELECT member_id m, ym, kind, paid_on, amount, deposit_id FROM fee')]
        roles = get_roles(con)
    h.json({'members': members, 'fees': fees, 'roles': roles, 'fee': club_fee(), 'ym': this_ym(), 'today': today()})


def admin_member_save(h, q, d):
    name = re.sub(r'\s+', '', clean(d.get('name'), 20))
    role, status = clean(d.get('role'), 20), clean(d.get('status')) or '활동'
    if not name: raise ApiError('이름을 입력해주세요')
    if status not in ('활동', '병가', '출장', '탈퇴'): raise ApiError('상태를 골라주세요')
    exempt, mid, ym = 1 if d.get('exempt') else 0, d.get('id'), this_ym()
    with LOCK, db() as con:
        if role and role not in get_roles(con): raise ApiError('없는 역할이에요')
        dup = con.execute('SELECT 1 FROM member WHERE name=? AND id<>?', (name, mid or 0)).fetchone()
        if dup: raise ApiError('같은 이름의 회원이 있어요. 구분되게 적어주세요 (예: 김민수B)', 409)
        back = undone = False
        if mid:
            old = con.execute('SELECT id, status FROM member WHERE id=?', (mid,)).fetchone()
            if not old: raise ApiError('없는 회원이에요', 404)
            mid = old['id']
            con.execute('UPDATE member SET name=?, role=?, status=?, exempt=? WHERE id=?', (name, role, status, exempt, mid))
            if old['status'] == '탈퇴' and status != '탈퇴':
                # 지난달 이전에 탈퇴한 회원을 상태로 되돌려도 복귀로 기록 (이번 달 탈퇴는 잘못 누른 것으로 보고 그냥 취소)
                left = club.open_left(member_rows(con).get(mid, {}), member_backs(con).get(mid, []))
                if left and left < ym:
                    record_back(con, mid); back = True
            elif old['status'] != '탈퇴' and status == '탈퇴':
                # 이번 달에 복귀한 회원을 다시 탈퇴로 바꾸면 그 복귀를 취소 (잘못 누른 것). 복귀 뒤 회비를 냈으면 진짜 탈퇴로 봄
                b = con.execute('SELECT id, left_ym FROM member_back WHERE member_id=? AND substr(back_on,1,7)=? ORDER BY id DESC', (mid, ym)).fetchone()
                if b and not con.execute("SELECT 1 FROM fee WHERE member_id=? AND kind='납부' AND ym>=?", (mid, ym)).fetchone():
                    con.execute('DELETE FROM member_back WHERE id=?', (b['id'],))
                    undone = bool(con.execute("SELECT 1 FROM fee WHERE member_id=? AND ym=? AND kind='탈퇴' AND ym<?", (mid, b['left_ym'], ym)).fetchone())
        else:
            srt = con.execute('SELECT COALESCE(MAX(sort),0)+1 FROM member').fetchone()[0]
            mid = con.execute('INSERT INTO member(name, role, status, exempt, sort, since, created_at) VALUES (?,?,?,?,?,?,?)',
                              (name, role, status, exempt, srt, club.first_due(ym, today()), now())).lastrowid
        # 이번 달 기록: 병가·출장·탈퇴면 그 상태로 (낸 기록이 있으면 그대로), 활동으로 돌아오면 이번 달 상태 기록을 지움
        cur = con.execute('SELECT kind FROM fee WHERE member_id=? AND ym=?', (mid, ym)).fetchone()
        if undone:              # 원래 탈퇴한 달 표시가 남아 있으니 이번 달 칸은 비움
            con.execute("DELETE FROM fee WHERE member_id=? AND ym=? AND kind<>'납부'", (mid, ym))
        elif status != '활동' and (not cur or cur['kind'] != '납부'):
            con.execute('INSERT OR REPLACE INTO fee(member_id, ym, kind) VALUES (?,?,?)', (mid, ym, status))
        if status == '활동' and cur and cur['kind'] in ('병가', '출장', '탈퇴'):
            con.execute('DELETE FROM fee WHERE member_id=? AND ym=?', (mid, ym))
        if status != '탈퇴':     # 탈퇴를 되돌리면 이후 달의 탈퇴 표시도 지움
            con.execute("DELETE FROM fee WHERE member_id=? AND kind='탈퇴' AND ym>=?", (mid, ym))
    h.json({'ok': True, 'id': mid, 'back': today() if back else ''})


def admin_member_back(h, q, d):
    """탈퇴 회원 복귀: 오늘 날짜로 복귀 기록 + 상태 '활동'. 15일 전이면 이번 달부터, 15일부터는 다음 달부터 회비"""
    with LOCK, db() as con:
        m = con.execute('SELECT id, name, status FROM member WHERE id=?', (d.get('id'),)).fetchone()
        if not m: raise ApiError('없는 회원이에요', 404)
        if m['status'] != '탈퇴': raise ApiError('탈퇴한 회원이 아니에요', 409)
        record_back(con, m['id'])
        con.execute("UPDATE member SET status='활동' WHERE id=?", (m['id'],))
    h.json({'ok': True, 'name': m['name'], 'back': today(), 'due': club.back_due(today())})


def admin_member_delete(h, q, d):
    with LOCK, db() as con:
        con.execute('DELETE FROM member_back WHERE member_id=?', (d.get('id'),))
        con.execute('DELETE FROM fee WHERE member_id=?', (d.get('id'),))
        con.execute('DELETE FROM member WHERE id=?', (d.get('id'),))
    h.json({'ok': True})


def admin_role_add(h, q, d):
    name = re.sub(r'\s+', '', clean(d.get('name'), 10))
    if not name: raise ApiError('역할 이름을 입력해주세요')
    with db() as con:
        roles = get_roles(con)
        if name in roles: raise ApiError('이미 있는 역할이에요')
        set_roles(con, roles + [name])
    h.json({'ok': True})


def admin_role_delete(h, q, d):
    name = clean(d.get('name'), 10)
    with db() as con:
        if con.execute('SELECT 1 FROM member WHERE role=?', (name,)).fetchone():
            raise ApiError('이 역할을 맡은 회원이 있어서 지울 수 없어요')
        set_roles(con, [r for r in get_roles(con) if r != name])
    h.json({'ok': True})


def admin_fee_set(h, q, d):
    """회비 현황 칸 하나 직접 바꾸기: kind '' 이면 기록 지움(미납)"""
    mid, ym, kind = d.get('member_id'), clean(d.get('ym'), 7), clean(d.get('kind'))
    if not re.fullmatch(r'\d{4}-\d{2}', ym): raise ApiError('달이 잘못됐어요')
    with LOCK, db() as con:
        if not kind:
            con.execute('DELETE FROM fee WHERE member_id=? AND ym=?', (mid, ym))
        elif kind == '납부':
            paid_on = clean(d.get('paid_on'), 10) or today()
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', paid_on): raise ApiError('납부일이 잘못됐어요')
            con.execute('INSERT OR REPLACE INTO fee(member_id, ym, kind, paid_on, amount) VALUES (?,?,?,?,?)',
                        (mid, ym, '납부', paid_on, club_fee()))
        elif kind in ('병가', '출장', '탈퇴'):
            con.execute('INSERT OR REPLACE INTO fee(member_id, ym, kind) VALUES (?,?,?)', (mid, ym, kind))
        else:
            raise ApiError('상태가 잘못됐어요')
        sync_since(con, [mid])
    h.json({'ok': True})


def admin_fee_undo(h, q, d):
    """입금 알림의 회비 처리 취소: 그 알림으로 들어간 회비 기록을 지우고 '미정'으로 되돌림 (입금 기록·잔액은 그대로)
    → 회비로 처리 창에서 다시 나눠 처리"""
    dep_id = d.get('deposit_id')
    with LOCK, db() as con:
        dep = con.execute('SELECT fee_note FROM deposit WHERE id=?', (dep_id,)).fetchone()
        if not dep: raise ApiError('입금 알림을 찾을 수 없어요', 404)
        if not dep['fee_note']: raise ApiError('회비로 처리된 입금이 아니에요')
        mids = [r[0] for r in con.execute("SELECT DISTINCT member_id FROM fee WHERE deposit_id=? AND kind='납부'", (dep_id,))]
        n = con.execute("DELETE FROM fee WHERE deposit_id=? AND kind='납부'", (dep_id,)).rowcount
        con.execute('UPDATE deposit SET fee_note=NULL WHERE id=?', (dep_id,))
        if mids: sync_since(con, mids)
    h.json({'ok': True, 'fees': n})


def admin_fee_pay(h, q, d):
    """입금 알림(또는 직접)으로 회비 처리: items = [{member_id, start, months}]"""
    items, dep_id = d.get('items') or [], d.get('deposit_id')
    if not items: raise ApiError('회원을 골라주세요')
    fee = club_fee()
    with LOCK, db() as con:
        fill_status_months(con)   # 병가 해제 전에 그동안의 병가·출장 달을 기록으로 남김
        paid_on = today()
        if dep_id:
            dep = con.execute('SELECT received_at, guest_id, fee_note FROM deposit WHERE id=?', (dep_id,)).fetchone()
            if not dep: raise ApiError('입금 알림을 찾을 수 없어요', 404)
            if dep['guest_id'] or dep['fee_note']: raise ApiError('이미 처리된 입금이에요', 409)
            paid_on = dep['received_at'][:10]
        names, plan = {}, []
        for it in items:
            m = con.execute('SELECT id, name FROM member WHERE id=?', (it.get('member_id'),)).fetchone()
            start, n = clean(it.get('start'), 7), int(it.get('months') or 0)
            if not m: raise ApiError('없는 회원이에요', 404)
            if not re.fullmatch(r'\d{4}-\d{2}', start) or not 1 <= n <= 24: raise ApiError('달을 다시 골라주세요')
            yms = club.ym_range(start, n)
            got = con.execute(f"SELECT ym FROM fee WHERE member_id=? AND kind='납부' AND ym IN ({','.join('?' * n)})",
                              (m['id'], *yms)).fetchall()
            if got: raise ApiError(f"{m['name']} {int(got[0]['ym'][5:])}월은 이미 냈어요")
            names[m['id']] = m['name']; plan.append((m['id'], yms))
        for mid, yms in plan:
            for ym in yms:
                con.execute('INSERT OR REPLACE INTO fee(member_id, ym, kind, paid_on, amount, deposit_id) VALUES (?,?,?,?,?,?)',
                            (mid, ym, '납부', paid_on, fee, dep_id))
        note = club.plan_text(plan, names, this_ym()) + (back_to_active(con, list(names)) if dep_id else '')
        if dep_id: con.execute('UPDATE deposit SET fee_note=? WHERE id=?', (note, dep_id))
        sync_since(con, list(names))
    h.json({'ok': True, 'note': note})


def admin_club_report(h, q, d):
    """월 회비 결산서 데이터 (PDF 는 화면에서 그림)"""
    h.json(report_data(q.get('month') or this_ym()))


def admin_club_report_xlsx(h, q, d):
    """월 회비 결산서 엑셀 (PDF 와 같은 양식)"""
    r = report_data(q.get('month') or this_ym())
    data = club.report_sheet(r)
    from urllib.parse import quote
    y, m = r['month'].split('-')
    fname = quote(f'{y}년 {m}월 회비결산서.xlsx')
    h.send_response(200)
    h.send_header('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    h.send_header('Content-Disposition', f"attachment; filename=\"club-report-{r['month']}.xlsx\"; filename*=UTF-8''{fname}")
    h.send_header('Content-Length', str(len(data)))
    h.send_header('Cache-Control', 'no-store')
    h.end_headers()
    h.wfile.write(data)


def report_data(ym):
    """월 회비 결산서 — 고른 달 1개월
    수입 = 그 달에 들어온 돈 (입금한 달 기준): 그 달 회비(인원 × 회비) / 이전 달 미납분 / 선납금(다음 달 이후분) / 게스트비
    기타사항 = 그 달 신입·탈퇴·병가·출장 명단, 회원 표 = 전월·가입·탈퇴·회원 (병가·총무·재무 포함)"""
    if not re.fullmatch(r'\d{4}-\d{2}', ym): raise ApiError('달 형식이 잘못됐어요')
    fee = club_fee()
    prev = club.ym_add(ym, -1)
    with db() as con:
        fill_status_months(con)
        members = [dict(r) for r in con.execute('SELECT id, name, since, sort FROM member ORDER BY sort, id')]
        backs, kinds = member_backs(con), member_rows(con)
        left = {m['id']: club.open_left(kinds.get(m['id'], {}), backs.get(m['id'], [])) for m in members}
        status = {}
        for r in con.execute("SELECT member_id, kind FROM fee WHERE ym=? AND kind IN ('병가','출장')", (ym,)):
            status[r['member_id']] = r['kind']
        paid = con.execute(f"""SELECT f.member_id, f.ym, f.amount, m.name, m.since FROM fee f JOIN member m ON m.id=f.member_id
                               WHERE f.kind='납부' AND substr({PAID_SQL.replace('paid_on', 'f.paid_on').replace('ym ||', 'f.ym ||')},1,7)=?
                               ORDER BY m.sort, f.ym""", (ym,)).fetchall()
        g = con.execute("SELECT COUNT(*) n, COALESCE(SUM(fee),0) s FROM guest WHERE status='신청완료' AND substr(meet_date,1,7)=?", (ym,)).fetchone()
    first = min((m['since'] or ym for m in members), default=ym)
    def is_member(m, at):
        return (m['since'] or first) <= at and not (left.get(m['id']) and left[m['id']] <= at) and not club.in_gap(at, backs.get(m['id'], []))
    new = [m for m in members if m['since'] == ym and ym != first]
    quit_ = [m for m in members if left.get(m['id']) == ym or any(b['left_ym'] == ym for b in backs.get(m['id'], []))]
    came = [m for m in members if club.back_in(ym, backs.get(m['id'], []))]      # 그 달 복귀 (신입과 따로 셈)
    names = lambda ms: [m['name'] for m in ms]
    cur = [r for r in paid if r['ym'] == ym]
    back = [r for r in paid if r['ym'] < ym]
    pre = {}
    for r in paid:
        if r['ym'] > ym:
            p = pre.setdefault(r['member_id'], {'name': r['name'], 'new': r['since'] == ym, 'months': 0, 'amount': 0})
            p['months'] += 1; p['amount'] += r['amount'] or 0
    pre = list(pre.values())
    lines = [{'kind': 'fee', 'title': f'{int(ym[5:])}월 회비', 'count': len({r['member_id'] for r in cur}),
              'unit': fee, 'amount': sum(r['amount'] or 0 for r in cur)}]
    if back:
        lines.append({'kind': 'back', 'title': '이전 달 회비 (미납분)', 'count': len(back), 'unit': fee,
                      'amount': sum(r['amount'] or 0 for r in back)})
    if pre:
        lines.append({'kind': 'pre', 'title': '회비 선납',
                      'detail': ', '.join(f"{p['name']} {p['months']}개월" for p in pre),
                      'count': sum(p['months'] for p in pre), 'unit': fee, 'amount': sum(p['amount'] for p in pre)})
    lines.append({'kind': 'guest', 'title': f"게스트비 ({g['n']}명)", 'count': g['n'], 'amount': g['s']})
    # 통장관리 장부: 수입(수기)은 수입 칸에 한 줄씩, 지출(수기 + 출금 알림)은 지출 칸에
    with db() as con:
        book = [dict(r) for r in con.execute("SELECT date, kind, title, amount, src FROM ledger WHERE substr(date,1,7)=? ORDER BY date, id", (ym,))]
    auto_in = {}                                        # 이자·캐시백 입금 알림은 그 달 한 줄로 모음
    for b_ in book:
        if b_['kind'] == '수입' and b_['src'] == 'bank':
            auto_in[b_['title']] = auto_in.get(b_['title'], 0) + b_['amount']
        elif b_['kind'] == '수입':
            lines.append({'kind': 'book', 'date': b_['date'], 'title': b_['title'], 'amount': b_['amount']})
    for t_, v_ in auto_in.items():
        lines.append({'kind': 'bank_in', 'title': f'{t_} 입금', 'amount': v_})
    outs = [{'date': b_['date'], 'title': b_['title'], 'amount': b_['amount']} for b_ in book if b_['kind'] == '지출']
    spend = sum(o['amount'] for o in outs)
    # 통장 잔액 기준 (기준 잔액을 맞춘 뒤에만): 전월이월 = 전달 말 잔액, 잔액 = 그 달 말(이번 달이면 지금)
    nxt = club.ym_add(ym, 1) + '-01 00:00:00'
    start, end = ym + '-01 00:00:00', min(nxt, now())
    bal = None
    with db() as con:
        if bal_base(con)[0] is not None and start <= now():
            close_months(con)
            bal = {'prev': month_end_balance(con, prev), 'end': month_end_balance(con, ym)}
            bank_out = con.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE kind='지출' AND (src='bank' OR in_bal=1) AND COALESCE(at, created_at)>? AND COALESCE(at, created_at)<=?", (start, end)).fetchone()[0]
            bal['income'] = bal['end'] - bal['prev'] + bank_out            # 통장에 실제로 들어온 돈
    income = sum(l['amount'] for l in lines)
    if bal and bal['income'] > income:                                   # 회비·게스트비·적은 수입 말고 들어온 돈
        lines.append({'kind': 'etc', 'title': '기타 입금', 'amount': bal['income'] - income})
        income = bal['income']
    return ({
        'month': ym, 'fee': fee, 'lines': lines, 'income': income, 'bal': bal, 'outs': outs, 'spend': spend,
        'new': names(new), 'came': names(came), 'quit': names(quit_),
        'sick': [m['name'] for m in members if status.get(m['id']) == '병가'],
        'trip': [m['name'] for m in members if status.get(m['id']) == '출장'],
        'count': {'prev': sum(is_member(m, prev) for m in members), 'join': len(new), 'back': len(came), 'quit': len(quit_),
                  'now': sum(is_member(m, ym) for m in members)},
    })


def admin_club_export(h, q, d):
    """회비 현황 엑셀 다운로드 — 고른 연도 1년치 (지금 쓰는 '회비내역(연도)' 양식)"""
    year = q.get('year') or today()[:4]
    if not re.fullmatch(r'\d{4}', year): raise ApiError('연도가 잘못됐어요')
    with db() as con:
        fill_status_months(con)
        members = [dict(r) for r in con.execute('SELECT id, name, role, status, exempt, since FROM member ORDER BY sort, id')]
        fees = {}
        for r in con.execute('SELECT member_id, ym, kind, paid_on, amount FROM fee'):
            fees.setdefault(r['member_id'], {})[r['ym']] = dict(r)
        backs = member_backs(con)
    data = club.fee_sheet(int(year), members, fees, backs)
    from urllib.parse import quote
    fname = quote(f'상도초클럽_회비현황_{year}.xlsx')
    h.send_response(200)
    h.send_header('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    h.send_header('Content-Disposition', f"attachment; filename=\"club-fee-{year}.xlsx\"; filename*=UTF-8''{fname}")
    h.send_header('Content-Length', str(len(data)))
    h.send_header('Cache-Control', 'no-store')
    h.end_headers()
    h.wfile.write(data)


def admin_club_import(h, q, d):
    """엑셀(재무보고현황.xlsx) 의 '회비내역(2026)' 부터 읽어 회원·회비를 새로 채움 (기존 회원·회비는 지움)"""
    try:
        r = club.parse_club(d.get('_raw') or b'', 2026, this_ym())
    except Exception as e:  # noqa
        raise ApiError(f'엑셀을 읽지 못했어요: {e}')
    with LOCK, db() as con:
        con.execute('DELETE FROM fee'); con.execute('DELETE FROM member'); con.execute('DELETE FROM member_back')
        ids = {}
        for m in r['members']:
            ids[m['name']] = con.execute('INSERT INTO member(name, role, status, exempt, sort, since, created_at) VALUES (?,?,?,?,?,?,?)',
                                         (m['name'], m['role'], m['status'], m['exempt'], m['sort'], m['since'] or '2026-01', now())).lastrowid
        for f in r['fees']:
            con.execute('INSERT OR REPLACE INTO fee(member_id, ym, kind, paid_on, amount) VALUES (?,?,?,?,?)',
                        (ids[f['name']], f['ym'], f['kind'], f['paid_on'], club_fee() if f['kind'] == '납부' else None))
        roles = get_roles(con)
        set_roles(con, roles + [x for x in r['roles'] if x not in roles])
    h.json({'ok': True, 'members': len(r['members']), 'fees': len(r['fees']),
            'active': sum(m['status'] != '탈퇴' for m in r['members'])})


def admin_password(h, q, d):
    pw = str(d.get('pw') or '')
    sess = h.session()
    if len(pw) < 6: raise ApiError('비밀번호는 6자 이상으로 해주세요')
    if sess['super']:
        if env_admin(): raise ApiError('슈퍼 관리자 비밀번호는 Railway 환경변수(ADMIN_PW)에서 바꿔주세요')
        set_admin_pw(pw)
    else:
        salt = secrets.token_hex(16)
        with db() as con:
            con.execute('UPDATE admin_user SET salt=?, hash=?, must_change=0 WHERE id=?', (salt, hash_pw(pw, salt), sess['id']))
        for v in SESSIONS.values():
            if v['id'] == sess['id'] and not v['super']:
                v['must_change'] = False
    h.json({'ok': True})



# ── 데이터 백업·옮기기 (슈퍼 관리자만) ─────────────────
BACKUP_FILES = ('badminton.db', 'admin.json', 'hook_key.txt', 'access_key.txt', 'vapid_private.pem', 'hook.log', 'push.log')


def admin_backup(h, q, d):
    """데이터 폴더 전체를 zip 한 개로 (DB는 쓰는 중이어도 안전하게 복사)"""
    import io, zipfile, tempfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        tmp = tempfile.mktemp(suffix='.db', dir=DATA)
        try:
            with db() as src:
                dst = sqlite3.connect(tmp); src.backup(dst); dst.close()
            z.write(tmp, 'badminton.db')
        finally:
            if os.path.exists(tmp): os.remove(tmp)
        for f in BACKUP_FILES[1:]:
            fp = os.path.join(DATA, f)
            if os.path.exists(fp): z.write(fp, f)
    data = buf.getvalue()
    stamp = datetime.now(KST).strftime('%Y%m%d-%H%M')
    h.send_response(200)
    h.send_header('Content-Type', 'application/zip')
    h.send_header('Content-Disposition', f'attachment; filename="badminton-backup-{stamp}.zip"')
    h.send_header('Content-Length', str(len(data)))
    h.send_header('Cache-Control', 'no-store')
    h.end_headers()
    h.wfile.write(data)


def admin_backup_restore(h, q, d):
    """백업 zip 으로 지금 데이터를 통째로 바꿈. 바꾸기 전 데이터는 data/before-restore-시각/ 에 남겨 둠"""
    import io, zipfile, tempfile, shutil
    raw = d.get('_raw') or b''
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
        names = set(z.namelist())
    except zipfile.BadZipFile:
        raise ApiError('백업 파일(zip)이 아니에요')
    if 'badminton.db' not in names:
        raise ApiError('백업 파일 안에 데이터(badminton.db)가 없어요')
    tmp = tempfile.mktemp(suffix='.db', dir=DATA)
    try:
        with open(tmp, 'wb') as f:
            f.write(z.read('badminton.db'))
        try:
            c = sqlite3.connect(tmp)
            ok = c.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            n = c.execute('SELECT COUNT(*) FROM guest').fetchone()[0]
            c.close()
        except sqlite3.DatabaseError:
            ok = False
        if not ok:
            raise ApiError('백업 데이터가 손상됐어요')
        with LOCK:
            keep = os.path.join(DATA, 'before-restore-' + datetime.now(KST).strftime('%Y%m%d-%H%M%S'))
            os.makedirs(keep, exist_ok=True)
            for f in BACKUP_FILES:
                fp = os.path.join(DATA, f)
                if os.path.exists(fp): shutil.copy2(fp, os.path.join(keep, f))
            src = sqlite3.connect(tmp); dst = sqlite3.connect(DB_FILE)
            src.backup(dst); dst.close(); src.close()
            for f in BACKUP_FILES[1:]:
                if f in names:
                    with open(os.path.join(DATA, f), 'wb') as out:
                        out.write(z.read(f))
            init_db()
            with db() as con:
                con.execute("INSERT INTO setting(key,value) VALUES ('restored_at',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (now(),))
            SESSIONS.clear()
    finally:
        if os.path.exists(tmp): os.remove(tmp)
    h.json({'ok': True, 'guests': n}, headers={'Set-Cookie': 'gp_admin=; Path=/; Max-Age=0'})

ROUTES = {
    ('GET', '/api/public'): public_info,
    ('GET', '/api/public/member-pick'): public_member_pick,
    ('GET', '/api/public/guests'): public_guests,
    ('POST', '/api/apply'): apply,
    ('POST', '/api/apply/group'): apply_group,
    ('GET', '/api/public/members'): public_members,
    ('GET', '/api/status'): my_status,
    ('POST', '/api/cancel'): cancel,
    ('POST', '/api/admin/login'): admin_login,
    ('GET', '/api/admin/me'): admin_me,
    ('POST', '/api/admin/logout'): admin_logout,
    ('GET', '/api/admin/guests'): admin_guests,
    ('POST', '/api/admin/mark'): admin_mark,
    ('POST', '/api/admin/add'): admin_add,
    ('GET', '/api/admin/member-pick'): admin_member_pick,
    ('POST', '/api/admin/days/save'): admin_day_save,
    ('POST', '/api/admin/days/delete'): admin_day_delete,
    ('POST', '/api/admin/days/off'): admin_day_off,
    ('POST', '/api/admin/delete'): admin_delete,
    ('GET', '/api/admin/stats'): admin_stats,
    ('GET', '/api/admin/stats/people'): admin_stats_people,
    ('GET', '/api/admin/settings'): admin_settings_get,
    ('GET', '/api/admin/days'): admin_days,
    ('POST', '/api/admin/settings'): admin_settings_save,
    ('POST', '/api/admin/password'): admin_password,
    ('GET', '/api/admin/deposits'): admin_deposits,
    ('GET', '/api/admin/users'): users_list,
    ('POST', '/api/admin/users/add'): users_add,
    ('POST', '/api/admin/deposits/delete'): admin_deposit_delete,
    ('GET', '/api/admin/deposits/search'): admin_deposit_search,
    ('POST', '/api/admin/deposits/book'): admin_deposit_book,
    ('GET', '/api/admin/deposits/link_guests'): admin_link_guests,
    ('POST', '/api/admin/deposits/link'): admin_deposit_link,
    ('GET', '/api/admin/push/key'): push_key,
    ('POST', '/api/admin/push/subscribe'): push_subscribe,
    ('POST', '/api/admin/push/unsubscribe'): push_unsubscribe,
    ('POST', '/api/admin/push/test'): push_test,
    ('GET', '/api/admin/push/log'): push_log_view,
    ('POST', '/api/admin/users/reset'): users_reset,
    ('POST', '/api/admin/users/delete'): users_delete,
    ('POST', '/api/admin/users/perm'): users_perm,
    ('GET', '/api/admin/club'): admin_club,
    ('POST', '/api/admin/members/save'): admin_member_save,
    ('POST', '/api/admin/members/back'): admin_member_back,
    ('POST', '/api/admin/members/delete'): admin_member_delete,
    ('POST', '/api/admin/roles/add'): admin_role_add,
    ('POST', '/api/admin/roles/delete'): admin_role_delete,
    ('POST', '/api/admin/fees/set'): admin_fee_set,
    ('POST', '/api/admin/fees/pay'): admin_fee_pay,
    ('POST', '/api/admin/fees/undo'): admin_fee_undo,
    ('POST', '/api/admin/club/import'): admin_club_import,
    ('GET', '/api/admin/club/export'): admin_club_export,
    ('GET', '/api/admin/backup'): admin_backup,
    ('POST', '/api/admin/backup/restore'): admin_backup_restore,
    ('GET', '/api/admin/club/report'): admin_club_report,
    ('GET', '/api/admin/club/report.xlsx'): admin_club_report_xlsx,
    ('GET', '/api/admin/balance'): admin_balance,
    ('POST', '/api/admin/balance/set'): admin_balance_set,
    ('GET', '/api/admin/balance/months'): admin_balance_months,
    ('POST', '/api/admin/balance/month'): admin_balance_month_set,
    ('GET', '/api/admin/book'): admin_book,
    ('GET', '/api/admin/book/month'): admin_book_month,
    ('POST', '/api/admin/book/save'): admin_book_save,
    ('POST', '/api/admin/book/delete'): admin_book_delete,
    ('POST', '/api/hook/deposit'): hook_deposit,
}


def replay_skipped():
    """잠깐(2026-12-01) '다른 통장'으로 잘못 무시된 모임통장 입금 알림을 hook.log 에서 다시 처리 (한 번만)"""
    path = os.path.join(DATA, 'hook.log')
    with LOCK, db() as con:
        if con.execute("SELECT 1 FROM setting WHERE key='moim_replayed'").fetchone(): return
        con.execute("INSERT INTO setting(key,value) VALUES ('moim_replayed','1')")
        if not os.path.exists(path): return
        for line in open(path, encoding='utf-8'):
            if '무시(다른 통장' not in line or '모임통장' not in line or ' | ' not in line: continue
            at, raw = line[:19], line.split(' | ', 1)[1].strip()
            sender, amount, _, _ = parse_deposit(raw)
            if sender is None or con.execute('SELECT 1 FROM deposit WHERE raw=? AND received_at=?', (raw, at)).fetchone(): continue
            cur = con.execute('INSERT INTO deposit(received_at, raw, sender, amount) VALUES (?,?,?,?)', (at, raw, sender, amount))
            note = auto_fee(con, cur.lastrowid, sender, amount)
            hook_log(f'다시 처리 | {at} {sender} {amount} → 회비={note or "-"}')


def replay_keyfail():
    """새 주소로 옮긴 뒤(2026-12-08) 비밀키가 달라 거절된 입금 알림을 hook.log 에서 다시 처리 (한 번만)"""
    path = os.path.join(DATA, 'hook.log')
    with LOCK, db() as con:
        if con.execute("SELECT 1 FROM setting WHERE key='keyfail_replayed'").fetchone(): return
        con.execute("INSERT INTO setting(key,value) VALUES ('keyfail_replayed','1')")
    if not os.path.exists(path): return
    lines = [l for l in open(path, encoding='utf-8') if ' 키 틀림 | ' in l and l[:10] >= '2026-12-08']
    for line in lines:
        at, raw = line[:19], line.split(' | ', 1)[1].strip()
        with db() as con:
            if con.execute('SELECT 1 FROM deposit WHERE raw=? AND received_at=? UNION SELECT 1 FROM ledger WHERE raw=? AND at=?', (raw, at, raw, at)).fetchone(): continue
        try:
            r = process_hook(raw, at)
            hook_log(f'다시 처리(키 틀림) | {at} → {r.get("result")}')
        except Exception as e:  # noqa
            hook_log(f'다시 처리 실패 | {at} {e}')


if __name__ == '__main__':
    init_db()
    replay_skipped()
    replay_keyfail()
    admin_conf()
    hook_key()
    srv = ThreadingHTTPServer((HOST, PORT), H)
    print(f'게스트 신청 서버: http://{HOST}:{PORT}  데이터: {DATA}', flush=True)
    srv.serve_forever()
