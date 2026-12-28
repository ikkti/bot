"""Exclusive Telegram Stars gift-card checkout for NAHI's closed-loop wallet."""
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
import requests
from telebot import types
from telebot.apihelper import ApiTelegramException

log=logging.getLogger(__name__)
PRICES={100:2639,150:3949,250:6599,350:9199,500:13199,750:19799,1000:26399,1500:39499,2500:65999,5000:131999,10000:263999}
ISSUER_URL='https://nahi.go.altare.global/api/gift-issuer'
WALLET_URL='https://nahi.go.altare.global/wallet'
TERMS=('بطاقات NAHI الرقمية: رصيد للشراء داخل المنصة فقط، لا يُسحب أو يُحوّل نقدياً. '
       'السعر محدد بالنجوم؛ قيمة البطاقة بالدينار العراقي. الكود يُرسل بعد تأكيد الدفع ويُستخدم مرة واحدة. '
       'احفظ الكود بسرية. لإدارة الطلب أو طلب الاسترداد قبل الاسترداد في NAHI استخدم /paysupport. '
       'نسجل معرف Telegram والطلب والدفع للتسليم والدعم.')

def init_schema(connect):
    with connect() as conn, conn.cursor() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS nahi_star_orders(
          id BIGSERIAL PRIMARY KEY,payload TEXT UNIQUE NOT NULL,user_id BIGINT NOT NULL,
          stars INTEGER NOT NULL CHECK(stars BETWEEN 100 AND 10000),amount INTEGER NOT NULL CHECK(amount BETWEEN 2639 AND 263999),
          state TEXT NOT NULL DEFAULT 'pending',checkout_id TEXT,charge_id TEXT UNIQUE,
          expires_at TIMESTAMPTZ NOT NULL DEFAULT now()+interval '30 minutes',
          created_at TIMESTAMPTZ NOT NULL DEFAULT now(),paid_at TIMESTAMPTZ,
          notified_at TIMESTAMPTZ,refund_synced BOOLEAN NOT NULL DEFAULT FALSE)""")
        c.execute("""CREATE TABLE IF NOT EXISTS nahi_star_receipts(
          charge_id TEXT PRIMARY KEY,payload TEXT,user_id BIGINT,currency TEXT,stars INTEGER,
          order_id BIGINT,state TEXT NOT NULL,received_at TIMESTAMPTZ DEFAULT now())""")
        c.execute('ALTER TABLE nahi_star_orders ADD COLUMN IF NOT EXISTS menu_message_id BIGINT')
        c.execute('ALTER TABLE nahi_star_orders ADD COLUMN IF NOT EXISTS invoice_message_id BIGINT')
        c.execute('CREATE UNIQUE INDEX IF NOT EXISTS nahi_star_orders_menu ON nahi_star_orders(user_id,menu_message_id) WHERE menu_message_id IS NOT NULL')
        c.execute('CREATE INDEX IF NOT EXISTS nahi_star_orders_uid ON nahi_star_orders(user_id,id DESC)')

def private(m):
    return bool(m and m.chat.type=='private' and m.from_user and m.chat.id==m.from_user.id)

def arg(m):return (m.text or '').partition(' ')[2].strip()

def code_format(code):return 'NAHI-'+'-'.join(code[i:i+4] for i in range(4,len(code),4))

class StarGateway:
    def __init__(self,bot,connect,admin,available):
        self.bot,self.connect,self.admin=bot,connect,int(admin)
        self.key=None; self.key_bytes=b''
        try:
            raw=base64.b64decode(os.environ.get('NAHI_GIFT_SIGNING_KEY',''),validate=True)
            key=serialization.load_der_private_key(raw,password=None)
            if isinstance(key,ec.EllipticCurvePrivateKey) and isinstance(key.curve,ec.SECP256R1):
                self.key,self.key_bytes=key,raw
        except Exception:pass
        self.available=bool(bot and available and self.admin and self.key)
        self.stop=threading.Event()
        if not self.available:return
        for cmd,fn in [('shop',self.shop),('giftcards',self.shop),('mycards',self.my_cards),('myorders',self.my_cards),
            ('payterms',self.terms),('paysupport',self.support),('starorders',self.admin_orders),('refundorder',self.refund)]:
            bot.register_message_handler(fn,commands=[cmd])
        bot.register_callback_query_handler(self.buy,func=lambda q:bool(q.data and q.data.startswith('nahi_gift:')))
        bot.register_pre_checkout_query_handler(self.pre_checkout,func=lambda q:True)
        bot.register_message_handler(self.paid,content_types=['successful_payment'])
        bot.register_message_handler(self.refunded,content_types=['refunded_payment'])

    def request(self,action,**data):
        payload=json.dumps({'action':action,**data},separators=(',',':'),ensure_ascii=True).encode()
        ts=str(int(time.time()))
        der=self.key.sign(ts.encode()+b'\n'+payload,ec.ECDSA(hashes.SHA256()))
        r,s=utils.decode_dss_signature(der)
        sig=base64.b64encode(r.to_bytes(32,'big')+s.to_bytes(32,'big')).decode()
        response=requests.post(ISSUER_URL,data=payload,headers={'Content-Type':'application/json','X-Gift-Timestamp':ts,'X-Gift-Signature':sig},
            timeout=(2,4),allow_redirects=False)
        response.raise_for_status()
        result=response.json()
        if result.get('success') is not True:raise RuntimeError('Issuer did not confirm')
        return result

    def code(self,charge):
        # 128 bits of unpredictable, domain-separated coupon material; no plaintext code in DB or logs.
        return 'NAHI'+hmac.new(self.key_bytes,('NAHI gift card v1\0'+charge).encode(),hashlib.sha256).hexdigest()[:32].upper()

    def welcome(self,m,kb=None):
        if not self.available or not private(m):return kb
        kb=kb or types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton('🎁 بطاقات هدية NAHI',callback_data='nahi_gift:shop'))
        return kb

    def notify(self,uid,text,**kwargs):
        try:self.bot.send_message(uid,text,**kwargs);return True
        except Exception:log.warning('NAHI Stars notification unavailable');return False

    def terms(self,m):
        if private(m):self.bot.send_message(m.chat.id,TERMS)

    def _menu(self,uid,text,k,q=None):
        if q is None:
            return self.bot.send_message(uid,text,reply_markup=k)
        try:
            return self.bot.edit_message_text(text,chat_id=uid,message_id=q.message.message_id,reply_markup=k)
        except ApiTelegramException as exc:
            if getattr(exc,'error_code',None)!=400:raise
            if 'message is not modified' in str(exc).lower():return
            # An old or noneditable menu may be replaced only after the new menu exists.
            msg=self.bot.send_message(uid,text,reply_markup=k)
            self._delete_menu(uid,q.message.message_id)
            return msg

    def _delete_menu(self,uid,message_id):
        try:self.bot.delete_message(uid,message_id)
        except Exception:pass

    def catalog(self,uid,q=None):
        k=types.InlineKeyboardMarkup(row_width=1)
        for stars,amount in PRICES.items():
            k.add(types.InlineKeyboardButton(f'{amount:,} د.ع · {stars:,} ⭐',callback_data=f'nahi_gift:{stars}'))
        k.add(types.InlineKeyboardButton('📋 بطاقاتي',callback_data='nahi_gift:mine'))
        k.add(types.InlineKeyboardButton('معلومات الاستخدام',callback_data='nahi_gift:terms'))
        return self._menu(uid,'🎁 بطاقات هدايا NAHI\nاختر فئة البطاقة. الرصيد لخدمات NAHI فقط، غير قابل للسحب والتحويل النقدي.',k,q)

    def details(self,uid,stars,q):
        amount=PRICES[stars]
        k=types.InlineKeyboardMarkup(row_width=1)
        k.add(types.InlineKeyboardButton(f'⭐ ادفع {stars:,} نجمة',callback_data=f'nahi_gift:pay:{stars}'))
        k.add(types.InlineKeyboardButton('« رجوع',callback_data='nahi_gift:shop'))
        self._menu(uid,f'🎁 بطاقة هدية NAHI\n\nقيمة البطاقة: {amount:,} د.ع\nالسعر: {stars:,} ⭐\n\nيصل الكود بعد تأكيد الدفع. يُستخدم مرة واحدة داخل محفظة NAHI.',k,q)

    def shop(self,m):
        if private(m):self.catalog(m.chat.id)

    def buy(self,q):
        if not q.message or q.message.chat.type!='private' or q.message.chat.id!=q.from_user.id:
            self.bot.answer_callback_query(q.id,'استخدم المحادثة الخاصة');return
        uid=q.from_user.id;kind=q.data.split(':',1)[1]
        if kind=='shop':
            self.bot.answer_callback_query(q.id);self.catalog(uid,q);return
        if kind=='terms':
            self.bot.answer_callback_query(q.id)
            k=types.InlineKeyboardMarkup();k.add(types.InlineKeyboardButton('« رجوع',callback_data='nahi_gift:shop'))
            self._menu(uid,TERMS,k,q);return
        if kind=='mine':
            self.bot.answer_callback_query(q.id)
            k=types.InlineKeyboardMarkup();k.add(types.InlineKeyboardButton('« رجوع',callback_data='nahi_gift:shop'))
            # Display only order identifiers/statuses in the editable menu.
            # Gift codes remain in the purchaser’s private chat and can be copied for redemption.
            with self.connect() as conn,conn.cursor() as c:
                c.execute("SELECT id,stars,amount,state FROM nahi_star_orders WHERE user_id=%s AND state<>'pending' ORDER BY id DESC LIMIT 10",(uid,))
                rows=c.fetchall()
            statuses={'paid':'قيد الإصدار','issued':'صادرة','refunded':'مستردة','refund_pending':'استرداد قيد المعالجة','review':'قيد المراجعة'}
            text='بطاقاتك:\n'+('\n'.join(f'#{i}: {a:,} د.ع · {st:,} ⭐ · {statuses.get(state,state)}' for i,st,a,state in rows) if rows else 'لا توجد بطاقات مدفوعة.')
            self._menu(uid,text+'\n\nلعرض الأكواد الخاصة بأمان استخدم /mycards.',k,q);return
        if kind=='invoiceback':
            with self.connect() as conn,conn.cursor() as c:
                c.execute("UPDATE nahi_star_orders SET expires_at=now() WHERE user_id=%s AND invoice_message_id=%s AND state='pending' AND checkout_id IS NULL RETURNING id",(uid,q.message.message_id))
                cancelled=c.fetchone()
            if not cancelled:
                self.bot.answer_callback_query(q.id,'لا يمكن إلغاء فاتورة قيد الدفع أو مدفوعة',show_alert=True);return
            self.bot.answer_callback_query(q.id);self.catalog(uid);self._delete_menu(uid,q.message.message_id);return
        if kind.isdigit() and int(kind) in PRICES:
            self.bot.answer_callback_query(q.id);self.details(uid,int(kind),q);return
        if not kind.startswith('pay:'):
            self.bot.answer_callback_query(q.id,'الفئة غير صالحة');return
        raw=kind.split(':',1)[1]
        if not raw.isdigit() or int(raw) not in PRICES:
            self.bot.answer_callback_query(q.id,'الفئة غير صالحة');return
        stars=int(raw);amount=PRICES[stars]
        try:self.request('health')
        except Exception:
            self.bot.answer_callback_query(q.id,'خدمة إصدار البطاقات غير متاحة الآن',show_alert=True);return
        with self.connect() as conn,conn.cursor() as c:
            c.execute('SELECT payload,stars,state,invoice_message_id FROM nahi_star_orders WHERE user_id=%s AND menu_message_id=%s FOR UPDATE',(uid,q.message.message_id))
            prior=c.fetchone()
            if prior:
                payload,old_stars,state,invoice=prior
                if old_stars!=stars or state!='pending' or invoice:
                    self.bot.answer_callback_query(q.id,'الفاتورة موجودة بالفعل');return
            else:
                payload=secrets.token_urlsafe(24)
                c.execute('INSERT INTO nahi_star_orders(payload,user_id,stars,amount,menu_message_id) VALUES(%s,%s,%s,%s,%s)',(payload,uid,stars,amount,q.message.message_id))
        self.bot.answer_callback_query(q.id)
        k=types.InlineKeyboardMarkup(row_width=1)
        k.add(types.InlineKeyboardButton(f'ادفع {stars:,} ⭐',pay=True))
        k.add(types.InlineKeyboardButton('« رجوع',callback_data='nahi_gift:invoiceback'))
        invoice=self.bot.send_invoice(chat_id=uid,title='بطاقة هدية NAHI',description=f'رصيد {amount:,} د.ع لخدمات NAHI فقط. بطاقة رقمية غير قابلة للسحب أو التحويل النقدي. الكود يُرسل بعد الدفع.',
            invoice_payload=payload,provider_token='',currency='XTR',prices=[types.LabeledPrice(label='بطاقة هدية NAHI',amount=stars)],start_parameter='giftcards',reply_markup=k)
        with self.connect() as conn,conn.cursor() as c:
            c.execute('UPDATE nahi_star_orders SET invoice_message_id=%s WHERE payload=%s',(invoice.message_id,payload))
        # Official invoices are not editable text. Keep the invoice and remove the old menu only.
        self._delete_menu(uid,q.message.message_id)

    def pre_checkout(self,q):
        ok=False
        try:
            self.request('health')
            with self.connect() as conn,conn.cursor() as c:
                c.execute("SET LOCAL statement_timeout='3s'")
                c.execute('SELECT id,user_id,stars,amount,state,checkout_id,expires_at>now() FROM nahi_star_orders WHERE payload=%s FOR UPDATE',(q.invoice_payload,))
                row=c.fetchone()
                if row:
                    oid,uid,stars,amount,state,checkout,fresh=row
                    ok=(q.currency=='XTR' and q.from_user.id==uid and q.total_amount==stars and PRICES.get(stars)==amount and state=='pending' and fresh and checkout in (None,q.id))
                    if ok and checkout is None:c.execute('UPDATE nahi_star_orders SET checkout_id=%s WHERE id=%s',(q.id,oid))
        except Exception:
            log.warning('NAHI Stars checkout confirmation unavailable');ok=False
        if ok:self.bot.answer_pre_checkout_query(q.id,ok=True)
        else:self.bot.answer_pre_checkout_query(q.id,ok=False,error_message='الفاتورة غير متاحة. لم يُقبل الدفع؛ افتح /giftcards مجدداً.')

    def paid(self,m):
        if not private(m):return
        p=m.successful_payment;uid=m.from_user.id
        if not p or not p.telegram_payment_charge_id:return
        charge=p.telegram_payment_charge_id
        with self.connect() as conn,conn.cursor() as c:
            c.execute('SELECT id,user_id,stars,amount,state,checkout_id FROM nahi_star_orders WHERE payload=%s FOR UPDATE',(p.invoice_payload,))
            row=c.fetchone()
            valid=bool(row and row[1]==uid and row[2]==p.total_amount and PRICES.get(row[2])==row[3] and row[4]=='pending' and row[5] and p.currency=='XTR')
            oid=row[0] if row else None
            c.execute('INSERT INTO nahi_star_receipts(charge_id,payload,user_id,currency,stars,order_id,state) VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(charge_id) DO NOTHING RETURNING charge_id',
                (charge,p.invoice_payload,uid,p.currency,p.total_amount,oid,'paid' if valid else 'review'))
            if not c.fetchone():return
            if valid:c.execute("UPDATE nahi_star_orders SET state='paid',charge_id=%s,paid_at=now() WHERE id=%s",(charge,oid))
        if not valid:
            self.notify(uid,'إشعار دفع يحتاج مراجعة، لا تعاود الدفع. استخدم /paysupport.')
            self.notify(self.admin,'⚠️ دفعة نجوم غير مطابقة مسجلة للمراجعة.')
            return
        if not self.issue(oid):
            self.notify(uid,f'✅ استلمنا طلب #{oid}. إصدار البطاقة قيد المعالجة وستصلك تلقائياً؛ لا تعاود الدفع.')
        self.notify(self.admin,f'⭐ شراء بطاقة NAHI #{oid}: {row[2]} نجمة مقابل رصيد {row[3]:,} د.ع.')

    def issue(self,oid):
        try:
            with self.connect() as conn,conn.cursor() as c:
                c.execute("SELECT user_id,stars,amount,charge_id,state,notified_at FROM nahi_star_orders WHERE id=%s FOR UPDATE",(oid,))
                row=c.fetchone()
                if not row:return False
                uid,stars,amount,charge,state,notified=row
                if state not in ('paid','issued') or not charge:return False
                if state=='issued' and notified:return True
                key=self.code(charge);hashed=hashlib.sha256(key.encode()).hexdigest()
                if state=='paid':
                    reply=self.request('issue',charge_id=charge,code_hash=hashed,stars=stars,amount=amount)
                    if reply.get('status') not in ('issued','redeemed'):
                        c.execute("UPDATE nahi_star_orders SET state='review' WHERE id=%s",(oid,));return False
                    c.execute("UPDATE nahi_star_orders SET state='issued' WHERE id=%s",(oid,))
            k=types.InlineKeyboardMarkup()
            k.add(types.InlineKeyboardButton('استرداد البطاقة في NAHI',url=WALLET_URL))
            if self.notify(uid,f'🎁 بطاقتك NAHI #{oid}\nالرصيد: {amount:,} د.ع\nالنجوم المدفوعة: {stars:,} ⭐\n\nالكود: {code_format(key)}\n\nاستخدمه مرة واحدة داخل محفظة NAHI. احتفظ به بسرية.',reply_markup=k,protect_content=False):
                with self.connect() as conn,conn.cursor() as c:
                    c.execute('UPDATE nahi_star_orders SET notified_at=now() WHERE id=%s AND state=%s',(oid,'issued'))
                return True
            return False
        except Exception:log.warning('NAHI gift card delivery queued for retry');return False

    def my_cards(self,m):
        if not private(m):return
        with self.connect() as conn,conn.cursor() as c:
            c.execute("SELECT id,stars,amount,charge_id,state FROM nahi_star_orders WHERE user_id=%s AND state<>'pending' ORDER BY id DESC LIMIT 10",(m.chat.id,))
            rows=c.fetchall()
        if not rows:return self.bot.send_message(m.chat.id,'لا توجد بطاقات مدفوعة حتى الآن. /giftcards')
        for oid,stars,amount,charge,state in rows:
            status={'paid':'قيد الإصدار','issued':'صادرة','refunded':'مستردة','refund_pending':'استرداد قيد المعالجة','review':'قيد المراجعة'}.get(state,state)
            txt=f'بطاقة #{oid}: {amount:,} د.ع · {stars:,} ⭐ · {status}'
            if state=='issued' and charge:
                try:
                    actual=self.request('status',charge_id=charge).get('status')
                    if actual=='issued':txt+='\n'+code_format(self.code(charge))
                    elif actual=='redeemed':txt+='\nمستردة داخل NAHI.'
                    elif actual!='issued':txt+='\nالبطاقة غير متاحة.'
                except Exception:txt+='\nتعذر التحقق من البطاقة الآن.'
            self.bot.send_message(m.chat.id,txt,protect_content=False)

    def support(self,m):
        if not private(m):return
        detail=arg(m)[:1000]
        if not detail:return self.bot.send_message(m.chat.id,'للدعم أو الاسترداد قبل استعمال البطاقة: /paysupport رقم الطلب والتفاصيل. يُرسل النص ومعرف حسابك إلى صاحب المتجر.')
        self.bot.send_message(self.admin,f'دعم بطاقات NAHI من المستخدم {m.chat.id}:\n{detail}')
        self.bot.send_message(m.chat.id,'تم إرسال طلبك للدعم.')

    def admin_orders(self,m):
        if not private(m) or m.chat.id!=self.admin:return
        with self.connect() as conn,conn.cursor() as c:
            c.execute("SELECT id,stars,amount,state FROM nahi_star_orders WHERE state<>'pending' ORDER BY id DESC LIMIT 20")
            rows=c.fetchall();c.execute("SELECT COUNT(*) FROM nahi_star_receipts WHERE state='review'");review=c.fetchone()[0]
        self.bot.send_message(m.chat.id,'طلبات بطاقات NAHI:\n'+('\n'.join(f'#{i}: {s} ⭐ → {a:,} د.ع · {state}' for i,s,a,state in rows) or 'لا توجد طلبات')+f'\nدفعات تحتاج مراجعة: {review}')

    def refund(self,m):
        if not private(m) or m.chat.id!=self.admin:return
        a=arg(m).split()
        if len(a)!=2 or not a[0].isdigit() or len(a[0])>18 or a[1]!='تأكيد':
            return self.bot.send_message(m.chat.id,'لرد مبلغ حقيقي قبل استرداد البطاقة: /refundorder رقم_الطلب تأكيد')
        oid=int(a[0]);row=None
        try:
            with self.connect() as conn,conn.cursor() as c:
                c.execute("SELECT user_id,charge_id,stars,state FROM nahi_star_orders WHERE id=%s FOR UPDATE",(oid,))
                row=c.fetchone()
                if not row or row[3] not in ('paid','issued') or not row[1]:
                    return self.bot.send_message(m.chat.id,'الطلب غير مؤهل أو تم استرداده سابقاً.')
                uid,charge,stars,state=row
                reply=self.request('revoke',charge_id=charge)
                if reply.get('status') not in ('revoked','missing'):
                    return self.bot.send_message(m.chat.id,'البطاقة مستردة داخل NAHI، تحتاج معالجة دعم يدوية؛ لم يُرد أي نجوم.')
                c.execute("UPDATE nahi_star_orders SET state='refund_pending' WHERE id=%s",(oid,))
            if not self.bot.refund_star_payment(user_id=uid,telegram_payment_charge_id=charge):raise RuntimeError()
        except Exception:
            log.warning('NAHI refund needs manual verification')
            return self.notify(m.chat.id,'تعذر تأكيد الاسترداد؛ راجع معاملات تلجرام قبل إعادة المحاولة.')
        self.record_refund(charge,uid)
        self.notify(uid,f'تم تأكيد استرداد {stars} ⭐ للبطاقة #{oid}.')
        self.notify(self.admin,f'تم رد الطلب #{oid}.')

    def record_refund(self,charge,uid):
        with self.connect() as conn,conn.cursor() as c:
            c.execute("UPDATE nahi_star_orders SET state='refunded',refund_synced=FALSE WHERE charge_id=%s AND user_id=%s AND state<>'refunded'",(charge,uid))
            c.execute("UPDATE nahi_star_receipts SET state='refunded' WHERE charge_id=%s AND user_id=%s",(charge,uid))

    def refunded(self,m):
        if not private(m):return
        p=m.refunded_payment
        if p and p.currency=='XTR':self.record_refund(p.telegram_payment_charge_id,m.from_user.id)

    def start(self):
        if self.available:
            threading.Thread(target=self._background,daemon=True,name='nahi-gift-orders').start()
            log.info('NAHI Stars gift gateway active')
    def _background(self):
        while not self.stop.is_set():
            try:
                with self.connect() as conn,conn.cursor() as c:
                    c.execute("SELECT id FROM nahi_star_orders WHERE state IN ('paid','issued') AND notified_at IS NULL ORDER BY id LIMIT 15")
                    orders=[r[0] for r in c.fetchall()]
                    c.execute("SELECT id,charge_id FROM nahi_star_orders WHERE state='refunded' AND NOT refund_synced LIMIT 15")
                    refunds=c.fetchall()
                for oid in orders:
                    if self.stop.is_set():return
                    self.issue(oid)
                for oid,charge in refunds:
                    if self.stop.is_set():return
                    reply=self.request('refund_notice',charge_id=charge)
                    if reply.get('status')=='refund_review':
                        self.notify(self.admin,f'⚠️ استرداد من تلجرام بعد استعمال بطاقة #{oid}؛ راجع رصيد الحساب وإيصال الدفع يدوياً.')
                    with self.connect() as conn,conn.cursor() as c:
                        c.execute('UPDATE nahi_star_orders SET refund_synced=true WHERE id=%s',(oid,))
            except Exception:log.warning('NAHI gift worker retry')
            self.stop.wait(15)
