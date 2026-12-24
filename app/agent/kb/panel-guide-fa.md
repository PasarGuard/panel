# راهنمای راه‌اندازی پنل PasarGuard

این سند مرجع داخلی دستیار هوشمند پنل است. هر بخش یک موضوع کامل را پوشش می‌دهد تا دستیار
بتواند مرحله‌به‌مرحله راهنمایی کند.

## نصب و پیش‌نیازها

نصب پنل با اسکریپت رسمی انجام می‌شود. برای دیتابیس پیشنهادی (TimescaleDB):

```bash
sudo bash -c "$(curl -fsSL https://github.com/PasarGuard/scripts/raw/main/pasarguard.sh)" @ install --database timescaledb
```

برای نصب سبک و آزمایشی از SQLite استفاده کنید:

```bash
sudo bash -c "$(curl -fsSL https://github.com/PasarGuard/scripts/raw/main/pasarguard.sh)" @ install
```

پس از نصب، فایل‌ها در `/opt/pasarguard` و داده‌ها در `/var/lib/pasarguard` قرار می‌گیرند.
تنظیمات محیطی در `/opt/pasarguard/.env` است. پیش‌نیازها: دامنه با گواهی SSL معتبر، پورت آزاد
(پیش‌فرض ۸۰۰۰)، و دسترسی روت برای سرویس systemd. برای مشاهده لاگ‌ها از `pasarguard logs` استفاده کنید.

## ساخت حساب مالک (Owner) و اولین ورود

۱. کلید یک‌بارمصرف بسازید: `pasarguard cli generate-temp-key`
۲. آدرس `https://YOUR_DOMAIN:8000/dashboard/` را باز کنید.
۳. صفحه ورود، فرم «راه‌اندازی مالک» را نشان می‌دهد؛ کلید، نام‌کاربری و رمز قوی را وارد کنید.
۴. ارتقای یک ادمین موجود به مالک فقط وقتی ممکن است که **مالکی در پنل نباشد** (مثلاً پس از حذف مالک قبلی):
   `POST /api/setup/owner/upgrade` با بدنهٔ `key` (کلید یک‌بارمصرف) و `username`. تا وقتی مالکی وجود دارد این
   مسیر `409 owner already exists` برمی‌گرداند؛ برای تغییر مالک باید ابتدا مالک فعلی حذف شود.

رمز باید حداقل ۸ کاراکتر، شامل حرف بزرگ، حرف کوچک، رقم و کاراکتر ویژه باشد.

## نقش‌ها و سطوح دسترسی

پنل سه نقش پیش‌فرض دارد: `owner` (دسترسی کامل)، `administrator` (مدیریت کاربران، نودها، هاست‌ها و
تنظیمات) و `operator` (فقط کاربران خودش). هر نقش یک نقشهٔ مجوز دارد که هر منبع (users، nodes،
hosts، settings، hwids، agent، shop و …) و هر عمل (create، read، update، delete، …) را جدا تعیین می‌کند.
دامنهٔ دسترسی هر عمل می‌تواند `own` (فقط رکوردهای خود ادمین) یا `all` باشد. مالک همیشه از همهٔ
بررسی‌ها عبور می‌کند.

برای ساخت نقش سفارشی: `POST /api/admin-role` با بدنهٔ `permissions`، `limits`، `features` و `access`.
با `limits.max_users` سقف تعداد کاربران و با `access.allowed_group_ids` محدودهٔ گروه‌ها را ببندید.

## هسته (Core) و کانفیگ Xray

پنل بدون کانفیگ هسته کار نمی‌کند. یک هستهٔ Xray با JSON معتبر بسازید:

- `POST /api/core` با فیلدهای `name`، `type` (xray یا wg)، `config` و در صورت نیاز
  `exclude_inbound_tags` و `fallbacks_inbound_tags`.
- کانفیگ باید حداقل یک inbound با پروتکل‌های پشتیبانی‌شده (vless، vmess، trojan، shadowsocks،
  hysteria2، wireguard) داشته باشد.
- پس از ذخیره، پنل هسته را روی نودها بالا می‌آورد و وضعیت آن در `GET /api/core` دیده می‌شود.

نمونهٔ حداقلی inbound برای VLESS + REALITY:

```json
{
  "inbounds": [
    {
      "tag": "vless-reality",
      "listen": "0.0.0.0",
      "port": 443,
      "protocol": "vless",
      "settings": {"clients": [], "decryption": "none"},
      "streamSettings": {
        "network": "tcp",
        "security": "reality",
        "realitySettings": {
          "dest": "www.example.com:443",
          "serverNames": ["www.example.com"],
          "privateKey": "<private-key>",
          "shortIds": [""]
        }
      }
    }
  ]
}
```

## افزودن نود (Node)

نود، سروری است که ترافیک کاربران را سرو می‌کند. `POST /api/node` بدنهٔ `NodeCreate` را می‌خواهد و این
فیلدها اجباری‌اند: `name`، `address`، `connection_type` (`grpc` یا `rest`)، `server_ca` (گواهی سروری که
هنگام نصب نود ساخته می‌شود)، `keep_alive` (ثانیه)، `core_config_id` (شناسهٔ CoreConfig موجود) و `api_key`
(کلید API همان نود). `port` (پیش‌فرض ۶۲۰۵۰)، `api_port` (۶۲۰۵۱)، `usage_coefficient` و `data_limit`
اختیاری‌اند. کانفیگ پروتکل‌ها در CoreConfig و Host تعریف می‌شود، نه در بدنهٔ نود. پس از افزودن، دکمهٔ
«اتصال» در داشبورد نود را راه‌اندازی می‌کند و وضعیت `connected` یا `error` نمایش داده می‌شود.

- `usage_coefficient` ضریب محاسبهٔ ترافیک است (مثلاً ۱.۵ برای نودی که ترافیک مصرفی را گران‌تر حساب می‌کند).
- برای نودهای NAT یا تونل‌شده، آدرس را همان آدرس عمومی و پورت را پورت سرویس بدهید.
- در چند نود، پنل کاربران را به‌صورت زنده سینک می‌کند؛ اگر ناتس (NATS) فعال باشد چند ورکر مجازند.

## افزودن هاست (Host) و تنظیمات دور زدن فیلترینگ

هاست لایهٔ نمایش کانفیگ به کاربر است و تعیین می‌کند لینک اشتراک چه شکل و چه ویژگی‌هایی داشته باشد.

فیلدهای مهم: `remark`، `address`، `port`، `sni`، `host`، `path`، `security` (none/tls/reality)،
`alpn` (h2، http/1.1، h3)، `fingerprint`، `allowinsecure`، `is_disabled`، `priority`.

- `fragment` (شکستن TLS hello) برای عبور از DPI روی اپراتورهای سخت‌گیر: مقدار رایج
  `packets: "tlshello"`, `length: "100-200"`, `interval: "10-20"`.
- `noise` برای REALITY/WS: `type: rand`, `packet: "10-20"`, `delay: "10-16"`.
- `mux` (smux/yamux/h2mux) برای کاهش تعداد اتصال‌ها و عبور بهتر از محدودیت هم‌زمانی.
- اگر اپراتور UDP را می‌بندد، هاست‌های Hysteria2/QUIC را غیرفعال و TCP/REALITY را اولویت بدهید.
- اگر SNI مسدود است، از REALITY با `serverNames` معتبر و `shortIds` متنوع استفاده کنید.
- برای هر کاربر حداقل دو هاست متفاوت نگه دارید تا کانفیگ تکراری بین کاربران ایجاد نشود.

## گروه‌ها و قالب‌های کاربر

- `Group`: مجموعه‌ای از inboundها. کاربر فقط inboundهای گروه‌های فعال خودش را می‌بیند.
- `UserTemplate` (قالب کاربر): data_limit، expire_duration، hwid_limit، group_ids و next_plan را
  از پیش تعریف می‌کند و در ساخت کاربر استفاده می‌شود.
- `ClientTemplate`: قالب کانفیگ کلاینت (xray/sing-box/clash) که پنل هنگام تولید اشتراک تزریق می‌کند.

## ساخت کاربر و اشتراک

`POST /api/user` با `username`، `data_limit` (بایت، ۰ یعنی نامحدود)، `expire` (ثانیه یا تاریخ ISO)،
`status` (active/on_hold/disabled)، `group_ids`، `hwid_limit` و در صورت نیاز `next_plan`.

لینک اشتراک: `https://YOUR_DOMAIN:8000/sub/<token>` و فرمت‌های اختصاصی با مقدارهای `ConfigFormat`:
`/sub/<token>/clash_meta`، `/sub/<token>/sing_box`، `/sub/<token>/clash`، `/sub/<token>/xray`،
`/sub/<token>/wireguard`، `/sub/<token>/outline`، `/sub/<token>/links`، `/sub/<token>/links_base64` و
`/sub/<token>/info` برای اطلاعات حساب. (نام‌ها با زیرخط نوشته می‌شوند؛ `clash-meta` یا `sing-box`
خطای اعتبارسنجی می‌دهد.)

- `on_hold`: کاربر تا اولین اتصال، تاریخ انقضا مصرف نمی‌شود.
- `next_plan`: پس از پایان حجم یا زمان، پلن بعدی خودکار فعال می‌شود.
- `sub_revoked_at`: با `POST /api/user/{username}/revoke_sub` توکن اشتراک باطل و توکن تازه صادر می‌شود.
- قوانین اشتراک (`subscription.rules`) بر اساس User-Agent مشخص می‌کنند کدام اپ چه فرمتی بگیرد.

## محدودیت دستگاه (HWID)

ثبت دستگاه از سمت کلاینت انجام می‌شود: درخواست اشتراک باید هدر `X-HWID` داشته باشد و پنل آن را
(`register_user_hwid`) ثبت می‌کند. با `hwid_limit` سقف دستگاه تعیین می‌شود؛ اگر
`settings.hwid.forced=true` باشد، اشتراک بدون هدر HWID کار نمی‌کند. این مسیرهای ادمین `user_id`
**عددی** می‌خواهند (نه نام کاربری): `GET /api/user/{user_id}/hwids` برای دیدن،
`DELETE /api/user/{user_id}/hwids/{hwid}` برای آزادکردن یک دستگاه مشخص (مقدار خودِ HWID، نه شناسهٔ
رکورد) و `POST /api/user/{user_id}/hwids/reset` برای پاک‌کردن همهٔ دستگاه‌ها.

## ربات تلگرام

در تنظیمات، `telegram.enable=true` و توکن BotFather را بگذارید. دو روش اجرا:

- `webhook`: نیازمند `webhook_url` عمومی و `webhook_secret`؛ سریع‌تر و مناسب چند ورکر.
- `long-polling`: ساده‌تر، اما فقط با یک ورکر (بدون NATS) کار می‌کند.

`telegram.for_admins_only=true` ربات را فقط برای ادمین‌ها فعال می‌کند. برای دستیار هوشمند،
`agent.telegram_enable` را روشن نگه دارید؛ کاربران عادی با `agent.telegram_allow_clients=true`
می‌توانند دربارهٔ اتصال و خرید سؤال بپرسند.

## کلید API و اتوماسیون

`POST /api/api-key` یک کلید `pg_key_...` می‌سازد. هدر `Authorization: Bearer pg_key_...` یا
`X-Api-Key` پذیرفته می‌شود. `max_requests` سقف درخواست و `delete_on_limit` حذف خودکار کلید پس از
رسیدن به سقف را کنترل می‌کند. کلیدها را هرگز در متن یا لاگ عمومی نگذارید.

## پشتیبان‌گیری و بازیابی

- SQLite: فایل `/var/lib/pasarguard/db.sqlite3` را با سرویس متوقف کپی کنید.
- PostgreSQL/TimescaleDB: `pg_dump` بگیرید و در بازیابی، ابتدا اسکیمای خالی بسازید.
- `.env` و کلیدهای TLS را جداگانه نگه دارید؛ در `.env` رمز دیتابیس و توکن ربات است.

## عیب‌یابی سریع

- **داشبورد بالا نمی‌آید**: `pasarguard logs`، پورت ۸۰۰۰، گواهی SSL و `UVICORN_HOST`.
- **کاربر وصل نمی‌شود**: وضعیت گروه‌ها، فعال بودن inbound در کانفیگ هسته، و لاگ نود.
- **کانفیگ‌ها یکی هستند**: در هاست‌ها تنوع `remark`/`port`/`sni`/`shortIds` بگذارید و از
  «اتصال هوشمند» برای تولید ترکیب یکتا استفاده کنید.
- **همه چیز کند است**: ضریب مصرف نود، پهنای باند سرور، و تعداد اتصال‌های mux را بررسی کنید.
- **خطای ۴۰۳**: مجوز نقش را چک کنید؛ دامنهٔ `own` فقط رکوردهای خود ادمین را اجازه می‌دهد.
