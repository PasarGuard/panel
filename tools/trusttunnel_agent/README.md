# TrustTunnel access agent

This small FastAPI service changes only the managed client credentials file and
reloads one TrustTunnel endpoint. It runs on the endpoint host as the same
unprivileged OS user that owns the endpoint process. Keep it behind private
HTTPS networking and an IP allowlist; do not publish it to the public Internet.

The backend sends only `POST /v1/credentials` and
`DELETE /v1/credentials/{username}` with the shared bearer token. The agent
accepts generated `planb_<24 hex>` names, writes the credential file atomically
with mode `0600`, reloads the endpoint with `SIGHUP`, and asks the endpoint CLI
to generate the owner's `tt://` link. It never accepts a shell command or a file
path from a request. Link responses contain bearer credentials and must not be
logged.

## Endpoint setup

Configure the endpoint to read a dedicated TOML client-credentials file. Do not
point `TRUSTTUNNEL_CREDENTIALS_FILE` at the main endpoint settings file: the
agent deliberately understands a narrow file containing only `[[client]]`
records. Set the endpoint's subscription host/address so the CLI can produce an
HTTPS subscription link. Confirm the endpoint version supports `SIGHUP` reload
and the CLI `--format deeplink --subscription-only` options.

Run the service with these environment variables:

- `TRUSTTUNNEL_AGENT_TOKEN`: random secret of at least 32 characters. Set the
  same value as backend `TRUSTTUNNEL_AGENT_TOKEN`.
- `TRUSTTUNNEL_CREDENTIALS_FILE`: dedicated managed credentials TOML path.
- `TRUSTTUNNEL_ENDPOINT_BINARY`: absolute path to the endpoint executable.
- `TRUSTTUNNEL_SETTINGS_FILE`: endpoint settings file passed to the CLI.
- `TRUSTTUNNEL_HOSTS_FILE`: endpoint hosts file passed to the CLI.
- `TRUSTTUNNEL_SUBSCRIPTION_ADDRESS`: public hostname, optionally `:port`.

Install FastAPI and Uvicorn in an isolated environment and launch `agent:app`
from this directory under a supervised service. Terminate TLS at a private
reverse proxy or service mesh, enforce network access there, and set a strict
request body limit. The backend client disables environment proxies and refuses
HTTP URLs and redirects.

Before connecting a real endpoint, validate configuration and credential
reloads on a disposable host. The application feature flag remains OFF until
the endpoint, provider, and at least one reviewed tariff are configured.
