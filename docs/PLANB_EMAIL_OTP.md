# Plan B email OTP rollout

Email codes are sent through an authenticated outbound SMTP submission relay. The backend does not accept inbound mail and does not run a public mailbox service.

## Required Plan B settings

Configure these only on the Plan B backend service:

- `CLIENT_AUTH_ENABLED`
- `CLIENT_AUTH_HMAC_SECRET`
- `CLIENT_AUTH_SMTP_HOST`
- `CLIENT_AUTH_SMTP_PORT`
- `CLIENT_AUTH_SMTP_USERNAME`
- `CLIENT_AUTH_SMTP_PASSWORD`
- `CLIENT_AUTH_SMTP_FROM`
- `CLIENT_AUTH_SMTP_STARTTLS`

The requested sender identity defaults to `planb@ravicom.ru`; the selected relay must explicitly authorize this sender before live delivery is enabled.

The server exposes email login only when the backend is enabled, the HMAC key and complete authenticated SMTP settings are present, and TLS is enabled (STARTTLS or implicit TLS on port 465). SMTP credentials belong in read-only systemd credentials mounted at `/run/secrets`; do not store them in an ordinary `.env`, image, repository, command line, or logs.

The sender domain must be authorized by the selected relay. Configure the provider's SPF and DKIM records and a DMARC policy before production mail testing. A PTR record exists for the current Power host, but that alone does not establish sender-domain alignment or inbox delivery. Public DNS currently has no MX, SPF, or DMARC record for `ravicom.ru` or `planb.ravicom.ru`; inbound MX is not needed for an outbound relay, but a reply-to mailbox must be selected by the owner if replies are expected.

## Cutover gate

Do not enable email registration until a staging mailbox receives a code and the full checks pass: correct code, wrong code, expired code, resend interval, rate limit, concurrent verification, repeat login, and account continuity. For a Telegram-only account, the owner must first open that existing authenticated account, request an email code, and confirm it in that same session. The backend then links the `email` identity to the existing immutable account UUID; it never searches by name or PasarGuard note and never creates a second VPN user for that link.

The current production configuration does not contain Plan B SMTP settings. Until those are supplied through the protected credential mechanism and verified in staging, `email_enabled` must remain false. Do not deploy the Telegram-off backend before that gate: production currently has one Telegram-only account.
