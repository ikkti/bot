# تشغيل البوت على Altare

اختر مستودع `ikkti/bot` والفرع `altare`. استخدم Python 3.11. تثبيت `pip install -r requirements.txt`، وتشغيل `sh start-altare.sh`، ومسار فحص الصحة `/healthz`. يعمل Flask على `0.0.0.0` ومنفذ `PORT` الذي يوفره Altare.

في متغيرات البيئة الخاصة بالخادم (وليس في GitHub):
- `TELEGRAM_BOT_TOKEN`: توكن البوت الحالي من BotFather.
- `WEBHOOK_SECRET`: قيمة عشوائية خاصة بين 32 و256 حرفاً، من A-Z/a-z/0-9/_/-. لا تستخدم توكن البوت نفسه.
- `CLOUDFLARE_ACCOUNT_ID` و`CLOUDFLARE_API_TOKEN`: إعدادات مزود الذكاء الاصطناعي الموجود في الكود. يمكن تخصيص `CLOUDFLARE_MODEL` و`CLOUDFLARE_VISION_MODEL`.
- `WEBHOOK_HOST`: اختياري إذا وفر Altare عنوان HTTPS في `ALTARE_URL`. قيمة مثل رابط التطبيق المخصص بعد النشر، بدون مسار.
- `ADMIN_ID` و`BOT_NAME` و`SECRET_KEY`: اختيارية.
- `DB_DIR`: مسار قابل للكتابة داخل مساحة بيانات دائمة، إن توفرت؛ لا تفترض أن ملفات نشر Git دائمة. يخزن المشروع قائمة المستخدمين محلياً، ومحادثات الذكاء الاصطناعي في ذاكرة العملية.

بعد التأكد من تهيئة رابط HTTPS والسر، اضبط `REGISTER_WEBHOOK=1` فقط عندما تريد نقل استقبال رسائل هذا البوت إلى Altare. Telegram يسمح بعنوان webhook واحد لكل بوت، لذا هذه الخطوة تستبدل عنوان الخادم القديم. لا تفعّله على preview. لا يوجد رابط عام لإعادة ضبط webhook أو إظهار توكن Telegram.

صفحة `/healthz` تعرض حالة الخدمة و`webhook_ready` دون كشف بيانات اعتماد، لكن لا تثبت وصول رسالة Telegram أو عمل مزود الذكاء الاصطناعي. تحقق عملياً بإرسال رسالة للبوت بعد تفعيل webhook.
