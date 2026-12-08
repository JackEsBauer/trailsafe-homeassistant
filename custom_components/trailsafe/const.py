DOMAIN = "trailsafe"
DEFAULT_SCAN_INTERVAL = 30
CONF_SERVER_URL = "server_url"
CONF_API_KEY = "api_key"
# Repair issue raised while the key owner's plan doesn't include the API.
ISSUE_PAID_PLAN = "paid_plan_required"
ISSUE_INSECURE_URL = "insecure_url"
ISSUE_OLD_AIOHTTP = "outdated_aiohttp"
# First aiohttp without the known CVEs (Home Assistant 2026.10+ ships it).
SAFE_AIOHTTP = (3, 14, 4)
# Fired on every arrival-check state change (none / active / overdue_self /
# overdue_family), for automations.
EVENT_ARRIVAL_CHECK = f"{DOMAIN}_arrival_check"
ARRIVAL_STATES = ["none", "active", "overdue_self", "overdue_family"]

# Caps on what a (possibly hostile) server can make us hold.
MAX_JSON_BYTES = 5 * 1024 * 1024
MAX_AVATAR_BYTES = 1024 * 1024
MAX_ARRIVAL_CHECKS = 200
MAX_TEXT = 255
