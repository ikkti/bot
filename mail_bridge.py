"""Private per-user Telegram notifications for newly arrived IMAP mail."""
import base64
import email
import hashlib
import imaplib
import ipaddress
import io
import mimetypes
import logging
import os
import re
import secrets
import socket
import ssl
import threading
import time
from email import policy
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from flask import Response, request
from imapclient import IMAPClient
from telebot import types
from telebot.apihelper import ApiTelegramException

log = logging.getLogger(__name__)
logging.getLogger('imapclient').setLevel(logging.WARNING)
MAX_ACCOUNTS = 8  # Free PostgreSQL supports at most 25 concurrent connections.
MAX_RAW_WITH_FILES = 25 * 1024 * 1024
MAX_FILE = 10 * 1024 * 1024
MAX_FILES_TOTAL = 15 * 1024 * 1024
MAX_FILES = 10
TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{40,64}$')
HOST_RE = re.compile(r'^[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?$')


class PublicIMAP4SSL(imaplib.IMAP4_SSL):
    def _create_socket(self, timeout):
        # Resolve once, reject private/reserved destinations, and connect to the
        # validated numeric IP while checking the certificate for the hostname.
        addresses = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        ips = list(dict.fromkeys(item[4][0] for item in addresses))
        if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
            raise OSError('Public IMAP address required')
        for ip in ips:
            raw = None
            try:
                raw = socket.create_connection((ip, self.port), timeout=timeout)
                return self.ssl_context.wrap_socket(raw, server_hostname=self.host)
            except OSError:
                if raw:
                    raw.close()
        raise OSError('Cannot establish verified IMAP TLS connection')


class PublicIMAPClient(IMAPClient):
    def _create_IMAP4(self):
        return PublicIMAP4SSL(self.host, self.port, ssl_context=self.ssl_context, timeout=self._timeout.connect)


def imap_connect(host, port, username, password):
    host = host.strip().lower().rstrip('.')
    # Custom hostname, standard encrypted IMAP port only. No IP literals,
    # loopback, private network, plain IMAP or certificate bypass.
    if not HOST_RE.fullmatch(host) or '.' not in host or port != 993:
        raise ValueError('Use a public IMAP hostname and TLS port 993')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError('Use a public hostname, not an IP address')
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    client = PublicIMAPClient(host, port=port, ssl=True, ssl_context=ctx, timeout=8)
    client._imap.debug = 0
    try:
        client.login(username, password)
        return client
    except Exception:
        client.shutdown()
        raise


def init_schema(connect):
    with connect() as conn, conn.cursor() as cur:
        cur.execute('''CREATE TABLE IF NOT EXISTS linked_mailboxes (
            user_id BIGINT PRIMARY KEY, generation TEXT NOT NULL, host TEXT NOT NULL,
            port INTEGER NOT NULL CHECK (port = 993), username TEXT NOT NULL,
            credential BYTEA NOT NULL, folder TEXT NOT NULL DEFAULT 'INBOX',
            include_body BOOLEAN NOT NULL, uidvalidity BIGINT NOT NULL,
            last_uid BIGINT NOT NULL, linked_at TIMESTAMPTZ DEFAULT now()
        )''')
        cur.execute('ALTER TABLE linked_mailboxes ADD COLUMN IF NOT EXISTS include_attachments BOOLEAN NOT NULL DEFAULT FALSE')
        cur.execute('ALTER TABLE linked_mailboxes ADD COLUMN IF NOT EXISTS delivery_uid BIGINT')
        cur.execute('ALTER TABLE linked_mailboxes ADD COLUMN IF NOT EXISTS delivery_step INTEGER NOT NULL DEFAULT 0')
        cur.execute('''CREATE TABLE IF NOT EXISTS mail_link_tokens (
            digest TEXT PRIMARY KEY, user_id BIGINT UNIQUE NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL
        )''')


def _hash(token):
    return hashlib.sha256(token.encode('ascii')).hexdigest()


def _fernet():
    key = os.environ.get('MAIL_ENCRYPTION_KEY', '')
    if len(key) < 32:
        raise RuntimeError('Mailbox encryption key unavailable')
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))


def _clean(value, cap):
    value = str(value or '').replace('\x00', '')
    value = re.sub(r'[\x01-\x08\x0b-\x0c\x0e-\x1f\x7f]', '', value)
    return value.strip()[:cap]


class TextOnly(HTMLParser):
    def __init__(self):
        super().__init__(); self.parts = []; self.skip = 0
    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'head'): self.skip += 1
        if not self.skip and tag in ('p', 'br', 'div', 'li', 'tr'): self.parts.append('\n')
    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'head') and self.skip: self.skip -= 1
    def handle_data(self, data):
        if not self.skip: self.parts.append(data)


def mail_text(raw, include_body, truncated=False):
    msg = email.message_from_bytes(raw, policy=policy.default)
    header = ('📩 رسالة بريد جديدة\n' + 'من: ' + _clean(msg.get('From'), 350) +
              '\nإلى: ' + _clean(msg.get('To'), 350) + '\nالموضوع: ' + _clean(msg.get('Subject'), 350) +
              '\nالتاريخ: ' + _clean(msg.get('Date'), 100))
    if not include_body:
        return header
    if truncated:
        return header + '\n\nالرسالة كبيرة؛ افتح صندوق البريد لعرض المحتوى.'
    try:
        part = msg.get_body(preferencelist=('plain', 'html'))
        if part is None and msg.get_content_maintype() == 'text': part = msg
        body = part.get_content() if part else ''
        if part and part.get_content_subtype() == 'html':
            parser = TextOnly(); parser.feed(body); body = ''.join(parser.parts)
        body = _clean(body, 2300)
    except Exception:
        body = ''
    return header + ('\n\n' + body if body else '\n\nلا يوجد نص قابل للعرض. افتح بريدك للمرفقات.')

def _attachment_name(part, index):
    name = part.get_filename() or ''
    name = re.split(r'[/\\]', str(name))[-1]
    name = re.sub(r'[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]', '', name).strip(' .')
    if not name:
        suffix = mimetypes.guess_extension(part.get_content_type()) or '.bin'
        name = f'attachment-{index}{suffix}'
    return name[:160]


def _attachment_parts(msg):
    """Only embedded MIME files; never fetch remote HTML image URLs."""
    def visit(part, root=False):
        disposition = part.get_content_disposition()
        is_file = (disposition == 'attachment' or part.get_filename() is not None or
                   (part.get_content_maintype() == 'image' and (root or part.get('Content-ID') or disposition == 'inline')))
        if is_file:
            yield part
            return
        if part.get_content_maintype() == 'multipart':
            for child in part.iter_parts():
                yield from visit(child)
    yield from visit(msg, True)


def _attachments(raw):
    msg = email.message_from_bytes(raw, policy=policy.default)
    files, skipped, total = [], 0, 0
    for idx, part in enumerate(_attachment_parts(msg), 1):
        if len(files) >= MAX_FILES:
            skipped += 1
            continue
        try:
            if part.get_content_type() == 'message/rfc822':
                payload = part.get_payload()
                data = payload[0].as_bytes(policy=policy.SMTP) if isinstance(payload, list) and payload else None
            else:
                data = part.get_payload(decode=True)
            if not data or len(data) > MAX_FILE or total + len(data) > MAX_FILES_TOTAL:
                skipped += 1
                continue
            files.append((_attachment_name(part, idx), data))
            total += len(data)
        except Exception:
            skipped += 1
    return files, skipped


def _response(content, code=200, script='', nonce=None):
    nonce = nonce or secrets.token_urlsafe(18)
    page = f'''<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>صندوق بريد NAHID AI</title><style nonce="{nonce}">*{{box-sizing:border-box}}body{{margin:0;background:#eef2fb;color:#17233d;font:16px system-ui,sans-serif}}main{{max-width:490px;margin:20px auto;padding:22px;background:#fff;border-radius:20px;box-shadow:0 8px 36px #19336a18}}h1{{font-size:24px}}label{{display:block;margin:14px 0 5px;font-weight:600}}input:not([type=checkbox]){{width:100%;padding:13px;border:1px solid #cad4e6;border-radius:11px;background:#f7f9ff;font:16px system-ui}}input[type=checkbox]{{margin-left:8px}}button{{width:100%;background:#2563eb;color:white;border:0;padding:14px;border-radius:12px;font:600 16px system-ui;margin-top:18px}}button:disabled{{opacity:.45}}small,p{{line-height:1.65}}small{{color:#4d5e80}}.note{{background:#eef4ff;border-radius:12px;padding:12px}}.error{{color:#a02121}}.ltr{{direction:ltr;text-align:left}}</style></head><body><main>{content}</main>{script}</body></html>'''
    r = Response(page, status=code, mimetype='text/html')
    r.headers.update({'Cache-Control':'no-store, max-age=0','Pragma':'no-cache','Referrer-Policy':'same-origin','X-Content-Type-Options':'nosniff','X-Frame-Options':'DENY','Content-Security-Policy':f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"})
    return r


class MailBridge:
    def __init__(self, app, bot, connect, origin, available):
        self.app, self.bot, self.connect, self.origin = app, bot, connect, origin.rstrip('/')
        self.available = bool(bot and available and len(os.environ.get('MAIL_ENCRYPTION_KEY','')) >= 32 and urlsplit(origin).scheme == 'https')
        self.stop = threading.Event()
        self.workers = {}
        app.add_url_rule('/mail/setup', 'mailbox_setup', self.setup, methods=['GET', 'POST'])
        if bot and self.available:
            bot.register_message_handler(self.command, commands=['mail'])
            bot.register_callback_query_handler(self.disconnect, func=lambda q: q.data == 'mail_disconnect')
            bot.register_callback_query_handler(self.toggle_attachments, func=lambda q: q.data in ('mail_files_on', 'mail_files_off'))

    @staticmethod
    def is_owner(message):
        return bool(message and message.chat.type == 'private' and message.from_user and int(message.chat.id) == int(message.from_user.id))

    def keyboard(self, message):
        if not self.available or not self.is_owner(message):
            return None
        token = secrets.token_urlsafe(32)
        user_id = int(message.from_user.id)
        try:
            with self.connect() as conn, conn.cursor() as cur:
                cur.execute('DELETE FROM mail_link_tokens WHERE expires_at < now() OR user_id = %s', (user_id,))
                cur.execute("INSERT INTO mail_link_tokens(digest,user_id,expires_at) VALUES (%s,%s,now()+interval '10 minutes')", (_hash(token), user_id))
                cur.execute('SELECT include_attachments FROM linked_mailboxes WHERE user_id=%s', (user_id,))
                linked = cur.fetchone()
        except Exception:
            log.warning('Mailbox setup link unavailable')
            return None
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton('📩 صندوق البريد الإلكتروني', url=f'{self.origin}/mail/setup#{token}'))
        if linked is not None:
            if linked[0]:
                kb.add(types.InlineKeyboardButton('إيقاف إرسال المرفقات', callback_data='mail_files_off'))
            else:
                kb.add(types.InlineKeyboardButton('📎 تفعيل نقل الصور والمرفقات', callback_data='mail_files_on'))
            kb.add(types.InlineKeyboardButton('إلغاء ربط البريد', callback_data='mail_disconnect'))
        return kb

    def command(self, message):
        if not self.is_owner(message):
            return
        kb = self.keyboard(message)
        if kb:
            self.bot.send_message(message.chat.id, 'إعداد صندوقك الخاص. الرابط صالح 10 دقائق ويعمل مرة واحدة فقط.', reply_markup=kb, protect_content=True)
        else:
            self.bot.send_message(message.chat.id, 'تعذر فتح إعدادات البريد حالياً.')

    def toggle_attachments(self, q):
        if not q.message or q.message.chat.type != 'private' or q.message.chat.id != q.from_user.id:
            self.bot.answer_callback_query(q.id, 'غير متاح')
            return
        enable = q.data == 'mail_files_on'
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute('UPDATE linked_mailboxes SET include_attachments=%s WHERE user_id=%s RETURNING user_id', (enable, q.from_user.id))
            updated = cur.fetchone() is not None
        if not updated:
            self.bot.answer_callback_query(q.id, 'لا يوجد صندوق مرتبط')
            return
        self.bot.answer_callback_query(q.id, 'تم تحديث إعداد المرفقات')
        self.bot.send_message(q.from_user.id,
            '✅ تم تفعيل نقل الصور والمرفقات من الرسائل الجديدة إلى محادثتك الخاصة. الحد 10 MB للملف و15 MB للرسالة. المرفقات تُرسل كملفات أصلية، ولا تُخزن في الخادم. لا تفتح ملفات مجهولة المصدر. للإيقاف استخدم /mail.'
            if enable else 'تم إيقاف نقل الصور والمرفقات. ستبقى إشعارات البريد النصية تعمل.',
            protect_content=False)

    def disconnect(self, q):
        if not q.message or q.message.chat.type != 'private' or q.message.chat.id != q.from_user.id:
            self.bot.answer_callback_query(q.id, 'غير متاح')
            return
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute('DELETE FROM linked_mailboxes WHERE user_id=%s', (q.from_user.id,))
            cur.execute('DELETE FROM mail_link_tokens WHERE user_id=%s', (q.from_user.id,))
        self.bot.answer_callback_query(q.id, 'تم إلغاء الربط')
        self.bot.send_message(q.from_user.id, 'انقطع صندوق البريد وحُذفت بيانات تسجيل الدخول المخزنة.')

    def setup(self):
        if not self.available:
            return _response('<h1>البريد غير متاح حالياً</h1>', 503)
        if request.method == 'GET':
            nonce = secrets.token_urlsafe(18)
            content = '''<h1>📩 ربط صندوق بريدك</h1><p class="note">هذا الرابط مخصص لحسابك في تيليجرام، وتنتهي صلاحيته بعد 10 دقائق. لن ننقل الرسائل القديمة ولن نغير حالة قراءتها.</p><form method="post" action="/mail/setup" autocomplete="off"><input type="hidden" name="token" id="link-token"><label>خادم البريد الوارد IMAP</label><input class="ltr" name="host" maxlength="253" placeholder="imap.example.com" required><label>المنفذ (TLS)</label><input class="ltr" name="port" value="993" inputmode="numeric" readonly><label>البريد أو اسم مستخدم الصندوق</label><input class="ltr" name="username" maxlength="320" placeholder="info@krar.top" required autocapitalize="none"><label>كلمة مرور البريد أو كلمة مرور التطبيق</label><input class="ltr" name="password" type="password" maxlength="512" autocomplete="new-password" required><label>المجلد</label><input class="ltr" name="folder" value="INBOX" maxlength="100" required><label><input type="checkbox" name="body" value="yes" checked>إرسال نص الرسالة إلى تيليجرام</label><label><input type="checkbox" name="attachments" value="yes">نقل الصور والمرفقات إلى محادثتي الخاصة (10 MB لكل ملف و15 MB للرسالة)</label><small>محادثات البوت في تيليجرام ليست مشفرة من طرف إلى طرف. يمكنك إلغاء النص والمرفقات للاكتفاء بالعنوان والمرسل. المرفقات تصل كملفات أصلية؛ لا تفتح الملفات مجهولة المصدر. كلمة المرور مشفرة في الخادم ولا تُرسل إلى تيليجرام.</small><label><input required type="checkbox" name="consent" value="yes">أنا أملك هذا الصندوق أو مخوّل بربطه وأوافق على وصول رسائله إلى محادثتي الخاصة.</label><button id="save" disabled>ربط صندوق البريد</button><p id="status" class="error">افتح الصفحة من زر صندوق البريد في البوت.</p></form>'''
            script = f'''<script nonce="{nonce}">const token=location.hash.slice(1);if(/^[A-Za-z0-9_-]{{40,64}}$/.test(token)){{document.getElementById('link-token').value=token;document.getElementById('save').disabled=false;document.getElementById('status').textContent='';history.replaceState(null,'',location.pathname);}}</script>'''
            return _response(content, script=script, nonce=nonce)
        if (request.content_length or 0) > 12000:
            return _response('<h1>حجم الطلب غير صالح</h1><p>افتح رابطاً جديداً من /mail.</p>', 400)
        # Telegram's Android in-app browser may send a null Origin for a
        # same-origin form submission. Reject explicit external origins and
        # cross-site fetches; the one-time token below is mandatory even
        # when the browser omits Origin or reports an opaque origin.
        origin = request.headers.get('Origin')
        fetch_site = request.headers.get('Sec-Fetch-Site')
        if origin not in (None, '', 'null', self.origin) or fetch_site in ('cross-site', 'same-site'):
            return _response('<h1>مصدر الطلب غير صالح</h1><p>افتح رابطاً جديداً من /mail في البوت.</p>', 400)
        f = request.form
        token = f.get('token','')
        if not TOKEN_RE.fullmatch(token) or f.get('consent') != 'yes':
            return _response('<h1>الرابط غير صالح</h1><p>افتح رابطاً جديداً من /mail في البوت.</p>', 403)
        # Consume token atomically before connecting. Retrying requires a new
        # private Telegram link; no mailbox credentials are stored on failure.
        try:
            with self.connect() as conn, conn.cursor() as cur:
                cur.execute('DELETE FROM mail_link_tokens WHERE digest=%s AND expires_at>now() RETURNING user_id', (_hash(token),))
                claimed = cur.fetchone()
            if not claimed:
                return _response('<h1>انتهت صلاحية الرابط</h1><p>اطلب رابطاً جديداً من /mail.</p>', 403)
            uid = int(claimed[0])
            host = f.get('host','').strip().lower().rstrip('.')
            username = f.get('username','').strip(); password = f.get('password','')
            folder = f.get('folder','INBOX').strip(); port = int(f.get('port','993'))
            include = f.get('body') == 'yes'
            include_attachments = f.get('attachments') == 'yes'
            if not (0 < len(username) <= 320 and 0 < len(password) <= 512 and 0 < len(folder) <= 100) or any(c in username+folder for c in '\r\n\x00'):
                raise ValueError('Invalid fields')
            with imap_connect(host, port, username, password) as client:
                info = client.select_folder(folder, readonly=True)
                if b'UIDVALIDITY' not in info or b'UIDNEXT' not in info:
                    info.update(client.folder_status(folder, ['UIDVALIDITY', 'UIDNEXT']))
                validity = int(info[b'UIDVALIDITY']); cursor = int(info[b'UIDNEXT']) - 1
            encrypted = _fernet().encrypt(password.encode('utf-8'))
            generation = secrets.token_hex(16)
            with self.connect() as conn, conn.cursor() as cur:
                cur.execute('SELECT pg_advisory_xact_lock(87402655)')
                cur.execute('SELECT COUNT(*) FROM linked_mailboxes WHERE user_id<>%s', (uid,))
                if int(cur.fetchone()[0]) >= MAX_ACCOUNTS:
                    return _response('<h1>وصلنا للحد الحالي لصناديق البريد</h1><p>اطلب من مدير البوت زيادة السعة.</p>', 409)
                cur.execute('''INSERT INTO linked_mailboxes(user_id,generation,host,port,username,credential,folder,include_body,include_attachments,uidvalidity,last_uid)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(user_id) DO UPDATE SET
                    generation=excluded.generation,host=excluded.host,port=excluded.port,username=excluded.username,
                    credential=excluded.credential,folder=excluded.folder,include_body=excluded.include_body,
                    include_attachments=excluded.include_attachments,delivery_uid=NULL,delivery_step=0,
                    uidvalidity=excluded.uidvalidity,last_uid=excluded.last_uid,linked_at=now()''', (uid,generation,host,port,username,encrypted,folder,include,include_attachments,validity,cursor))
            try:
                self.bot.send_message(uid, '✅ تم ربط صندوق البريد. ستصلك الرسائل الجديدة في هذه المحادثة فقط. لإدارة الربط استخدم /mail.', protect_content=False)
            except Exception:
                pass
            return _response('<h1>✅ تم الربط بنجاح</h1><p>ارجع إلى البوت. ستصلك الرسائل الجديدة هنا في محادثتك الخاصة.</p>')
        except Exception as exc:
            # No credentials, IMAP commands, server responses or message body in logs.
            log.warning('Mailbox setup failed (%s)', type(exc).__name__)
            return _response('<h1>تعذر ربط الصندوق</h1><p>تأكد من الخادم واسم المستخدم وكلمة مرور التطبيق ودعم IMAP TLS على 993، ثم افتح رابطاً جديداً من /mail.</p>', 400)

    def start(self):
        if self.available and not self.stop.is_set():
            threading.Thread(target=self._manager, daemon=True, name='mailbox-manager').start()
            log.info('Private mailbox watcher started')

    def _manager(self):
        while not self.stop.is_set():
            try:
                with self.connect() as conn, conn.cursor() as cur:
                    cur.execute('SELECT user_id,generation FROM linked_mailboxes ORDER BY linked_at LIMIT %s', (MAX_ACCOUNTS,))
                    active = set(cur.fetchall())
                    cur.execute('DELETE FROM mail_link_tokens WHERE expires_at<now()')
                for key, thread in list(self.workers.items()):
                    if not thread.is_alive(): self.workers.pop(key, None)
                for uid, gen in active:
                    key = (uid,gen)
                    if key not in self.workers and len(self.workers) < MAX_ACCOUNTS:
                        thread = threading.Thread(target=self._watch, args=key, daemon=True, name='mailbox-idle')
                        self.workers[key] = thread; thread.start()
            except Exception as exc:
                log.warning('Mailbox manager unavailable (%s)', type(exc).__name__)
            self.stop.wait(3)

    def _watch(self, uid, generation):
        # Session advisory lock stops duplicate delivery during zero-downtime deploys.
        lock = None; retry = 5
        try:
            lock = self.connect(); lock.autocommit = True
            with lock.cursor() as cur:
                cur.execute('SELECT pg_try_advisory_lock(%s)', (uid,))
                if not cur.fetchone()[0]: return
            while not self.stop.is_set():
                try:
                    with lock.cursor() as cur:
                        cur.execute('SELECT host,port,username,credential,folder,include_body,uidvalidity,last_uid FROM linked_mailboxes WHERE user_id=%s AND generation=%s', (uid,generation))
                        row = cur.fetchone()
                    if not row: return
                    host,port,username,encrypted,folder,include,validity,cursor = row
                    password = _fernet().decrypt(bytes(encrypted)).decode('utf-8')
                    with imap_connect(host,port,username,password) as client:
                        selected = client.select_folder(folder,readonly=True)
                        if b'UIDVALIDITY' not in selected or b'UIDNEXT' not in selected:
                            selected.update(client.folder_status(folder, ['UIDVALIDITY', 'UIDNEXT']))
                        actual = int(selected[b'UIDVALIDITY'])
                        if actual != validity:
                            cursor = int(selected[b'UIDNEXT']) - 1
                            with lock.cursor() as cur:
                                cur.execute('UPDATE linked_mailboxes SET uidvalidity=%s,last_uid=%s,delivery_uid=NULL,delivery_step=0 WHERE user_id=%s AND generation=%s',(actual,cursor,uid,generation))
                            validity = actual
                        retry = 5
                        while not self.stop.is_set():
                            with lock.cursor() as cur:
                                cur.execute('SELECT 1 FROM linked_mailboxes WHERE user_id=%s AND generation=%s', (uid,generation))
                                if not cur.fetchone(): return
                            for mail_uid in sorted(x for x in client.search(['UID', f'{cursor+1}:*']) if x > cursor)[:50]:
                                with lock.cursor() as cur:
                                    cur.execute('SELECT include_attachments,delivery_uid,delivery_step FROM linked_mailboxes WHERE user_id=%s AND generation=%s',(uid,generation))
                                    settings = cur.fetchone()
                                if settings is None: return
                                with_files, pending_uid, step = settings
                                step = step if pending_uid == mail_uid else 0
                                # Read only and never mark as seen. Bound MIME size and memory use.
                                size = client.fetch([mail_uid], ['RFC822.SIZE']).get(mail_uid,{}).get(b'RFC822.SIZE',0)
                                if not size:
                                    with lock.cursor() as cur: cur.execute('UPDATE linked_mailboxes SET last_uid=%s,delivery_uid=NULL,delivery_step=0 WHERE user_id=%s AND generation=%s',(mail_uid,uid,generation))
                                    cursor = mail_uid; continue
                                full = (with_files and size <= MAX_RAW_WITH_FILES) or (include and size <= 1024*1024)
                                truncated = not full
                                part = 'BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)]' if truncated else 'BODY.PEEK[]'
                                fetched = client.fetch([mail_uid], [part]).get(mail_uid,{})
                                raw = next((v for k,v in fetched.items() if isinstance(k,bytes) and k.startswith(b'BODY[') and isinstance(v,bytes)),None)
                                if raw is None: raise RuntimeError('Mail fetch returned no body')
                                notice = mail_text(raw,include,truncated)
                                if len(notice.encode("utf-16-le")) > 7600:
                                    notice = notice.encode("utf-16-le")[:7480].decode("utf-16-le", errors="ignore") + "\n… افتح بريدك لقراءة الباقي."
                                if with_files and truncated:
                                    notice += '\n\nالمرفقات غير متاحة لأن حجم البريد يتجاوز الحد. افتح صندوقك الأصلي.'
                                def save_step(value):
                                    with lock.cursor() as cur:
                                        cur.execute('UPDATE linked_mailboxes SET delivery_uid=%s,delivery_step=%s WHERE user_id=%s AND generation=%s',(mail_uid,value,uid,generation))
                                if step == 0:
                                    self.bot.send_message(uid, notice, disable_web_page_preview=True, protect_content=False)
                                    save_step(1)
                                if with_files and full:
                                    files, skipped = _attachments(raw)
                                    for idx, (filename, data) in enumerate(files, 2):
                                        if step >= idx: continue
                                        with lock.cursor() as cur:
                                            cur.execute('SELECT include_attachments FROM linked_mailboxes WHERE user_id=%s AND generation=%s',(uid,generation))
                                            current = cur.fetchone()
                                        if current is None: return
                                        if not current[0] or self.stop.is_set(): break
                                        stream = io.BytesIO(data)
                                        stream.name = filename
                                        try:
                                            # Send as original files, including photos, without
                                            # examining, executing or uploading to the AI provider.
                                            self.bot.send_document(uid, stream, caption='📎 مرفق من البريد', protect_content=False)
                                        except ApiTelegramException as exc:
                                            if getattr(exc, 'error_code', None) != 400: raise
                                            self.bot.send_message(uid, '⚠️ تعذر إرسال أحد المرفقات؛ افتح صندوق بريدك لعرضه.', protect_content=False)
                                        finally:
                                            stream.close()
                                        save_step(idx)
                                    if skipped and step < len(files) + 2:
                                        with lock.cursor() as cur:
                                            cur.execute('SELECT include_attachments FROM linked_mailboxes WHERE user_id=%s AND generation=%s',(uid,generation))
                                            current = cur.fetchone()
                                        if current is None: return
                                        if current[0] and not self.stop.is_set():
                                            self.bot.send_message(uid, f'⚠️ لم يتم نقل {skipped} من المرفقات بسبب الحجم أو الصيغة. افتح صندوق البريد لعرضها.', protect_content=False)
                                            save_step(len(files)+2)
                                if self.stop.is_set(): return
                                with lock.cursor() as cur:
                                    cur.execute('UPDATE linked_mailboxes SET last_uid=%s,delivery_uid=NULL,delivery_step=0 WHERE user_id=%s AND generation=%s',(mail_uid,uid,generation))
                                cursor = mail_uid
                            if client.has_capability('IDLE'):
                                client.idle()
                                try: client.idle_check(timeout=20)
                                finally: client.idle_done()
                            else:
                                self.stop.wait(5); client.noop()
                except Exception as exc:
                    log.warning('Private mailbox watcher retry (%s)', type(exc).__name__)
                    if self.stop.wait(retry): return
                    retry = min(retry*2,120)
        finally:
            if lock: lock.close()
