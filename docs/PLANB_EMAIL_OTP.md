# Plan B email OTP rollout

Email codes are sent through an authenticated outbound SMTP submission relay. The backend does not accept inbound mail and does not run a public mailbox service.

## Settings and owner controls

The owner can manage the relay and access switches in PasarGuard under **Settings → Plan B access**. SMTP values entered there are encrypted in `client_app_settings` with AES-GCM and the backend HMAC key; the API never returns the password. Legacy deployments can still provide SMTP values through protected server credentials:

- `CLIENT_AUTH_ENABLED`
- `CLIENT_AUTH_HMAC_SECRET`
- `CLIENT_AUTH_SMTP_HOST`
- `CLIENT_AUTH_SMTP_PORT`
- `CLIENT_AUTH_SMTP_USERNAME`
- `CLIENT_AUTH_SMTP_PASSWORD`
- `CLIENT_AUTH_SMTP_FROM`
- `CLIENT_AUTH_SMTP_STARTTLS`

The selected relay must explicitly authorize the sender before live delivery is enabled. The admin page keeps SMTP separate from provider toggles: email login and profile binding cannot be enabled until complete TLS SMTP settings are present.

The server exposes email login only when the backend is enabled, the HMAC key and complete SMTP settings are present, TLS is enabled (STARTTLS or implicit TLS on port 465), and the owner has sent a successful test from the admin page. The test goes to the configured sender address; it confirms that the relay accepted the message, so also check the inbox and spam folder. The admin panel encrypts SMTP credentials before storing them. Legacy SMTP credentials belong in read-only systemd credentials mounted at `/run/secrets`; do not store them in an ordinary `.env`, image, repository, command line, or logs.

The sender domain must be authorized by the selected relay. Configure the provider's SPF and DKIM records and a DMARC policy before production mail testing. A PTR record exists for the current Power host, but that alone does not establish sender-domain alignment or inbox delivery. Public DNS currently has no MX, SPF, or DMARC record for `ravicom.ru` or `planb.ravicom.ru`; inbound MX is not needed for an outbound relay, but a reply-to mailbox must be selected by the owner if replies are expected.

## Cutover gate

Do not enable email login or binding until the test message arrives and the full staging checks pass: correct code, wrong code, expired code, resend interval, rate limit, concurrent verification, repeat login, and account continuity. For a Telegram-only account, the owner must first open that existing authenticated account, request an email code, and confirm it in that same session. The backend then links the `email` identity to the existing immutable account UUID; it never searches by name or PasarGuard note and never creates a second VPN user for that link.

The current production configuration does not contain Plan B SMTP settings. Until those are supplied through the protected credential mechanism and verified in staging, `email_enabled` must remain false. Do not deploy the Telegram-off backend before that gate: production currently has one Telegram-only account.
