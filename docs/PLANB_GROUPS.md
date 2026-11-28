# Plan B PasarGuard groups

This policy applies only to Plan B. It does not change or describe any other product.

| PasarGuard group | Purpose | Assignment path |
| --- | --- | --- |
| `group1` | People to whom the owner issued a subscription link personally | Manual issuance by the owner |
| `planb_users` | People who register in the Plan B app and receive a personal subscription there | Backend client-account provisioning |

Keep these memberships separate. App registration must resolve the configured group by the stable name `planb_users`; it must never add a person to `group1` or move existing members. Manual issuance continues to use `group1`.

## Production database state (2026-11-25)

- `group1`: internal PasarGuard ID 1; five user memberships; six inbound routes.
- `planb_users`: internal PasarGuard ID 2; no user memberships at audit time; six inbound routes matching `group1`.
- The previous ID 2 was unused. Before changing the group key, all foreign-key references and `admin_roles.access.allowed_group_ids` were audited. Only the six inbound associations referenced the former `planb_users` ID; no users or templates did.
- The ID change was tested on a database copy, then applied transactionally after a mode-0600 SQLite backup. `foreign_key_check` returned no rows and `integrity_check` returned `ok`.
- The active Plan B backend resolves provisioning groups by configured name, not by numeric ID. The names above are the product contract; internal numeric IDs are database-local and must not be hardcoded in application code.

Do not infer ownership from a note, email, route, or group ID. Do not automatically migrate memberships between these groups. Any future group reordering requires a fresh reference audit and verified backup first.
