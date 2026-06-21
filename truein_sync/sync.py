# Copyright (c) 2026, Designsmith and contributors
# For license information, please see license.txt
"""
Truein -> ERPNext "Employee Attendance" sync.

Runs hourly (see hooks.py). Each run:
  1. Reads Truein Settings (key, options, sync state).
  2. Fetches the current day's dailyAttendanceLog from Truein (paginated,
     rate-limit aware).
  3. Resolves each Truein emp_id to an ERPNext Employee (exact ID, then
     normalized).
  4. Groups every employee's punches (inOuts[]) by project and upserts one
     row per (employee, project) into the day's Employee Attendance doc's
     `employee_details` child table.

Why we re-read the whole day instead of trusting lastUid as a high-water
mark: Truein returns ONE record per employee per day whose `inOuts[]` array
grows as they punch. An employee who works project A in the morning and
project B in the afternoon only shows the project-B punch as an *update* to
their existing daily record. A strict lastUid cursor would skip that already
seen employee and miss the new project row. Re-reading the day + idempotent
(employee, project) upsert makes both re-runs safe and the project-change
case correct. lastUid is still stored/sent for reference and can be switched
to strict-incremental from Settings if Truein confirms updates re-surface.
"""

import time

import frappe
import requests
from frappe.utils import cint, flt, get_datetime, now_datetime, nowdate

TRUEIN_PATH = "/apis/ext/attendance/v1.0/dailyAttendanceLog"
CHILD_TABLE = "Employee Details"
PARENT_DOCTYPE = "Employee Attendance"

REQUEST_TIMEOUT = 60
MAX_RETRIES = 5
RATE_LIMIT_SLEEP = 65   # Truein allows ~1 successful request / minute
PAGE_SLEEP = 65         # paginated pages are separate requests


# --------------------------------------------------------------------------- #
# Entry point (called by the scheduler)
# --------------------------------------------------------------------------- #
def hourly_sync(force=False):
    settings = frappe.get_single("Truein Settings")
    if not settings.enabled and not force:
        return "disabled"

    key = settings.get_password("subscription_key")
    if not key:
        frappe.log_error("Truein Settings has no Subscription Key", "Truein Sync")
        return "no key"

    date = nowdate()
    base_url = (settings.base_url or "https://api.truein.com").rstrip("/")

    try:
        records, final_uid = _fetch_day(base_url, key, date,
                                         include_absent=cint(settings.include_absent))
        result = _apply(settings, records, date)
        result_uid = final_uid
        status = "OK"
    except Exception as e:  # noqa: BLE001
        frappe.log_error(frappe.get_traceback(), "Truein Sync failed")
        settings.db_set("last_run", now_datetime(), update_modified=False)
        settings.db_set("last_status", f"ERROR: {str(e)[:130]}", update_modified=False)
        frappe.db.commit()
        raise

    # Persist sync state (read-only fields, no full save needed).
    settings.db_set("last_sync_date", date, update_modified=False)
    settings.db_set("last_uid", str(result_uid), update_modified=False)
    settings.db_set("last_parent", result.get("parent"), update_modified=False)
    settings.db_set("last_run", now_datetime(), update_modified=False)
    settings.db_set("last_status",
                    f"{status}: fetched={result['fetched']} rows_upserted={result['upserted']} "
                    f"new={result['created']} updated={result['updated']} "
                    f"unmatched={result['unmatched']}",
                    update_modified=False)
    frappe.db.commit()
    return settings.last_status


# --------------------------------------------------------------------------- #
# Truein fetch
# --------------------------------------------------------------------------- #
def _fetch_day(base_url, key, date, include_absent=0):
    """Return (all_records, final_lastUid) for `date`, following pagination."""
    headers = {"Subscription-key": key, "Content-Type": "application/json"}
    url = base_url + TRUEIN_PATH
    records, last_uid, page = [], "0", 0

    while True:
        params = {"date": date, "lastUid": last_uid, "include_absent": str(include_absent)}
        data = _get(url, headers, params)
        rows = data.get("data") or []
        records.extend(rows)
        page += 1

        more = str(data.get("moreRows", "0")).lower()
        new_uid = str(data.get("lastUid", "0"))
        if more not in ("1", "true") or not rows or new_uid == last_uid:
            last_uid = new_uid
            break
        last_uid = new_uid
        time.sleep(PAGE_SLEEP)

    return records, last_uid


def _get(url, headers, params):
    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = requests.get(url, headers=headers, params=params, timeout=REQUEST_TIMEOUT)
            if r.status_code == 429:
                last_err = f"HTTP 429: {r.text[:150]}"
                time.sleep(RATE_LIMIT_SLEEP)
                continue
            if r.status_code == 200:
                j = r.json()
                if str(j.get("response", "Success")).lower() == "fail":
                    raise RuntimeError(f"Truein error {j.get('code')}: {j.get('message')}")
                return j
            last_err = f"HTTP {r.status_code}: {r.text[:200]}"
        except requests.RequestException as e:
            last_err = str(e)
        time.sleep(min(attempt * 5, RATE_LIMIT_SLEEP))
    raise RuntimeError(f"Truein request failed after {MAX_RETRIES} attempts: {last_err}")


# --------------------------------------------------------------------------- #
# Employee resolution
# --------------------------------------------------------------------------- #
def _norm(v):
    return str(v).replace(" ", "").replace("-", "").upper()


def _build_employee_index(status_filter, normalize):
    filters = {}
    sf = (status_filter or "").strip()
    if sf:
        filters = {"status": ["in", [s.strip() for s in sf.split(",") if s.strip()]]}
    emps = frappe.get_all("Employee", filters=filters,
                          fields=["name", "employee_name", "designation",
                                  "attendance_device_id", "company"])
    exact, norm = {}, {}
    for e in emps:
        exact[str(e.name).strip()] = e
        norm.setdefault(_norm(e.name), e)
        if e.attendance_device_id:
            exact.setdefault(str(e.attendance_device_id).strip(), e)
    return exact, (norm if normalize else {})


def _resolve(emp_id, exact, norm):
    if not emp_id:
        return None
    key = str(emp_id).strip()
    return exact.get(key) or norm.get(_norm(key))


# --------------------------------------------------------------------------- #
# Time helpers
# --------------------------------------------------------------------------- #
def _dt(val):
    val = (val or "").strip()
    if not val or val.startswith("0000-00-00"):
        return None
    try:
        return get_datetime(val)
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# Apply to Employee Attendance child table
# --------------------------------------------------------------------------- #
def _apply(settings, records, date):
    exact, norm = _build_employee_index(settings.employee_status_filter,
                                        cint(settings.normalize_match))
    project_field = settings.project_source_field or "jobCode"
    project_names = set(frappe.get_all("Project", pluck="name"))

    doc = _get_or_create_parent(settings, date)

    # Index existing child rows by (employee, project) so re-runs update.
    existing = {}
    for row in doc.employee_details:
        existing[(row.employee, row.project or "")] = row

    fetched = len(records)
    created = updated = unmatched = 0
    seen_keys = set()

    for rec in records:
        emp_id = rec.get("emp_id")
        emp = _resolve(emp_id, exact, norm)
        if not emp:
            unmatched += 1
            continue

        for proj_val, seg in _group_by_project(rec, project_field).items():
            project = proj_val if proj_val in project_names else None
            key = (emp.name, project or "")
            seen_keys.add(key)

            values = {
                "employee": emp.name,
                "employee_name": emp.employee_name,
                "designation": emp.designation,
                "project": project,
                "in_time": seg["in_time"],
                "out_time": seg["out_time"],
                "total_hours": seg["total_hours"],
            }
            if key in existing:
                row = existing[key]
                if _changed(row, values):
                    row.update(values)
                    updated += 1
            else:
                row = doc.append("employee_details", values)
                existing[key] = row
                created += 1

    if created or updated:
        doc.flags.ignore_validate_update_after_submit = True
        doc.save(ignore_permissions=True)

    return {
        "parent": doc.name,
        "fetched": fetched,
        "upserted": created + updated,
        "created": created,
        "updated": updated,
        "unmatched": unmatched,
    }


def _group_by_project(rec, project_field):
    """Collapse an employee's inOuts[] into {project_value: segment}."""
    groups = {}
    for io in (rec.get("inOuts") or []):
        proj = (io.get(project_field) or "").strip()
        in_t = _dt(io.get("inTime"))
        out_t = _dt(io.get("outTime"))
        if in_t is None and out_t is None:
            continue
        g = groups.setdefault(proj, {"in_time": None, "out_time": None, "minutes": 0.0})
        if in_t and (g["in_time"] is None or in_t < g["in_time"]):
            g["in_time"] = in_t
        if out_t and (g["out_time"] is None or out_t > g["out_time"]):
            g["out_time"] = out_t
        ts = io.get("timeSpent")
        try:
            g["minutes"] += float(ts) if ts else 0.0
        except (TypeError, ValueError):
            pass

    out = {}
    for proj, g in groups.items():
        hours = round(g["minutes"] / 60.0, 2) if g["minutes"] else _span_hours(g["in_time"], g["out_time"])
        out[proj] = {"in_time": g["in_time"], "out_time": g["out_time"], "total_hours": hours}
    return out


def _span_hours(in_t, out_t):
    if in_t and out_t and out_t > in_t:
        return round((out_t - in_t).total_seconds() / 3600.0, 2)
    return 0.0


def _changed(row, values):
    for f, v in values.items():
        if f == "total_hours":
            if flt(row.get(f)) != flt(v):
                return True
        elif (row.get(f) or None) != (v or None):
            return True
    return False


def _get_or_create_parent(settings, date):
    """One Employee Attendance doc per day; reuse today's, create on rollover."""
    if str(settings.last_sync_date) == str(date) and settings.last_parent \
            and frappe.db.exists(PARENT_DOCTYPE, settings.last_parent):
        return frappe.get_doc(PARENT_DOCTYPE, settings.last_parent)

    doc = frappe.new_doc(PARENT_DOCTYPE)
    doc.date = date
    doc.insert(ignore_permissions=True)
    return doc
