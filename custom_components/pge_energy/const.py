from datetime import date, timedelta
from enum import StrEnum

DOMAIN = "pge_energy"
VERSION = "0.15.1"
PLATFORMS = ["sensor", "binary_sensor", "event"]

# Custom panel (registered once per HA instance, not per entry).
# Default title/icon; Configure → Panel can hide the sidebar link or change chrome.
# Sidebar *order* is owned by HA / Browser Mod (never mutate user-store sidebar keys).
PANEL_URL_PATH = "pge"
PANEL_WEBCOMPONENT = "pge-energy-panel"
PANEL_SIDEBAR_TITLE = "PGE"
PANEL_SIDEBAR_ICON = "mdi:transmission-tower"
FRONTEND_URL_PATH = "/pge_energy_frontend"
BRAND_URL_PATH = "/pge_energy_brand"
PANEL_SETUP_KEY = f"{DOMAIN}_panel_setup"
WS_SETUP_KEY = f"{DOMAIN}_ws_setup"
CONF_BEARER_TOKEN = "bearer_token"
CONF_ENCRYPTED_PERSON_ID = "encrypted_person_id"
CONF_ACCOUNT_ID = "account_id"
CONF_ACCOUNT_KEY = "account_key"
# Encrypted identifiers required for billing/programs GraphQL ops.
CONF_ENCRYPTED_ACCOUNT_NUMBER = "encrypted_account_number"
CONF_ENCRYPTED_PREMISE_ID = "encrypted_premise_id"
CONF_ENCRYPTED_SA_ID = "encrypted_sa_id"
CONF_INCLUDE_BILLING = "include_billing"
DEFAULT_INCLUDE_BILLING = True
CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_REFRESH_CREDENTIAL = "refresh_credential"
CONF_DEVICE_KEY = "cognito_device_key"
# True after PGE definitely rejected the stored password. Stored as an explicit
# bool because entry-data merges cannot delete a key; saving new credentials
# writes False.
CONF_PASSWORD_REJECTED = "password_rejected"
# True after a background password login met an MFA challenge (PGE turned on
# SMS MFA for the account; the challenge itself texts the phone). The password
# is then never sent by a background login again; a refresh credential still
# works. Explicit bool like CONF_PASSWORD_REJECTED; saving new credentials
# writes False.
CONF_PASSWORD_MFA_REQUIRED = "password_mfa_required"
CONF_TOKEN_EXPIRES_AT = "token_expires_at"
CONF_AUTH_MODE = "auth_mode"
# Apigee bearer tokens are short-lived; renew this far before wall-clock expiry.
TOKEN_EXPIRY_SKEW_SECONDS = 300
AUTH_MODE_CREDENTIAL = "credential"
# Legacy entries only — no longer creatable via config flow.
AUTH_MODE_MANUAL_TOKEN = "manual_token"
CONF_POLLING_INTERVAL = "polling_interval"
CONF_POLLING_INTERVAL_UNIT = "polling_interval_unit"
CONF_SYNC_LOCAL_TIME = "sync_local_time"
CONF_CORRECTION_WINDOW = "correction_window"
CONF_HOURLY_BACKFILL_DAYS = "hourly_backfill_days"
CONF_INCLUDE_COST = "include_cost"
CONF_INCLUDE_DIAGNOSTICS = "include_diagnostics"
CONF_CAPTURE_GRAPHQL_DIAGNOSTICS = "capture_graphql_diagnostics"
CONF_BACKFILL_CONCURRENCY = "backfill_concurrency"
CONF_AUTO_BACKFILL = "auto_backfill"
CONF_HISTORY_MODE = "history_mode"
CONF_HISTORY_START_DATE = "history_start_date"
CONF_API_HOST = "api_host"
PGE_API_HOST_ENV = "PGE_API_HOST"


class HistoryMode(StrEnum):
    FULL = "full"
    START_DATE = "start_date"


class PollingIntervalUnit(StrEnum):
    MINUTES = "minutes"
    HOURS = "hours"
    DAYS = "days"


class TodPeriod(StrEnum):
    """Named Time of Day periods.

    ``E_TOU_PERIODS`` are the three periods PGE's Oregon E-TOU tariff uses
    (off-peak / mid-peak / on-peak). Other rate plans may expose additional
    named periods via the portal (reserved below); they are never produced by
    the offline schedule.
    """

    OFF_PEAK = "off_peak"
    MID_PEAK = "mid_peak"
    ON_PEAK = "on_peak"
    PEAK = "peak"
    HIGH_PEAK = "high_peak"
    SUMMER_PEAK = "summer_peak"
    WINTER_PEAK = "winter_peak"
    CRITICAL_PEAK = "critical_peak"


# The three E-TOU periods the offline schedule engine can produce.
E_TOU_PERIODS: tuple[str, ...] = (
    TodPeriod.OFF_PEAK.value,
    TodPeriod.MID_PEAK.value,
    TodPeriod.ON_PEAK.value,
)

# ---------------------------------------------------------------
# Time of Day feature flags + entity unique IDs
# ---------------------------------------------------------------
ENABLE_TOD_SENSORS = True

# TOD sensors live on the same per-account device as usage/billing.
ENTITY_UNIQUE_TOD_PERIOD = "tod_period"
ENTITY_UNIQUE_TOD_PRICE = "tod_price"
ENTITY_UNIQUE_TOD_VS_BASIC_SAVINGS = "tod_vs_basic_savings"

# Per-entry TOD configuration (options flow / WS save). Blank/unset overrides
# fall through to the bundled rate catalog in tod_tariff.py.
CONF_TOD_RATE_OFF_PEAK = "tod_rate_off_peak"
CONF_TOD_RATE_MID_PEAK = "tod_rate_mid_peak"
CONF_TOD_RATE_ON_PEAK = "tod_rate_on_peak"
CONF_TOD_RATE_BASIC_SERVICE = "tod_rate_basic_service"

# rate_source attribute values on the TOD sensors. ``catalog`` is the bundled
# row effective today; ``default`` is the earliest row, used only when the date
# is before every row (a wrong clock).
RATE_SOURCE_OVERRIDE = "override"
RATE_SOURCE_CATALOG = "catalog"
RATE_SOURCE_DEFAULT = "default"

# Portal rate-plan identifiers observed in the GQL responses.
RATE_PLAN_TOU = "TOU"
RATE_PLAN_BASIC = "BASIC"


# UI default: every 4 hours on the Pacific clock grid starting at midnight
# (00:00, 04:00, 08:00, 12:00, 16:00, 20:00). Hour- and day-unit polls align to
# sync_local_time; minute units stay a fixed interval (min 15).
DEFAULT_POLLING_INTERVAL = 4
DEFAULT_POLLING_INTERVAL_UNIT = PollingIntervalUnit.HOURS
DEFAULT_SYNC_LOCAL_TIME = "00:00:00"
DEFAULT_SYNC_LOCAL_HOUR = 0  # derived from DEFAULT_SYNC_LOCAL_TIME
MIN_POLLING_INTERVAL = 15
DEFAULT_CORRECTION_WINDOW = 7
MIN_CORRECTION_WINDOW = 2
MAX_CORRECTION_WINDOW = 31
DEFAULT_BACKFILL_CONCURRENCY = 2
MAX_BACKFILL_CONCURRENCY = 4
DEFAULT_HOURLY_BACKFILL_DAYS = 365
DEFAULT_AUTO_BACKFILL = True
DEFAULT_INCLUDE_COST = True
DEFAULT_INCLUDE_DIAGNOSTICS = True
DEFAULT_CAPTURE_GRAPHQL_DIAGNOSTICS = False
DEFAULT_HISTORY_MODE = HistoryMode.FULL
# Matches statistics lookback floor in statistics.py (_async_anchor_sum).
DEFAULT_HISTORY_FLOOR = date(2019, 1, 1)
DEFAULT_HISTORY_FLOOR_ISO = DEFAULT_HISTORY_FLOOR.isoformat()
# Live DAILY ranges under ~31 days hard-error; pad short windows to this length.
MIN_DAILY_REQUEST_DAYS = 31
# Size thresholds for a MONTHLY billing-period total parked on the 1st. Imports
# never use them to tell totals from hours (fork issue 45). They are used only by
# the one-time migrations: the coarse-total record migration labels a 1st as
# `monthly` (kWh and cost), and the signed-usage split migration treats a state
# below the kWh value as fine-grained.
MONTHLY_LUMP_MIN_KWH = 200.0
MONTHLY_LUMP_MIN_COST = 50.0
# Values of the import Store record (`coarse_kwh_dates` / `coarse_cost_dates`)
# for a local day whose midnight row holds a DAILY or MONTHLY total. A real
# hourly value can be any size, so a parked total is never told apart by size.
COARSE_TIER_DAILY = "daily"
COARSE_TIER_MONTHLY = "monthly"
# When a scheduled poll finds yesterday still incomplete, retry this often until
# hourly validates complete (PGE often publishes after midnight).
CATCHUP_RETRY_HOURS = 2

# Cognito InitiateAuth throttle / password-attempt lockout backoff (shared per email).
# Live probe (2026-07-29): TooManyRequestsException under ~20-way parallel USER_PASSWORD_AUTH;
# no Retry-After header. Password lockout message is NotAuthorizedException
# "Password attempts exceeded" after 5 wrong passwords (AWS exponential lockout, max ~15m).
COGNITO_RATE_LIMIT_DEFAULT_SECONDS = 60.0
COGNITO_RATE_LIMIT_LOCKOUT_SECONDS = 900.0
COGNITO_RATE_LIMIT_MAX_SECONDS = 900.0
# Login budget (fork issue 46). Shared per login email under its own hass.data
# key, which entry unload never drops, so a reload keeps the budget and the
# Cognito cooldown above.
LOGIN_BUDGET_DATA_KEY = f"{DOMAIN}_login_budget"
# A token this process obtained less than this long ago and then rejected is
# not renewed again: a second login seconds after the first cannot fix a
# rejection that the first one did not. A forced login at the start of a job
# inside this window reuses that token too.
TOKEN_FRESH_WINDOW_SECONDS = 60.0
# Renewals forced by rejected tokens, in a row with no accepted request in
# between, before forced renewals pause. Two lets one real mid-job expiry
# and one more renewal through.
TOKEN_RENEWAL_MAX_UNACCEPTED = 2
# How long forced renewals pause once that limit is reached. Same length as
# the Cognito password lockout. After the pause one more login is allowed.
TOKEN_RENEWAL_COOLDOWN_SECONDS = 900.0
# Lifetime assumed for a token whose expiry the token exchange did not return,
# counted from when this process obtained it. Nothing documents the real
# lifetime of the Apigee bearer, so this stays short. Without it an unknown
# expiry counts as expired and every request would log in first.
TOKEN_UNKNOWN_EXPIRY_LIFETIME_SECONDS = 300.0

# Backfill hang recovery (progress watchdog + hard release + tier/save bounds).
BACKFILL_STALL_TIMEOUT = timedelta(minutes=30)
BACKFILL_STALL_POLL_SECONDS = 60
BACKFILL_TIER_TIMEOUT = timedelta(hours=2)
BACKFILL_CANCEL_GRACE = 30.0  # seconds to honour cancel before orphaning the task
IMPORT_STATE_SAVE_TIMEOUT = 60.0
# Non-critical import-state saves coalesce into one debounced background write.
IMPORT_STATE_SAVE_DEBOUNCE_SECONDS = 3.0
# Rapid config-entry reloads share one network refresh per entry per window.
# A second setup inside the window keeps hydrated entities and retries once.
RELOAD_REFRESH_COOLDOWN_SECONDS = 60.0
# Recorder ack: verify, then re-issue the write on mismatch (dropped import jobs).
STATISTICS_ACK_WRITE_ATTEMPTS = 3
STATISTIC_ID_SUFFIX_CONSUMPTION = "_consumption"
STATISTIC_ID_SUFFIX_RETURN = "_return"
STATISTIC_ID_SUFFIX_COST = "_cost"
STATISTIC_ID_SUFFIX_COMPENSATION = "_compensation"
STATISTIC_ID_SUFFIX_TEMPERATURE = "_temperature"

# Billing / programs long-term statistic id suffixes (external).
STATISTIC_ID_SUFFIX_ACCOUNT_BALANCE = "_account_balance"
STATISTIC_ID_SUFFIX_AMOUNT_DUE = "_amount_due"
STATISTIC_ID_SUFFIX_BILL_AMOUNT = "_bill_amount"
STATISTIC_ID_SUFFIX_BILL_KWH = "_bill_kwh"
STATISTIC_ID_SUFFIX_PAYMENT_AMOUNT = "_payment_amount"
STATISTIC_ID_SUFFIX_BILL_AVG_TEMPERATURE = "_bill_avg_temperature"
STATISTIC_ID_SUFFIX_YTD_PROGRAM_SAVINGS = "_ytd_program_savings"
STATISTIC_ID_SUFFIX_LAST_PAYMENT_AMOUNT = "_last_payment_amount"

# Entity unique-id suffixes (entity_id ≈ sensor.pge_<account>_<name>).
# Home Assistant alone compiles these entities' statistics; the integration
# writes only the external pge_energy:… statistics (fork issues 35 and 52).
# Friendly names stay distinct from external Energy labels (issue #37).
ENTITY_NAME_LIFETIME_IMPORT = "Lifetime import"
ENTITY_NAME_LIFETIME_EXPORT = "Lifetime export"
ENTITY_NAME_LIFETIME_COST = "Lifetime cost"
ENTITY_NAME_LIFETIME_COMPENSATION = "Lifetime compensation"
ENTITY_NAME_OUTDOOR_TEMPERATURE = "Outdoor temperature"
ENTITY_UNIQUE_ENERGY = "energy"
ENTITY_UNIQUE_RETURN = "return"
ENTITY_UNIQUE_COST = "cost"
ENTITY_UNIQUE_COMPENSATION = "compensation"
ENTITY_UNIQUE_TEMPERATURE = "latest_temperature"
ENTITY_UNIQUE_HOURLY_ENERGY = "latest_hourly_energy"
ENTITY_UNIQUE_HOURLY_RETURN = "hourly_return"
ENTITY_UNIQUE_HOURLY_COST = "hourly_cost"
ENTITY_UNIQUE_HOURLY_COMPENSATION = "hourly_compensation"
ENTITY_UNIQUE_YESTERDAY_ENERGY = "yesterday_energy"
ENTITY_UNIQUE_YESTERDAY_RETURN = "yesterday_return"
ENTITY_UNIQUE_YESTERDAY_COST = "yesterday_cost"
ENTITY_UNIQUE_YESTERDAY_COMPENSATION = "yesterday_compensation"
ENTITY_UNIQUE_SYNC_STATUS = "sync_status"
ENTITY_UNIQUE_SYNC_PHASE = "sync_phase"
ENTITY_UNIQUE_SYNC_PROGRESS = "sync_progress"
ENTITY_UNIQUE_SYNC_ETA = "sync_eta"
ENTITY_UNIQUE_SYNC_DETAIL = "sync_detail"
ENTITY_UNIQUE_SYNC_ERROR = "sync_error"

# Billing / programs sensor entity unique-id suffixes.
ENTITY_UNIQUE_ACCOUNT_BALANCE = "account_balance"
ENTITY_UNIQUE_AMOUNT_DUE = "amount_due"
ENTITY_UNIQUE_DUE_DATE = "due_date"
ENTITY_UNIQUE_LAST_PAYMENT_AMOUNT = "last_payment_amount"
ENTITY_UNIQUE_LAST_PAYMENT_DATE = "last_payment_date"
ENTITY_UNIQUE_CURRENT_BILL_AMOUNT = "current_bill_amount"
ENTITY_UNIQUE_CURRENT_BILL_KWH = "current_bill_kwh"
ENTITY_UNIQUE_CURRENT_BILL_START = "current_bill_start"
ENTITY_UNIQUE_CURRENT_BILL_END = "current_bill_end"
ENTITY_UNIQUE_BILL_PREVIOUS_BALANCE = "bill_previous_balance"
ENTITY_UNIQUE_BILL_CURRENT_CHARGES = "bill_current_charges"
ENTITY_UNIQUE_BILL_AVG_TEMPERATURE = "bill_avg_temperature"
ENTITY_UNIQUE_YTD_PROGRAM_SAVINGS = "ytd_program_savings"
ENTITY_UNIQUE_LIFETIME_PAYMENTS = "lifetime_payments"
ENTITY_UNIQUE_LIFETIME_BILLED = "lifetime_billed"
ENTITY_UNIQUE_BILLING_LAST_SYNC = "billing_last_sync"
# Open-cycle estimates from getEnergyTrackerData (portal "Current Use" card).
ENTITY_UNIQUE_EST_CURRENT_CHARGES = "est_current_charges"
ENTITY_UNIQUE_EST_NEXT_BILL_MIN = "est_next_bill_min"
ENTITY_UNIQUE_EST_NEXT_BILL_MAX = "est_next_bill_max"
ENTITY_UNIQUE_BILLING_CYCLE_DAY = "billing_cycle_day"
ENTITY_UNIQUE_BILLING_CYCLE_TOTAL_DAYS = "billing_cycle_total_days"

# Programs detail sensors.
ENTITY_UNIQUE_NEXT_PTR_EVENT_DATE = "next_ptr_event_date"
ENTITY_UNIQUE_NET_METERING = "net_metering"

# Peak Time Rebate event sensors (manual schedule + GraphQL detection).
ENTITY_UNIQUE_PTR_EVENT_ACTIVE = "ptr_event_active"
ENTITY_UNIQUE_PTR_EVENT_DETECTED = "ptr_event_detected"
ENTITY_UNIQUE_PTR_EVENT_START = "ptr_event_start"
ENTITY_UNIQUE_PTR_EVENT_END = "ptr_event_end"

# Alert summary entities (fork issue 202): created whatever the options.
ENTITY_UNIQUE_FAILED_DAYS = "failed_days"
ENTITY_UNIQUE_ALERTS = "alerts"

# Billing / programs binary sensor entity unique-id suffixes.
BINARY_UNIQUE_AUTOPAY = "autopay"
BINARY_UNIQUE_PAPERLESS_BILL = "paperless_bill"
BINARY_UNIQUE_PROGRAM_PEAK_TIME_REBATES = "program_peak_time_rebates"
BINARY_UNIQUE_PROGRAM_GREEN_FUTURE = "program_green_future"
BINARY_UNIQUE_PROGRAM_TIME_OF_DAY = "program_time_of_day"
BINARY_UNIQUE_PROGRAM_SMART_THERMOSTAT = "program_smart_thermostat"
BINARY_UNIQUE_PROGRAM_HABITAT_SUPPORT = "program_habitat_support"
BINARY_UNIQUE_PROGRAM_SMART_CHARGING = "program_smart_charging"
BINARY_UNIQUE_PROGRAM_SMART_BATTERY = "program_smart_battery"
BINARY_UNIQUE_SYNC_PROBLEM = "sync_problem"
BINARY_UNIQUE_REAUTH_REQUIRED = "reauth_required"

SYNC_STATUS_IDLE = "idle"
SYNC_STATUS_REFRESHING = "refreshing"
SYNC_STATUS_BACKFILLING = "backfilling"
SYNC_STATUS_COMPLETE = "complete"
SYNC_STATUS_FAILED = "failed"

SYNC_PHASE_IDLE = "idle"
SYNC_PHASE_CORRECTION = "correction"
SYNC_PHASE_HOURLY = "hourly"
SYNC_PHASE_DAILY = "daily"
SYNC_PHASE_MONTHLY = "monthly"
SYNC_PHASE_BILLING_SNAPSHOT = "billing_snapshot"
SYNC_PHASE_BILLING_HISTORY = "billing_history"
SYNC_PHASE_PROGRAMS = "programs"
SYNC_PHASE_DOWNLOADING_PDFS = "downloading_pdfs"

# Bill PDF download (opt-in; default off).
CONF_DOWNLOAD_BILL_PDFS = "download_bill_pdfs"
DEFAULT_DOWNLOAD_BILL_PDFS = False
CONF_BILL_PDF_FORM = "bill_pdf_form"
DEFAULT_BILL_PDF_FORM = "detailed"
CONF_BILL_PDF_RETENTION = "bill_pdf_retention"
DEFAULT_BILL_PDF_RETENTION = "latest"
CONF_BILL_PDF_ROLLING_COUNT = "bill_pdf_rolling_count"
DEFAULT_BILL_PDF_ROLLING_COUNT = 12
# Apigee origins. Preferred host is first. Paths below attach to whichever
# origin the resolver marks active. Tokens go only to these hosts or to an
# operator pin on PGE_API_HOST_SUFFIX (fork issues 7 and 8). See
# docs/DATA_CONTRACT.md.
# https://github.com/spencerthayer/homeassistant-pge/pull/39
PGE_API_HOST_SUFFIX = ".portlandgeneral.com"
PGE_API_HOSTS: tuple[str, ...] = (
    "https://api.portlandgeneral.com",
    "https://apix.portlandgeneral.com",
)
PGE_API_TOKEN_PATH = "/pg-token-implicit-aws/token"
PGE_API_GRAPHQL_PATH = "/pge-graphql"
PGE_API_BILL_PDF_PATH = "/pge-bill-api/pdf/bills"
APIGEE_CLIENT_ID = "rHuS10KrfsLwFAr2sZ7MHh7oHELGx6YK"
PGE_PORTAL_ORIGIN = "https://portlandgeneral.com"
PGE_PORTAL_REFERER = "https://portlandgeneral.com/"
PGE_WIDGET_ORIGIN = "https://widget.portlandgeneral.com"
PGE_WIDGET_REFERER = "https://widget.portlandgeneral.com/"
PGE_TOD_PAGE_URL = "https://portlandgeneral.com/about/info/pricing-plans/time-of-day"
BILL_PDF_MAX_BYTES = 10 * 1024 * 1024
# Retained bill PDFs are served only by an authenticated, admin-only view at
# ``BILL_PDF_URL_BASE/<entry_id>/<YYYY-MM-DD_form.pdf>``. The panel opens one
# through a signed URL that stays valid for this long.
BILL_PDF_URL_BASE = f"/api/{DOMAIN}/bill_pdf"
BILL_PDF_VIEW_SETUP_KEY = f"{DOMAIN}_bill_pdf_view_setup"
BILL_PDF_SIGNED_URL_TTL = timedelta(seconds=60)

# Statistics and entities of the bill PDF parser that 0.13 removed (fork issue 51).
# Still listed so the upgrade clean-up (``bill_pdf_cleanup.py``) and entry
# removal can clear what an older version left behind.
LEGACY_BILL_PDF_STATISTIC_SUFFIXES: tuple[str, ...] = (
    "_bill_pdf_amount_due",
    "_bill_pdf_total_kwh",
    "_bill_pdf_payment_received",
    "_bill_pdf_balance_forward",
    "_bill_pdf_previous_amount_due",
    "_bill_pdf_energy_delivery_charges",
    "_bill_pdf_basic_charge",
    "_bill_pdf_energy_use_charge",
    "_bill_pdf_transmission_charge",
    "_bill_pdf_distribution_charge",
    "_bill_pdf_power_cost_adjustment",
    "_bill_pdf_regulatory_adjustments",
    "_bill_pdf_state_pass_throughs",
    "_bill_pdf_program_charges",
    "_bill_pdf_green_future_charge",
    "_bill_pdf_taxes_and_investments",
    "_bill_pdf_local_tax",
    "_bill_pdf_public_purpose_charge",
)
LEGACY_BILL_PDF_LINE_ITEM_METRICS: tuple[str, ...] = (
    "payment_received",
    "balance_forward",
    "previous_amount_due",
    "energy_delivery_charges",
    "basic_charge",
    "energy_use_charge",
    "transmission_charge",
    "distribution_charge",
    "power_cost_adjustment",
    "regulatory_adjustments",
    "state_pass_throughs",
    "program_charges",
    "green_future_charge",
    "taxes_and_investments",
    "local_tax",
    "public_purpose_charge",
)
LEGACY_ENTITY_UNIQUE_BILL_PDF_PARSE_STATUS = "bill_pdf_parse_status"
LEGACY_BILL_PDF_ENTITY_UNIQUE_SUFFIXES: tuple[str, ...] = (
    LEGACY_ENTITY_UNIQUE_BILL_PDF_PARSE_STATUS,
    *(f"bill_pdf_{metric}" for metric in LEGACY_BILL_PDF_LINE_ITEM_METRICS),
)

# All external statistic suffixes owned by one config entry (cleared on remove).
ENTRY_STATISTIC_SUFFIXES: tuple[str, ...] = (
    STATISTIC_ID_SUFFIX_CONSUMPTION,
    STATISTIC_ID_SUFFIX_RETURN,
    STATISTIC_ID_SUFFIX_COST,
    STATISTIC_ID_SUFFIX_COMPENSATION,
    STATISTIC_ID_SUFFIX_TEMPERATURE,
    STATISTIC_ID_SUFFIX_ACCOUNT_BALANCE,
    STATISTIC_ID_SUFFIX_AMOUNT_DUE,
    STATISTIC_ID_SUFFIX_BILL_AMOUNT,
    STATISTIC_ID_SUFFIX_BILL_KWH,
    STATISTIC_ID_SUFFIX_PAYMENT_AMOUNT,
    STATISTIC_ID_SUFFIX_BILL_AVG_TEMPERATURE,
    STATISTIC_ID_SUFFIX_YTD_PROGRAM_SAVINGS,
    STATISTIC_ID_SUFFIX_LAST_PAYMENT_AMOUNT,
)

CONF_MANUAL_SYNC_ACTION = "manual_sync_action"
MANUAL_SYNC_ACTION_REFRESH = "refresh"
MANUAL_SYNC_ACTION_BACKFILL = "backfill"

OPERATION_NAME = "GetUsageCompare"

# Peak Time Rebate event alerts (domain events on pge_energy_alert).
ALERT_PTR_EVENT_DETECTED = "ptr_event_detected"
ALERT_PTR_EVENT_STARTING = "ptr_event_starting"
ALERT_PTR_EVENT_ACTIVE = "ptr_event_active"
ALERT_PTR_EVENT_ENDED = "ptr_event_ended"

# Operations and account-lifecycle alerts (fork issue 202; alert_manager.py).
ALERT_AUTH_FAILED = "auth_failed"
ALERT_AUTH_RECOVERED = "auth_recovered"
ALERT_SYNC_FAILED = "sync_failed"
ALERT_SYNC_RECOVERED = "sync_recovered"
ALERT_BILLING_SYNC_FAILED = "billing_sync_failed"
ALERT_BILLING_SYNC_RECOVERED = "billing_sync_recovered"
ALERT_NEW_BILL = "new_bill"
ALERT_AMOUNT_DUE_CHANGED = "amount_due_changed"
ALERT_AUTOPAY_CHANGED = "autopay_changed"
ALERT_PROGRAM_ENROLLMENT_CHANGED = "program_enrollment_changed"
# Every alert type the integration fires, Peak Time Rebate included.
ALERT_TYPES: tuple[str, ...] = (
    ALERT_AUTH_FAILED,
    ALERT_AUTH_RECOVERED,
    ALERT_SYNC_FAILED,
    ALERT_SYNC_RECOVERED,
    ALERT_BILLING_SYNC_FAILED,
    ALERT_BILLING_SYNC_RECOVERED,
    ALERT_NEW_BILL,
    ALERT_AMOUNT_DUE_CHANGED,
    ALERT_AUTOPAY_CHANGED,
    ALERT_PROGRAM_ENROLLMENT_CHANGED,
    ALERT_PTR_EVENT_DETECTED,
    ALERT_PTR_EVENT_STARTING,
    ALERT_PTR_EVENT_ACTIVE,
    ALERT_PTR_EVENT_ENDED,
)

# ``source`` of an alert payload: the code path that observed the change.
ALERT_SOURCE_POLL = "poll"
ALERT_SOURCE_BILLING = "billing"
ALERT_SOURCE_LOGIN = "login"

# Failure ``reason`` categories. Fixed strings the integration writes; a
# payload never carries server message text.
ALERT_REASON_AUTH = "auth"
ALERT_REASON_PASSWORD_REJECTED = "password_rejected"
ALERT_REASON_MFA_UNSUPPORTED = "mfa_unsupported"
ALERT_REASON_LOGIN_CHALLENGE = "login_challenge"
ALERT_REASON_RATE_LIMITED = "rate_limited"
ALERT_REASON_TOKEN_REJECTED = "token_rejected"
ALERT_REASON_CONNECTION = "connection"
ALERT_REASON_API = "api"
ALERT_REASON_IMPORT = "import"
ALERT_REASON_OTHER = "other"
ALERT_REASONS: tuple[str, ...] = (
    ALERT_REASON_AUTH,
    ALERT_REASON_PASSWORD_REJECTED,
    ALERT_REASON_MFA_UNSUPPORTED,
    ALERT_REASON_LOGIN_CHALLENGE,
    ALERT_REASON_RATE_LIMITED,
    ALERT_REASON_TOKEN_REJECTED,
    ALERT_REASON_CONNECTION,
    ALERT_REASON_API,
    ALERT_REASON_IMPORT,
    ALERT_REASON_OTHER,
)
# Reasons Home Assistant's own reauth repair already covers.
ALERT_AUTH_REASONS = frozenset({ALERT_REASON_AUTH, ALERT_REASON_PASSWORD_REJECTED, ALERT_REASON_MFA_UNSUPPORTED})

# ``cause`` of an ``amount_due_changed`` alert.
ALERT_CAUSE_NEW_BILL = "new_bill"
ALERT_CAUSE_PAYMENT = "payment"
ALERT_CAUSE_OTHER = "other"

# Programs whose enrollment flips send ``program_enrollment_changed``; each
# name is the prefix of a ``ProgramsSnapshot.<name>_enrolled`` field.
ALERT_PROGRAMS: tuple[str, ...] = (
    "peak_time_rebates",
    "time_of_day",
    "green_future",
    "smart_thermostat",
    "habitat_support",
    "smart_charging",
    "smart_battery",
)

# PTR event window validation (Pacific-local hours).
PTR_EVENT_MIN_DURATION_HOURS = 1
PTR_EVENT_MAX_DURATION_HOURS = 8
PTR_EVENT_MAX_PAST_DAYS = 7
PTR_EVENT_STARTING_WARN_MINUTES = 15

# Alert thresholds (fork issue 202).
# Failed polls in a row before ``sync_failed``; failed billing syncs in a row
# before ``billing_sync_failed``. An auth failure alerts at once.
SYNC_FAILURE_ALERT_POLLS = 3
BILLING_FAILURE_ALERT_SYNCS = 3
# A bill first seen more than this many days after its date is recorded with
# no ``new_bill`` alert (after a long outage), like ``PTR_EVENT_MAX_PAST_DAYS``.
NEW_BILL_MAX_AGE_DAYS = 7
# A bill dated more than this many days after today (Pacific) is ignored: no
# alert and no baseline move, so one bad date cannot block every later bill.
NEW_BILL_MAX_FUTURE_DAYS = 2
# Hours a usage failure streak must last before the ``sync_stalled`` repair.
SYNC_STALLED_REPAIR_HOURS = 72
