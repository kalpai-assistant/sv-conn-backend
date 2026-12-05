# Admin Access Runbook (SVC-75, SVC-422, SVC-423, SVC-424, SVC-429, SVC-440)

`/admin/*` sits behind **two** layers of defence:

1. **Login + role check** (`require_roles(...)`) — enforced per-endpoint.
2. **IP allowlist middleware** (`AdminIPAllowlistMiddleware`) — enforced app-wide
   before the router. Optional; empty allowlist = no restriction (dev-safe).

Even a stolen admin JWT is useless from an unlisted network.

---

## Admin console login (SVC-422)

Email + password, then a TOTP code. No self-signup. Admins are `users` rows with
`role=ADMIN`; `admin_role` holds `admin`, `ops` or `support`.

The phone login is retired: `POST /auth/admin/send-otp` and `verify-otp` return 410
`ADMIN_PHONE_LOGIN_GONE`, and old admin access and refresh tokens get 401.

| Endpoint | Does | Refusals |
|---|---|---|
| `POST /admin/auth/login` | Password step. Returns `requires_totp`, `totp_setup_required`, and a 5-minute `challenge_token`. | 401 `INVALID_CREDENTIALS`, 429 |
| `POST /admin/auth/totp/setup` | First login: returns `otpauth_url`; the app draws the QR. A new secret on every call. | 401 `INVALID_CHALLENGE`, 409 `TOTP_ALREADY_ACTIVE` |
| `POST /admin/auth/totp/verify` | Returns the session JWT, and activates TOTP on first success. | 401 `INVALID_CHALLENGE` / `INVALID_TOTP_CODE`, 409 `TOTP_SETUP_REQUIRED`, 429 |
| `POST /admin/auth/logout` | Ends the session (every token with its `sid`). | 401 |
| `GET /admin/auth/me` | Who is logged in. Console sessions only. | 401 |

**Limits.** Login: 5 attempts per IP per 15 minutes, using the rightmost
`X-Forwarded-For` entry, because a client controls the leftmost. This assumes one
proxy in front of the app; with more, all admins share one bucket. TOTP verify: 10
attempts per admin per 15 minutes. Three wrong passwords in a row lock the account
for 24 hours. Unknown email, wrong password, locked and deactivated accounts all
get the same 401.

**Session.** The JWT lasts 12 hours and has `typ=admin` and a `sid`; role and
`is_active` are read from the DB on every request. Past half its life, a response
carries a fresh token in `X-Admin-Token`, and the client should swap to it. There is
no absolute cap, so an active session can run indefinitely. Admin tokens carry
`aud=eazyserv-admin`, which makes every non-admin path refuse them.

### Add an admin

```bash
# An existing admin keeps their own row and history. Run this right after the
# deploy that adds the columns, once for every existing admin:
uv run python scripts/create_admin.py --email vipul@kalpai.in --phone +919999900001
# Someone new:
uv run python scripts/create_admin.py --email someone@kalpai.in --role ops
```

The password comes from `ADMIN_USER_PASSWORD` or a prompt, never an argument: 12+
characters, at most 72 bytes. On beta, run it through the SSM bastion tunnel in
CLAUDE.md. Nothing is seeded by the migration, so **nobody can log in until this has
run**. Someone new with no `--phone` gets a placeholder phone, `A` + 14 hex.

An admin who predates the migration can't be updated until the script has run for
them, because the CHECK holds every update to it. To list who still needs it:
`SELECT phone FROM users WHERE role = 'ADMIN' AND password_hash IS NULL;`. After the
last one, `ALTER TABLE users VALIDATE CONSTRAINT ck_users_admin_has_login;`.

### SQL recipes

```sql
-- Unlock an account
UPDATE users SET failed_login_count = 0, locked_until = NULL WHERE email = '...' AND role = 'ADMIN';
-- Deactivate (takes effect on the next request)
UPDATE users SET is_active = false WHERE email = '...' AND role = 'ADMIN';
-- Change role (takes effect on the next request)
UPDATE users SET admin_role = 'support' WHERE email = '...' AND role = 'ADMIN';
-- Lost authenticator: the next login goes through setup again
UPDATE users SET totp_secret = NULL, totp_enabled_at = NULL WHERE email = '...' AND role = 'ADMIN';
```

### Who can call what

A consumer or provider token gets 403; an old admin phone-login token or a challenge
token gets 401. `tests/test_admin_console_auth.py::ROUTE_ROLES` holds
this table and fails if a new `/admin` route isn't in it.

| Roles | Routes |
|---|---|
| admin, ops, support | `GET /admin/providers/kyc/pending`, `/providers/kyc/pending/count`, `/providers/{id}/kyc`, `/pros/{id}/kyc`, `/bookings`, `/bookings/{id}`, `/bookings/{id}/timeline`, `/providers`, `/providers/{id}`, `/providers/{id}/team`, `/providers/{id}/invites`, `/pros`, `/pros/{id}`, `/actions`, `/providers/pending-settlements`, `/providers/{id}/payouts`, `/providers/{id}/payout-bookings`, `/payouts/providers`, `/payouts/export.csv`, `/pricing/categories`, `/pricing/config`, `/coupons`, `/coupons/{code}`, `/catalog`, `/catalog/categories/{id}`, `/catalog/services/{id}`, `/disputes`, `/disputes/bookings/{id}`, `/service-requests`, `/service-requests/count`, `/service-requests/{id}` (SVC-440); `POST /admin/disputes`, `/disputes/{id}/review`, `/disputes/{id}/resolve` (SVC-431; support's refunds are capped); the support console (SVC-433): `GET /admin/support/lookup`, `/support/customers/{id}`, `/bookings/{id}/notes`, `/bookings/{id}/eligible-pros`; `POST /admin/bookings/{id}/notes`, `/bookings/{id}/contacted`, `/bookings/{id}/retry-dispatch`, `/bookings/{id}/reassign-pro` |
| admin, ops | `POST /admin/providers/{id}/kyc/verify` + `reject`, `POST /admin/pros/{id}/kyc/verify` + `reject`, `POST /admin/bookings/{id}/cancel`, `POST /admin/providers/{id}/payout` + `requeue-failed`, `POST /admin/pros/{id}/force-remove` + `reassign` (team edits, SVC-427), `POST /services`, `PATCH` + `DELETE /services/{id}`, `PATCH /admin/pricing/categories/{id}` + `/pricing/config/{key}` (SVC-428), `POST /admin/coupons`, `PATCH /admin/coupons/{code}`, `POST /admin/coupons/{code}/deactivate` + `activate` (SVC-429), `POST /admin/catalog/categories` + `/catalog/services`, `PATCH /admin/catalog/categories/{id}` + `/catalog/services/{id}`, `POST .../deactivate` + `activate` on both (SVC-430), `POST /admin/catalog/services/{id}/variants`, `PATCH .../variants/{id}`, `POST .../variants/{id}/deactivate` + `activate`, `GET .../variants/{id}/price-impact` (SVC-481), `GET /admin/analytics/overview` + `/analytics/supply` (read-only dashboards, SVC-432), `GET /admin/analytics/service-requests` (SVC-443), `GET /admin/service-requests/service-search`, `POST /admin/service-requests/{id}/reject` + `reject-with-recommendation` (SVC-442), `POST /admin/service-requests/{id}/approve` (SVC-441), `POST /admin/service-requests/sps/{sp_user_id}/clear-ban` (SVC-508) |
| admin, support | `GET /admin/users` |
| admin | `GET /admin/audit`, `/audit/filters`, `PATCH /admin/users/{id}/deactivate`, `POST /admin/providers/{id}/payout/requeue-reversed` (a reversal is a compliance signal, SVC-426), `POST /admin/app-versions/{platform}/release` (also the CI token) |

Support's writes are the dispute routes (SVC-431), with refunds capped at
`pricing_config.support_refund_limit`, and the support console's booking actions
(SVC-433): notes, "contacted" marks, retry dispatch and reassign-Pro. Admin and ops
have all of these too. Retry dispatch re-runs the existing `new_request` broadcast
on a REQUESTED booking with a fresh offer window (`bookings.dispatch_retried_at`),
and refuses with 409 rather than broadcast to nobody. Reassign-Pro is the SP's own
re-pick (`BookingService.assign`) on an ACCEPTED booking, with the admin as actor:
it moves the job only between Pros of the same SP, by the same rules. Both are
audited, and so is every note.

---

## KYC queue (SVC-424)

`GET /admin/providers/kyc/pending` lists KYC records, and
`GET /admin/providers/kyc/pending/count` returns `{"count": n}`: how many rows the
same filters have across all pages. Both take the same params and defaults, and
read through the same query (`app/services/kyc_queue_service.py`), so the two
can't disagree.

`kind`: `sp` (default), `pro` (team Pros) or `all`. `status`, default `submitted`:

| `status` | Rows | Order |
|---|---|---|
| `submitted` | Waiting for review | Oldest submitted first |
| `verified` | Approved, by an admin or the AI verifier | Newest review first |
| `rejected` | Rejected | Newest review first |
| `pending` | No documents uploaded, so not a review state | Oldest submitted first |
| `auto_approved` | Approved by the AI verifier in the last 7 days | Newest review first |
| `all` | `submitted` + `verified` + `rejected`, never `pending` | Newest submitted first |

A missing time sorts last, and the row id breaks ties. Each row's `kyc_status` says
which state it is in, which `status=all` needs because it mixes them. The console's
"pending" and "approved" filters are `submitted` and `verified`.

Every status leaves out deleted accounts (`users.deleted_at` set; deletion wipes
their documents) and removed Pros (`professionals.is_active = false`; re-adding a
Pro reactivates the same row, so it comes back by itself). A deactivated user stays
in, unless they are also a removed Pro. A Pro-for-self is never listed or counted:
its KYC is its SP's. These rules only cover the queue and the count, so the verify
and reject routes can still act on a removed Pro if called directly.

A badge that includes team Pros must call the count with `kind=all`, since the
default is `sp`.

Rejecting a KYC sends one push to that SP or team Pro in their language (SVC-444),
except a removed Pro. It's enqueued after the commit and is best effort, so a broker
failure still returns 200. The reason stays out of the push, since it shows on a lock
screen. The person reads it in the app: `GET /providers/me` for an SP, the Pro's own
profile for a Pro. Approving sends no push. SMS waits on DLT approval (SVC-225).

---

## Payouts dashboard (SVC-426)

Read-only, in `app/services/payout_dashboard_service.py`. **Payout scope** means a
booking that is completed, PAID and not cash: `PayoutService._payout_scope_filter`,
which is `_owed_filter` without its `settlement_status = pending` clause. Cash
bookings never appear, because the SP already holds that money.

- `GET /admin/payouts/providers?status=&page=&per_page=` (25, max 100): one row per
  SP with a payout-scope booking. Each row has a count and paise for each settlement
  status, `earned_paise` (all five summed), `payable_paise` and `latest_failure_reason`.
  `status` keeps SPs with a booking in that bucket. Sorted by pending paise desc,
  then id. `pending_*` is `_owed_filter`, so it equals the
  `/providers/pending-settlements` row.
- **`pending_paise` is not what gets sent.** `payable_paise` is: the wallet balance,
  floored at 0, which is also the trigger's 202 `amount_paise`. The wallet takes cash
  commission off and only counts bookings Razorpay has settled to us (T+1), so it can
  be lower.
- `latest_failure_reason` is RazorpayX's reason from the newest failed or reversed
  booking. Without one, it's the error of the SP's latest payout attempt, if that
  attempt failed. Otherwise it is null.
- `GET /admin/providers/{id}/payout-bookings?settlement_status=&page=&per_page=`:
  the SP's payout-scope bookings, newest completion first, with the money split in
  paise. `service_amount_paise` is the price fixed at booking time.
- `GET /admin/payouts/export.csv?from=YYYY-MM-DD&to=YYYY-MM-DD`: both dates are
  required, and they are IST days, inclusive, on the completion time. `from > to` or
  a range over 366 days returns 422. Columns, in order: `sp_id, sp_name, booking_id,
  locked_price, commission, sp_payout, booking_completed_at, payout_status`.
  - `locked_price` is `service_amount`, and SVC-410 must keep that meaning.
  - `sp_payout` is `provider_payout + tip_amount`, gross per booking. A range's total
    won't match RazorpayX for the reason above.
  - `sp_name` is the business name, else the user's name.
  - A booking with no completion log row is left out.
  - A cell that starts with `=`, `+`, `-`, `@`, tab or CR gets a leading `'`, so a
    spreadsheet doesn't run it as a formula.

Completion time is the booking's first `booking_status_logs` row with
`to_status = completed`. It is not `settled_at`, which is when Razorpay paid the
customer's money to us.

---

## Coupons (SVC-429)

`/admin/coupons` replaces the SQL inserts. A coupon is never deleted: deactivate is
the kill switch and activate undoes it, since `code` is UNIQUE and a mistaken
deactivate would otherwise burn it. The code can't change after create. Admin creates
are always global; personal (referral) coupons are listed with their owner and can be
edited and switched, but not created here.

- **Code:** trimmed and uppercased, then `^[A-Z0-9]{3,20}$`. Stored lowercase (the
  consumer lookups match on `lower()`), shown uppercase, and matched in any case in the
  URL. A code taken in any case is a 409 `COUPON_CODE_TAKEN`.
- **Usage** is the count of `coupon_redemptions` rows, which the limits also count. A
  redemption is never deleted, so a cancelled booking still uses up one use.
- **Status:** each coupon has exactly one, the first that matches: `inactive`
  (`is_active` false), `expired` (`valid_until` passed), `exhausted` (the global
  `usage_limit` reached; the per-user limit isn't a coupon status), `scheduled`
  (`valid_from` in the future), else `active`.
- **Refusals:** 422 `COUPON_INVALID` with `details.field`. A flat coupon has no
  `max_discount` (sent: 422; switching to flat clears it). `valid_until` must be after
  `valid_from`, and in the future on create (a PATCH may end a coupon early).
  `usage_limit` can't be set below the uses so far.

---

## Service catalog (SVC-430)

`/admin/catalog` adds and edits categories and services without SQL. `GET /admin/catalog`
is the whole tree, inactive rows included: L1 (home tile) → its L2s → their services.
Each service row carries its active-variant count and its active bookings (requested,
accepted, en route or in progress). Variants are edited under the service (SVC-481,
below), and SVC-428's pricing columns are edited at `/admin/pricing`, not here.

- **Nothing is deleted.** Deactivate / activate are the only way a row is switched, and
  PATCH has no `is_active`, so the active-bookings warning can't be skipped.
- **Slugs never change.** A slug is made from the name at create (lowercase, `[a-z0-9-]`,
  dashes collapsed). The consumer app keys its icons, tile images and `/category/$slug`
  route on it. A name or slug that's taken is a 409 `CATALOG_NAME_TAKEN`.
- **Structure.** Two levels. A category holds sub-categories or services, never both
  (Miscellaneous is an L1 holding services). An active row can't sit under an inactive
  one, checked on create, move and activate. These count inactive rows too.
- **Deactivating** a category is refused (409 `CATEGORY_NOT_EMPTY`) while it holds an
  active service or sub-category. Deactivating a service with bookings in flight is a
  409 `SERVICE_HAS_ACTIVE_BOOKINGS` unless the body is `{"confirm": true}`; those bookings
  carry on, and only new ones are refused.
- **Icons** are picked from `app/seed_data/catalog_icons.py` (Lucide names). The
  consumer app doesn't read `icon_key` yet: it still keys icons on the slug.
- **Price unit** (`PER_VISIT`, `PER_SQFT`, `PER_HOUR`, `PER_ITEM`) and **min qty**
  (required for `PER_SQFT` / `PER_HOUR`, refused otherwise) are stored for the
  marketplace stories. Booking still prices from the variant, or `base_price`.
- **Refusals:** 422 `CATALOG_INVALID` with `details.field`. On PATCH a field's own rule
  runs only when it's sent, so an old row holding a value the rules now refuse can still
  be edited.

### Variants (SVC-481)

`/admin/catalog/services/{id}/variants` adds a variant (`POST`, 201), edits one
(`PATCH .../{variant_id}`) and switches it off or on (`POST .../deactivate`, `activate`).
`GET .../price-impact?base_price=X` feeds the confirm dialog. Every one returns the service
detail. Rules live in `app/services/admin_variant_service.py`.

- **Commission is a percent** (`commission_pct`, 0 to below 100, 2 dp). The amounts are
  stored, commission rounded half up to paise, so commission + payout = price. A price-only
  edit keeps the variant's exact ratio. Sending back the percent the screen shows (rounded
  to 2 dp, e.g. 30.04 for ₹240 on ₹799) counts as no change.
- **Raising the commission** is a 409 `COMMISSION_INCREASE_NEEDS_NOTICE` ("Give pros at least
  14 days' notice before saving", `details.old_pct` / `new_pct` / `notice_days`) unless the
  body has `confirm: true`. Same 14 days in every city. Decreases apply at once.
- **Customer GST** (`gst_percent`) is read-only: a new variant copies the service's first
  variant's.
- **Label** unique per service in any case: 409 `VARIANT_LABEL_TAKEN`.
- **Nothing is deleted.** Switching off the service's last active variant is a 409
  `LAST_ACTIVE_VARIANT`; switch the service off instead. SP prices on a switched-off
  variant are kept and come back when it's switched on.
- **The service's base price** follows its cheapest active variant after every variant
  write. On a service with 2+ variants it can't be set directly, on either PATCH route (422
  `CATALOG_INVALID`, field `base_price`); `priced_per_variant` says which.
- SP prices and existing bookings never move. `price-impact` counts the SPs with an active
  price on the variant (KYC verified, active account, any area) and who would cross the
  recommended range.

## Service requests (SVC-440)

The review queue for SPs' proposed catalog services (`service_requests`, SVC-436).
Every role reads. The two rejects and the picker's catalog search (SVC-442),
approve (SVC-441) and clear ban (SVC-508) are admin + ops only, and support gets 403, so the console shows
support a read-only line.

`GET /admin/service-requests` lists requests and `GET /admin/service-requests/count`
returns `{"count": n}`, how many rows the list has across all pages. Both read
through one query (`app/services/admin_service_request_service.py`), so they can't
disagree. Both leave out a request whose SP account is deleted (`users.deleted_at`
set), the same as the KYC queue; the detail route still returns it by id.

| Param | Values | Default |
|---|---|---|
| `status` (both) | `pending`, `approved`, `rejected` (= `REJECTED_WITH_REASON` + `REJECTED_WITH_RECOMMENDATION`), `all` | `pending` |
| `sort` (list) | `newest`; `sp` (SP display name, case-insensitive, then newest); `category` (category name, case-insensitive, then newest) | `newest` |
| `page`, `per_page` (list) | `page ≥ 1`, `1 ≤ per_page ≤ 200` | `1`, `50` |

Anything else is a 422. The row id breaks ties in every sort. A list row:

```json
{"id": "…", "status": "PENDING", "proposed_name": "Window cleaning",
 "category_id": "…", "category_name": "Cleaning", "sp_user_id": "…",
 "sp_display_name": "Rakesh Services", "created_at": "2026-11-26T09:30:00Z",
 "created_service_category_name": null}
```

`created_service_category_name` (SVC-508) is the category of the service an approve
created, which the admin may have changed from the proposed one; null unless
`APPROVED`.

`status` is the stored value: `PENDING`, `APPROVED`, `REJECTED_WITH_REASON` or
`REJECTED_WITH_RECOMMENDATION`. An SP's display name is the business name, else the
user's name, else their phone (a blank string counts as missing). There's no city:
nothing on an SP stores one.

`GET /admin/service-requests/{id}` is one request, or a 404
`SERVICE_REQUEST_NOT_FOUND`:

```json
{"id": "…", "status": "PENDING", "proposed_name": "Window cleaning",
 "proposed_description": "Clean indoor and outdoor windows…",
 "proposed_price": 299.0, "proposed_price_unit": "PER_VISIT",
 "category_id": "…", "category_name": "Cleaning", "created_at": "…",
 "sp": {"user_id": "…", "display_name": "Rakesh Services",
        "business_name": "Rakesh Services", "name": "Rakesh", "phone": "+9198…",
        "kyc_status": "submitted", "is_active": true, "active_ban": null},
 "rejection_reason": null, "recommended_service_id": null,
 "recommended_service_name": null, "created_service_id": null,
 "created_service_name": null, "created_service_category_id": null,
 "created_service_category_name": null, "resolved_at": null,
 "similar_services": [{"service_id": "…", "service_name": "Window & glass cleaning",
   "category_name": "Cleaning", "score": 0.78, "base_price": 499.0, "price_unit": "PER_VISIT"}],
 "similar_pending": [{"request_id": "…", "proposed_name": "Window washing",
   "category_name": "Cleaning", "score": 0.81, "sp_display_name": "Spark Services"}]}
```

- Money is a JSON number in rupees. `base_price` is the service's `base_price`: since
  SVC-481 that's the platform price of its cheapest active variant, not what any SP
  charges (SPs set their own per-variant prices, SVC-406).
- The two similar lists are filled only for a `PENDING` request; a resolved one returns
  `[]` for both and shows its resolution instead (an approved request would otherwise
  match its own new service). They come from SVC-437's detector
  (`get_similarity_detector`), run on the request's name, description and category
  tree, excluding the requesting SP's own requests. Each list holds at most 5, highest
  score first. Scores are 0–1, sent unrounded; the console shows 2 decimals and a ⚠ on
  a similar pending request above 0.75.
- A similar pending request from a deleted SP account is left out, so that list can
  hold fewer than 5. The other SP's name is shown here (admins may see it); the SP-side
  `/catalog/similarity` never returns it.
- `resolved_by` isn't returned.
- `sp.kyc_status` is the SP's KYC: `pending` (no docs yet), `submitted` (waiting for
  review), `verified` or `rejected`. `sp.is_active` is false when the account is
  deactivated (`users.is_active`) or deleted (`users.deleted_at`). Approve reads the
  same two facts (SVC-441).
- `sp.active_ban` (SVC-508) is `{"banned_until", "reason"}` while the SP is banned
  from submitting (not cleared, not expired), else null. `GET /admin/providers/{id}`
  returns the same `active_ban`.
- `created_service_category_id` / `_name` (SVC-508): the created service's category;
  null unless `APPROVED`.

### Rejecting (SVC-442)

`POST /admin/service-requests/{id}/reject` with `{"reason": "…"}`, and
`POST /admin/service-requests/{id}/reject-with-recommendation` with
`{"recommended_service_id": "…"}`. Both return 200 with the updated detail above
(status set, `resolved_at` filled, both similar lists `[]`), so the console needs
no second fetch.

- **Reason:** trimmed, then 1–500 characters. Empty, whitespace-only or over 500
  after trimming is a 422 (FastAPI's validation body). The SP will see it (SVC-439).
- **Errors, in this order:** 404 `SERVICE_REQUEST_NOT_FOUND`; 409
  `SERVICE_REQUEST_NOT_PENDING` with `details: {"status": "<current>"}` when anyone
  has resolved it already; for the recommendation, 422 `RECOMMENDED_SERVICE_INVALID`
  when the service doesn't exist or isn't active (any category is fine). A refused
  call writes nothing: no resolution, no audit row, no ban.
- **One transaction:** the request row is locked, the resolution written
  (`resolved_by` = the admin, `resolved_at` = Postgres `now()`), then SVC-436's spam
  check runs on the SP (it may ban the SP from submitting). Only a plain
  rejection counts as rejected; a rejection with a recommendation counts as
  resolved but not rejected (SVC-508), so adopting a suggestion never moves an SP
  toward a ban,
  then the audit row, then the commit.
- **Audit:** target type `service_request`, target id the request; actions
  `service_request.reject` (reason = the reason) and `service_request.reject_recommend` (no reason);
  `sp_user_id` = the SP; before/after hold `status`, `rejection_reason`,
  `recommended_service_id`, `created_service_id`, `resolved_by`, `resolved_at`. `details` is
  `{"ban": {"banned_until", "reason"}}` when the spam check banned (or extended a
  ban), else `{}`.
- **No push yet.** SVC-439 adds the SP's notification for every resolution.

### Approving (SVC-441)

`POST /admin/service-requests/{id}/approve` creates the catalog service and resolves
the request. Body (any other field, `is_sensitive` and `icon_key` included, is a 422):

```json
{"name": "Window cleaning", "description": "Clean indoor and outdoor windows…",
 "category_id": "…", "price_unit": "PER_VISIT", "base_price": 299,
 "duration_minutes": 60, "min_qty": null, "commission_pct": 30}
```

`name`, `category_id`, `price_unit`, `base_price`, `duration_minutes` and
`commission_pct` are required; `description` and `min_qty` are optional. Returns 200
with the updated detail (`status` `APPROVED`, `created_service_id` +
`created_service_name` filled, `resolved_at` set, both similar lists `[]`).

- **The service** goes through the catalog's own create (`POST /admin/catalog/services`
  rules): name 3–200 characters, unique in its category (case-insensitive); an active
  category with no sub-categories; `base_price` > 0, at most 1000000, 2 dp; duration
  15–480 minutes; `min_qty` required for `PER_SQFT` / `PER_HOUR` and refused for the
  others. It is active, with no icon, and takes its category's sensitivity (change that
  in Pricing config). It gets one variant, "Standard", at `base_price`.
- **Commission:** the Standard variant's split is `commission_pct` of `base_price`,
  rounded half up to paise, and the SP gets the rest, so the two add up to the price
  (`split_at_pct`, the variant editor's rule: 0 ≤ pct < 100, 2 dp). The console
  defaults to 30. Raising it later needs 14 days' notice (SVC-486); lowering it
  applies at once. The catalog's own create keeps `PLATFORM_COMMISSION_PERCENT`.
- **The proposing SP** gets the service in their services (`provider_services`)
  whatever their KYC, an exception to subscribe's verified-only rule: bookings and
  offers still reach only verified SPs. A deactivated or deleted account gets nothing
  added; the service is still created. No price row is created: the SP's price for it
  stays off until they set one in the SP app.
- **Errors, in this order:** 404 `SERVICE_REQUEST_NOT_FOUND`; 409
  `SERVICE_REQUEST_NOT_PENDING` with `details: {"status": "<current>"}`; 422
  `CATALOG_INVALID` with `details.field` (`commission_pct` first, then the catalog
  create's own fields: `name`, `description`, `base_price`, `duration_minutes`,
  `price_unit`, `min_qty`, `category_id`); 409 `CATALOG_NAME_TAKEN` (`details.field`
  `name`). A refused call writes nothing: no service, no variant, no SP row, no audit
  row, and the request stays `PENDING`.
- **One transaction:** the request row is locked, the service and its variant are
  created (the category row is locked), the split is set, the SP row added, the
  request resolved (`resolved_by` = the admin, `resolved_at` = Postgres `now()`), then
  the audit rows, then the commit. No spam check: it counts rejections only.
- **Audit:** two rows. `service.create` (the catalog create's own, target the service)
  and `service_request.approve`: target type `service_request`, target id the request,
  `sp_user_id` = the SP, before/after as for the rejects plus `created_service_id`,
  `details` `{"service_id", "commission_pct" (a number), "sp_added" (bool),
  "sp_kyc_status"}`.
- **No push yet.** SVC-439 adds the SP's notification for every resolution.

### Clearing a ban (SVC-508)

`POST /admin/service-requests/sps/{sp_user_id}/clear-ban`, no body, ends the SP's
active service request ban now. Returns 200:

```json
{"sp_user_id": "…", "ban_id": "…", "banned_until": "…", "reason": "Spam detection: …",
 "cleared_at": "…", "cleared_by": "…"}
```

- **Errors:** 404 `PROVIDER_NOT_FOUND` (no SP with that id); 409 `SP_BAN_NOT_ACTIVE`
  (never banned, expired, or already cleared). support gets 403. A refused call
  writes nothing.
- **One transaction:** the SP's `provider_profiles` row is locked (the spam check's
  lock), every active ban is read `FOR UPDATE` and gets `cleared_at` = Postgres
  `now()` and `cleared_by` = the admin, then the audit rows, then the commit. After
  it the SP can submit again, and the next ban counts only requests resolved after
  the clear.
- **Audit:** `sp_request_ban.clear`, target type `sp_request_ban`, target id the ban,
  `sp_user_id` = the SP, before/after `banned_until`, `reason`, `cleared_at`,
  `cleared_by`. It is in the admin-only audit log (`GET /admin/audit`), not in the SP
  page's history: `GET /admin/actions` lists only the three team actions, because
  support reads it (SVC-423).
- **After the commit:** the analytics view refresh is enqueued, best effort (a broker
  error is logged, the clear still returns 200).

`GET /admin/service-requests/service-search?q=window&limit=20` is the recommend
picker's search: active services in any category, ranked by pg_trgm
`word_similarity(q, name)`, kept at 0.4 or more, ordered by score, then name, then
id. `q` is at most 100 characters, trimmed, and under 2 characters returns `[]`; `limit`
is 1–50 (default 20); anything else is a 422. A row has no score:

```json
[{"service_id": "…", "service_name": "Window cleaning", "category_name": "Cleaning",
  "base_price": 499.0, "price_unit": "PER_VISIT"}]
```

`word_similarity` matches a typed prefix or typo against one word of a name ("win" →
Window cleaning 0.75, "plumbr" → its service at ~0.7). A multi-word query ranks by
its best-matching word, so "deep clean sofa" can put a deep clean above Sofa cleaning.
The console pre-fills the picker with the detail's top 3 similar services and searches
only once the admin types 2 characters.

## Disputes and refunds (SVC-431)

`/admin/disputes` replaces refunding by hand in the Razorpay dashboard. There is no
consumer "I had an issue" button yet, so an admin logs the dispute for the customer.

- **Lifecycle:** `RAISED` → `IN_REVIEW` (picked up; optional) → `RESOLVED` → `CLOSED`.
  Only a completed or cancelled booking can be disputed (409
  `DISPUTE_BOOKING_NOT_FINISHED`), with one open dispute at a time (409
  `DISPUTE_ALREADY_OPEN`, also a partial unique index).
- **Refundable** = what the customer paid for the service (service − discount; never
  the tip), minus the cancel refund and earlier dispute refunds (a failed one doesn't
  count). Nothing left: only `NO_REFUND` (409 `NOTHING_TO_REFUND`). `FULL_REFUND` is
  the whole refundable amount; `PARTIAL_REFUND` is typed, > 0 and ≤ refundable (422
  `DISPUTE_INVALID` with `details.field`). Notes are always required.
- **Online:** a Razorpay refund on the booking's payment, made before anything is saved
  (422 `REFUND_REJECTED` with Razorpay's reason; 502 `REFUND_GATEWAY_ERROR` if it doesn't
  answer). Every refund carries `notes.dispute_id`, and a retry first looks for one
  already made for the dispute, so a retry after a 502 never refunds twice. The dispute
  stays `RESOLVED` (`refund_status` PENDING) until `refund.processed` closes it;
  `refund.failed` leaves it `RESOLVED` with `refund_status` FAILED and the reason
  (retrying is SVC-213).
- **Cash:** a `MANUAL` refund paid outside the app (UPI, say). The amount is a record
  only, Razorpay is never called, and the notes say how it was paid. It closes at once,
  like `NO_REFUND`.
- **Support** may refund up to `pricing_config.support_refund_limit` rupees (seeded 500)
  per dispute: 403 `REFUND_OVER_SUPPORT_LIMIT` above it. Admin and ops are uncapped.
- **Provider pay is never touched.** The platform absorbs dispute refunds: they don't
  change `booking.payment_status`, `payments.status` or `payments.refund_*` (the cancel
  refund's), and write no ledger rows, so the payout is the same. Clawback is a later
  ticket. The refund webhooks find a dispute refund by `notes.dispute_id` (locking the
  dispute), then by `booking_disputes.razorpay_refund_id`, before the cancel lookup.
- **Customer:** a push after the commit (Razorpay refund, manual refund or no refund
  wording). No SMS: that needs a DLT template first.
- `is_disputed` on the bookings list and detail (and `?disputed=`) means the booking was
  ever disputed: a Razorpay chargeback or any dispute row, open or closed.

## Analytics (SVC-432)

`GET /admin/analytics/overview` and `GET /admin/analytics/supply` feed the console's
Overview and Supply dashboards. Admin and ops only (support gets 403). They're
read-only, so nothing is audited. Both take `?weeks=` (1–52, default 12): trends cover
the last `weeks` IST weeks, the current partial week last.

**Cached views.** The numbers come from eight Postgres materialized views
(`app/analytics/views.py`), never the raw tables. Celery beat
(`refresh-analytics-views`) refreshes them every 900 s with `REFRESH ... CONCURRENTLY`,
all in one transaction, so reads never block and every response's `as_of` is that
refresh. The views hold no clock: the service applies the windows against `as_of`.
The SQL lives once. The SVC-432 migration imports the frozen `VIEWS_V1`, and a
`Base.metadata` `after_create` hook builds the same views for the suite's
`create_all`. To change a view, add `VIEWS_V2` and a migration that drops V1 and
creates V2. A long-lived `sc_test` then needs its analytics matviews dropped
(`test_svc_432_migrated_views_match_create_all` says so). Postgres refuses to change
the type of, or drop, a column a view reads, so a migration doing that on `bookings`,
`booking_items`, `booking_status_logs`, `booking_disputes`, `users`,
`provider_profiles`, `professionals`, `addresses`, `services` or `categories` drops
the views first and recreates them after. Adding or renaming a column is unaffected.

**Definitions.** Money is rupees as JSON numbers, ratios are 0..1, `null` means "not
enough history" (never 0).

- **Time:** everything is bucketed by `bookings.created_at` in IST, and weeks start on
  Monday. A "last N days" window is the N whole IST days ending today, today
  included.
- **GMV** = `sum(service_amount)` of COMPLETED bookings: before discount, without
  tips. 7/30/90-day totals. The previous-period figure is `null` unless the
  platform's first booking is on or before that period's first day. A covered period
  with no sales is 0. `change_pct` is null when the previous figure is null or 0.
- **Take rate** = `sum(platform_commission) / GMV`, and **AOV** = GMV / completed
  count, both per week (null for a week with no completed booking).
- **Bookings per day**, for all 7 statuses (the booking's current status), plus
  **refunded**, which is not a status: `payment_status` refunded, or a dispute refund
  that hasn't FAILED (`refund_amount` set; a manual refund's `refund_status` is NULL).
- **Consumer cohorts:** consumers (role consumer) grouped by signup week, counting
  those with at least one COMPLETED booking. Their anchor is the `created_at` of their
  first completed booking. "Rebooked within N" means another booking of any status
  was created within N days of the anchor. Members keep joining (a first completion
  can come months after signup), so each 7/30/90 cell's denominator is the members
  whose N days have elapsed (`matured`). The rate is null while that is 0.
- **Active SPs** = KYC-verified SPs (current status) with at least one booking of any
  status (`bookings.provider_id`) in the period. **Active Pros** = active
  professionals (current `is_active`; a Pro-for-self counts) with at least one booking
  (`bookings.professional_id`). Each is given for the last 7 and 30 days plus a
  weekly trend.
- **New-SP cohorts:** verified SPs grouped by the IST week of `kyc_reviewed_at` (an SP
  without one is left out). Each cell is the share with a booking in the 30 days
  ending at day 30, 60 or 90, and stays null until every member's window has elapsed.
- **SP churn:** verified SPs with no booking created in the last 14 days (never
  booked counts as churned), grouped by the IST month of their user's `created_at`.
  All months are shown.
- **Supply gap:** pincode × service (`booking_items.service_id`; a booking counts once
  per service) over the trend weeks. Demand = bookings created. Unmet = EXPIRED and
  never accepted (no `accepted` status log). A NULL pincode is the `Unknown` row.
  Coverage is a radius, so unmet is the only honest supply signal. The top 30
  pincodes by demand are returned, `Unknown` always included; `truncated` and
  `total_pincodes` say what was cut.
- **Prices:** `booking_items.unit_price` on COMPLETED bookings, all time, by the
  service's own category: min / p25 / median / p75 / max / count.
- **Time to accept:** the first `accepted` status log minus `created_at` (a reopened
  booking's later accepts are ignored), p50/p90 seconds per week. Bookings never
  accepted are left out.
- Marketplace health (sheet / pick rank / boost) needs SVC-419's events and isn't
  here.

### Service requests (SVC-443)

`GET /admin/analytics/service-requests?weeks=` feeds the "Service requests" section
of the Supply dashboard. Same gate (admin, ops), same `weeks` (1–52, default 12),
same `as_of` and refresh as above; nothing audited. Three more views
(`VIEWS_SERVICE_REQUESTS_V1`: `mv_service_requests`, `mv_sp_request_bans`,
`mv_service_request_submits`), created by their own migration, so the rule about
changing a column a view reads now covers `service_requests`, `sp_request_bans` and
`marketplace_events` too.

- **Deleted SPs:** a request, ban or submit event whose SP account is deleted
  (`users.deleted_at`) is left out of every number, the admin queue's rule.
- **Resolved** = status not PENDING (approved, rejected with reason, rejected with
  recommendation); **hours to resolve** = `resolved_at - created_at`.
- **Pending** (`pending.current`) = requests created at or before `as_of` and not
  resolved, or resolved after it. At refresh time this equals the queue's Pending
  count. `thirty_days_ago` is the same count at `as_of` − 30 days, using the
  requests' timestamps (a request resolved since still counts back then);
  `change` = current − thirty_days_ago.
- **Volume** (`created`): requests created per IST week (Monday start).
- **Approval** per IST week of `resolved_at`: `approved`, `rejected_with_reason`,
  `rejected_with_recommendation`, `resolved` (their sum) and `approval_rate` =
  approved / resolved, null with no resolutions.
- **Time to resolution** per IST week of `resolved_at`: p50 / p90 of the hours
  (`percentile_cont`, 1 decimal), null with none. The window figures in `totals`
  are computed over every request resolved in the window, never averaged from the
  weekly points.
- **Top categories:** requests created in the window by `proposed_category_id`,
  most first (ties by name), top 10, with the category's name and its parent (tile)
  name; `parent_name` is null for a level-1 category.
- **Spam-flagged SPs:** distinct SPs with a ban where `cleared_at` is null and
  `banned_until > as_of`. A count only; the ban list isn't here. A clear (SVC-508)
  enqueues a view refresh, so it shows within a refresh rather than at the next
  15-min beat.
- **Similarity hit rate:** `service_request.submitted` events per IST week of their
  `created_at` (`submitted`), those with `shown_hits ≥ 1` (`with_hits`) and
  `hit_rate` = with_hits / submitted, null with none. Counted from the deployment
  of SVC-443; earlier requests have no event.
- `totals` holds every count and rate over the whole window.

## Analytics events (SVC-419)

Marketplace analytics events land in one table, `marketplace_events`, so they can be
joined with bookings and charted later. There are no views or dashboards over it yet,
and no retention job (to be decided before May 2027, under DPDP). Writes go only
through `app/services/marketplace_events.py`.

**Columns.** A typed id goes in its own column (a plain nullable FK, no cascade), never
in the payload: `user_id` (who did it), `sp_id`, `booking_id`, `service_id`,
`service_variant_id`. Everything else is in `payload` (JSONB). `name` is the event name.

**Money** in a payload is an exact 2-decimal string such as `"2400.00"`. Cast it with
`::numeric`, never to float. The app sends a JSON number, which is rounded half up to
2 decimals (`2199.9999999998` → `"2200.00"`). Server events are built from `Decimal`.

**Time.** `created_at` is the server's clock; reports use it. `occurred_at` is the
phone's clock as the app sent it (NULL for server events), kept only for reference.

**Dedupe.** `event_id` is unique. The app makes a UUID per event and resends it on a
retry. A repeat is ignored (`ON CONFLICT DO NOTHING`) and the first row stands, even
when a different user sends the same id.

**Privacy.** No phone, email, lat/lng or free text: every client field is declared and
anything else is refused. `user_pincode` is the selected address's 6-digit pincode, or
null (phone location). Account deletion (SVC-367) sets `user_id` to NULL on the
user's rows and keeps them. `sp_id` stays, like `bookings.provider_id`, since the
tombstoned user row it names holds no personal data.

### Client events: `POST /api/v1/analytics/events`

Login required (any role). One event per request:
`{"event_id": uuid, "name": ..., "occurred_at": ISO-8601 with offset (optional), "properties": {...}}`.
204 on success, also for a repeat. 422 for a name not listed here (the server names
included), an undeclared field at either level, a missing property, a value out of
bounds, or NaN/Infinity. 422 `ANALYTICS_UNKNOWN_REFERENCE` with nothing stored when a
service, variant or SP id names no row. `user_id` is the caller, from the token, and
can't be sent. Rate limit: 600 per user per hour (`rl:analytics_events:<user_id>`).
Each event also writes one log line, `analytics.event name=… event_id=… user_id=…
stored=…`, with no payload.

| Event | Columns | Payload |
| --- | --- | --- |
| `marketplace.sheet_opened` | service, variant | `sp_count_in_area` int ≥ 0, `has_boosted` bool, `user_pincode` |
| `marketplace.sheet_abandoned` (the pro sheet closed without a pick) | service, variant | `time_spent_ms` 0..86,400,000, `scroll_depth_pct` int 0..100 |
| `marketplace.sp_selected` | service, variant, sp | `sp_rank_in_sheet` int ≥ 0 (0 = top), `sp_score` ≥ 0, `price_amount` money, `is_boosted_sp`, `is_outside_range` bool |
| `marketplace.price_change_at_checkout` (SVC-417's 409 dialog) | service, variant, sp | `old_price`, `new_price` money, `user_action` `confirmed` / `abandoned` |
| `marketplace.tile_coming_soon_tapped` | service (the tile has no variant) | `state` `coming_soon` / `no_pros_online`, `user_pincode` |

Every property is required; `user_pincode` may be null.

### Server events

Written by the backend in the same transaction as the change, so a rolled-back change
leaves no event. Server-generated `event_id`, `occurred_at` NULL.

| Event | Written by | Columns | Payload |
| --- | --- | --- | --- |
| `sp.price_set` | `SpPricingService.set_price` (`PATCH /providers/me/pricing/{variant_id}`), only when a price is sent and differs from the stored one. An on/off toggle writes nothing. | user = the SP (this is `by_user_id`), sp, service, variant | `old_price` money or null (first price), `new_price` money, `out_of_bounds` = outside the recommended range (the price is saved anyway) |
| `booking.marketplace_created` | `BookingService.create_booking`, only for a chosen-SP booking (`sp_id`), one row per item. An idempotent retry (SVC-158) doesn't run it again. | user = the customer, sp, booking, service, variant | `locked_price` = the item's unit price, `quantity`, `reference_price` = the variant's platform price (`base_price`) |
| `service_request.submitted` (SVC-443) | `ServiceRequestService.submit` (`POST /providers/me/service-requests`), after the insert. A refused submit (423 / 429 / 422 / 409) writes nothing. | user = the SP, sp | `service_request_id`, `shown_hits` = how many of the detector's top 3 hits (catalog and other SPs' pending, the list the SP app shows) there were for the final submitted text, 0–3, `top_score` = the best hit's score or null, `confirmed_unique`. The detector runs on every submit for this, also a confirmed one. `shown_hits` is a stand-in for what the SP saw while typing (the app only knows that), and counts from deployment. |

There is no rank on `booking.marketplace_created`, because the server never knows it.
The rank is `sp_selected.sp_rank_in_sheet`. To tie a pick to its booking, match the
customer, variant and SP, and take the nearest booking after the pick.

**Example: picks by rank, last 30 days.**

```sql
SELECT (payload->>'sp_rank_in_sheet')::int                AS rank,
       count(*)                                           AS picks,
       round(avg((payload->>'price_amount')::numeric), 2) AS avg_price,
       count(*) FILTER (WHERE (payload->>'is_boosted_sp')::boolean) AS boosted_picks
FROM marketplace_events
WHERE name = 'marketplace.sp_selected'
  AND created_at >= now() - interval '30 days'
GROUP BY 1
ORDER BY 1;
```

## Audit log (SVC-423)

Every admin write writes one `admin_actions` row: who, what, why, before and after,
IP and User-Agent. Rows are never updated or deleted, and there is no route that
could.

**Reading it.** `GET /admin/audit` (paginated, newest first; filter by
`admin_user_id`, `action`, `target_type`, `target_id`, `date_from` inclusive,
`date_to` exclusive; a date with no offset means UTC) and `GET /admin/audit/filters`.
Admin role only, because ops shouldn't review their own actions. `GET /admin/actions`
is the owner history on the Teams screen and the SP/Pro pages: all three roles
(SVC-427), and only the 3 team actions. A Pro row's history
(`target_type=professional&target_id=X`) also lists a reassign that landed the
person on row X (stored against the row they left) and a deactivation that removed
row X (stored against the user).

**Adding a write route.** Call the helper in the handler, in the same transaction as
the change, and add a case to `AUDITED_WRITE_ROUTES` in `tests/test_admin_audit.py`,
which fails until you do. Put a new action name in `app/models/admin_action.py`, in the
`area.verb` form. No migration is needed.

```python
before = snapshot("service", service)   # NULL for a create
...change it...
await audit_admin_action(
    db, audit_actor(request, admin),
    action="service.update", target_type="service", target_id=service.id,
    before=before, after=snapshot("service", service),   # NULL for a delete
)
```

**What can't be in a row.** `before_json` and `after_json` hold the short per-record
lists in `AUDIT_FIELDS`, never a whole record. These are dropped even if a caller
passes them: `password_hash`, `totp_secret`, `fcm_token`, every `*_encrypted` column,
`razorpayx_contact_id`, `razorpayx_fund_account_id`, `kyc_docs`, `kyc_ai_verdict`,
`doorstep_otp`.

**What each route writes.**

| Action | Target | Routes |
|---|---|---|
| `user_deactivated` | `user` | `PATCH /admin/users/{id}/deactivate` |
| `pro_force_removed`, `pro_reassigned` | `professional` | `POST /admin/pros/{id}/force-remove`, `reassign` |
| `kyc.approve`, `kyc.reject` | `provider` or `professional` | the 4 KYC verify and reject routes |
| `booking.force_cancel` | `booking` | `POST /admin/bookings/{id}/cancel` |
| `payout.enqueue` | `provider` | `POST /admin/providers/{id}/payout` |
| `payout.requeue_failed`, `payout.requeue_reversed` | `provider` | the 2 requeue routes |
| `app_version.release` | `app_version` (`target_id` is the platform) | `POST /admin/app-versions/{platform}/release` |
| `service.create`, `service.update`, `service.delete` | `service` | `POST`, `PATCH`, `DELETE /services` |
| `service.create`, `service.update`, `service.deactivate`, `service.activate` | `service` | `POST /admin/catalog/services`, `PATCH /admin/catalog/services/{id}`, `.../deactivate`, `activate` (`details` on a deactivate: `active_bookings`, `confirm`) |
| `category.create`, `category.update`, `category.deactivate`, `category.activate` | `category` | `POST /admin/catalog/categories`, `PATCH /admin/catalog/categories/{id}`, `.../deactivate`, `activate` |
| `variant.create`, `variant.update`, `variant.deactivate`, `variant.activate` | `service_variant` | `POST /admin/catalog/services/{id}/variants`, `PATCH .../variants/{id}`, `.../deactivate`, `activate` (`details.service_id`; a percent change adds `old_pct`, `new_pct`, `confirm`; `service_base_price` in before/after when it followed) |
| `pricing.category_update` | `category` | `PATCH /admin/pricing/categories/{id}` |
| `pricing.config_update` | `pricing_config` (`target_id` is the key) | `PATCH /admin/pricing/config/{key}` |
| `coupon.create`, `coupon.update` | `coupon` | `POST /admin/coupons`, `PATCH /admin/coupons/{code}` |
| `coupon.deactivate`, `coupon.activate` | `coupon` | `POST /admin/coupons/{code}/deactivate`, `activate` |
| `dispute.create`, `dispute.review`, `dispute.resolve` | `dispute` | `POST /admin/disputes`, `/disputes/{id}/review`, `/disputes/{id}/resolve` (`reason` on a resolve is the notes; `details` has `booking_id`, `refundable_before`, `refund_amount_paise`) |

**Exceptions worth knowing.**

- **Payout.** One row when the route accepts (202), with the amount and booking count
  in `details`, committed before the task is enqueued. So a row means "an admin asked",
  not "money moved": a failed enqueue leaves a row and a 500, and an empty batch is a
  202 with a row showing 0. Each attempt's outcome stays in `payout_audits`. An unknown
  provider id is still a 202, with `sp_user_id` NULL.
- **CI release.** The token path writes no row, because no admin acted. Its record is
  the `app_version_published` log line with `release_auth=token`. A request sending
  both the token and a JWT counts as the token.
- **Actions that write no row.** Refused ones, and deactivating an unknown id (a silent
  204).
- **Pricing (SVC-428).** `before_json` / `after_json` hold only the fields the save
  changed, including `bounds_pct` when turning `is_sensitive` off clears it. A save
  that changes nothing is a 200 with no row.

**IP and User-Agent.** Recording them never fails the action: an IP that doesn't parse
saves NULL, and the User-Agent is cut to 512 characters. The IP comes from
`appended_client_ip`, the same helper as the login limit. **Before the epic reaches
beta**, check the real `X-Forwarded-For` there and correct that one helper if needed
(see SVC-422's operational gaps). Audit rows only start on beta at that deploy.

**Downgrading.** The migration's downgrade deletes every row outside the 3 team
actions, because the old schema can't hold them. Copy the table first if they matter.
App Runner's auto-rollback redeploys the old image and never runs a downgrade.

---

## IP allowlist config

Two env vars in `.env`:

```bash
# Comma-separated CIDRs. Empty = no restriction (dev-safe default).
ADMIN_ALLOWED_IPS=""

# When the API sits behind a load balancer / CDN (ALB, Cloudflare), the real
# client IP arrives in X-Forwarded-For. Only enable this when the LB/CDN is
# known to strip inbound XFF headers — otherwise clients can spoof.
ADMIN_TRUST_FORWARDED_FOR=false
```

### Environment defaults

| Env | `ADMIN_ALLOWED_IPS` | `ADMIN_TRUST_FORWARDED_FOR` |
|---|---|---|
| Local dev | empty (no restriction) | `false` |
| Staging | office egress IPs, comma-separated | `true` (behind ALB) |
| Production | office IPs + VPN IPs; no home IPs unless emergency | `true` |

---

## Adding an admin's IP

1. Get the current egress IP from the admin's machine:
   ```bash
   curl ifconfig.me
   ```
2. Append to `ADMIN_ALLOWED_IPS` in the deploy env vars.
3. Redeploy (or `kubectl rollout restart` / equivalent).
4. Verify from the admin's machine:
   ```bash
   curl -H "Authorization: Bearer <admin-jwt>" https://api.eazyserv.com/api/v1/admin/providers/kyc/pending
   ```

**Don't add home IPs.** Home IPs churn (DHCP), so a next-day 403 wastes ops
time. Use the office network, or if a home admin is essential, put them
behind Cloudflare Access (post-beta upgrade).

---

## How it works

- Middleware runs **before** the router — a bad IP is rejected without ever
  touching admin route code or DB.
- Only paths starting with `${API_V1_PREFIX}/admin` are checked; everything
  else (bookings, health, docs) bypasses.
- Malformed CIDR entries are dropped at startup with an ERROR log rather than
  crashing the app — a typo shouldn't take non-admin traffic down.
- 403 responses are deliberately generic (`"Admin access is restricted from
  this network."`). We never leak which IPs are allowed.
- Every rejection is logged at WARNING with the offending IP, path, and
  user-agent — so ops can identify a genuine admin whose IP changed vs. a
  probe.

---

## What happens in each mode

### Dev (empty allowlist)

```
GET /api/v1/admin/kyc → 200 (no IP check; role check still applies)
```

### Production (allowlist set)

```
Admin from listed IP:   GET → 200 (both layers pass)
Admin from other IP:    GET → 403 (middleware blocks; role check never runs)
Non-admin JWT + listed IP: GET → 403 (IP passes, role fails at handler)
```

### Attacker with a leaked admin JWT

- From an unlisted network: 403 at the middleware; no way in short of
  compromising an allowlisted machine.
- From an allowlisted network: JWT works. This is a known limitation —
  compensating controls are session TTL (short JWT expiry) and log-based
  anomaly detection.

---

## What this does NOT protect against

- **Compromised admin machine on an allowed network.** Partly addressed by
  console TOTP (SVC-422). Cloudflare Access is still post-beta.
- **XSS / CSRF on the admin panel.** Different threat, handled at the
  frontend / CORS layer.
- **Insider abuse.** An admin with legit credentials from a legit network can
  still act maliciously. The audit log (SVC-423) records it but doesn't stop it.

---

## Alternative implementations considered

- **Cloudflare Access (Zero Trust SSO)** — right answer long-term. Requires
  Cloudflare Zero Trust setup + user directory integration. Deferred to
  post-beta to keep the seed budget lean.
- **Google Workspace OIDC** — requires backend OAuth flow, admin login page.
  Bigger change; also deferred.

IP allowlist is the minimum-viable admin-hardening for beta — 2 SP, no new
vendor dependency, works today.
