"""Identifiers shared by the isolated runbook and its durable journal."""

SERVICE = "demo-service"
STOPPED = "demo-service is stopped"
HEALTHY = "demo-service is healthy"
MAINTENANCE_HOLD = "demo-service is paused for maintenance"
STOPPED_LOG = "Simulated service stopped"
HOLD_LOG = "Simulated operator maintenance hold active"
ROOT_CAUSES = {"ordinary_stop": STOPPED, "healthy": HEALTHY, "maintenance_hold": MAINTENANCE_HOLD}
RUNBOOK = "demo-service-v1"
REPAIR = ("spas-demo", "repair", SERVICE)
TITLE = "Demo service unavailable"
DESCRIPTION = "Controlled simulated outage"
