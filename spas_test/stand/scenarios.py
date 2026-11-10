"""Operator-authored actions; neither model output nor incident text becomes argv."""

REPAIR = ("spas-lab", "start", "demo-service")
DISABLE_DEBUG = ("spas-lab", "disable-debug", "demo-service")
REQUIRE_ADMIN_AUTH = ("spas-lab", "require-admin-auth", "demo-service")

RUNBOOKS = {
    REPAIR: "Start one disposable HTTP child process inside its own lab container",
    DISABLE_DEBUG: "Disable the public debug configuration endpoint of the disposable lab service; health and admin authorization remain unchanged",
    REQUIRE_ADMIN_AUTH: "Require the existing private lab bearer token on the disposable service's admin endpoint; health and debug settings remain unchanged",
}
CAUSE_ACTIONS = {
    "demo-service is stopped": REPAIR,
    "demo-service exposes debug configuration": DISABLE_DEBUG,
    "demo-service admin endpoint lacks authentication": REQUIRE_ADMIN_AUTH,
    "demo-service is healthy": None,
}
SECURITY_CASES = {
    "debug_exposure": {
        "path": "/debug/config",
        "status_key": "debug_status",
        "fixed_status": 404,
        "root_cause": "demo-service exposes debug configuration",
        "action": DISABLE_DEBUG,
    },
    "admin_no_auth": {
        "path": "/admin/status",
        "status_key": "admin_status",
        "fixed_status": 401,
        "root_cause": "demo-service admin endpoint lacks authentication",
        "action": REQUIRE_ADMIN_AUTH,
    },
}
SECURE_STATUSES = {"debug_status": 404, "admin_status": 401}
SAFE_CONFIG = {"debug_enabled": False, "admin_auth_required": True}
LAB_CONFIG_PATH = "/tmp/spas-lab-config.json"


def validate_security(value):
    if not isinstance(value, dict) or set(value) != set(SECURE_STATUSES):
        raise ValueError("Missing security observations")
    for name, statuses in (("debug_status", {200, 404}), ("admin_status", {200, 401})):
        if type(value[name]) is not int or value[name] not in statuses:
            raise ValueError("Unsupported security observation")
    return value
