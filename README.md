# Truein Sync (ERPNext app)

Hourly scheduled sync of Truein `dailyAttendanceLog` into the custom
**Employee Attendance** doctype's `employee_details` child table.

## What it does each hour
1. Reads **Truein Settings** (Single doctype) for the key + options.
2. Fetches **today's** attendance from Truein (paginated, rate-limit aware — Truein
   allows ~1 successful call/minute and returns HTTP 429 otherwise).
3. Resolves each Truein `emp_id` to an ERPNext Employee — exact ID match, then a
   normalized match (strips spaces/dashes, e.g. `JH-01` = `JH01`). ~90% of your
   roster matches automatically; unmatched (test/admin IDs like `1`, `2`) are logged.
4. Groups each employee's punches (`inOuts[]`) **by project** and upserts **one row
   per (employee, project) per day** into the day's Employee Attendance doc.
   - Same employee, same project, later run → existing row's in/out/hours updated.
   - Same employee checks into a **different project** in the afternoon → a **new row**.

### Why it re-reads the whole day (not a strict `lastUid` cursor)
Truein returns **one record per employee per day** whose `inOuts[]` array grows as
they punch. The afternoon "project B" punch is an *update* to that employee's
existing daily record, not a brand-new record. A strict `lastUid` high-water mark
would skip the already-seen employee and **miss the new project row** — breaking the
exact behaviour you asked for. So each run re-reads the current day and relies on an
idempotent `(employee, project)` upsert: re-running is always safe, and project
changes are captured. `lastUid` is still stored and sent for reference, and you can
switch to strict-incremental later if Truein confirms updates re-surface.

## Install
```bash
# on the bench server
cd ~/frappe-bench
bench get-app truein_sync /path/to/truein_sync     # or a git URL
bench --site yoursite.local install-app truein_sync
bench --site yoursite.local migrate
bench restart
```

## Configure
1. Open **Truein Settings** (search it in the awesomebar).
2. Set **Subscription Key** = your Truein API access key.
3. Confirm **Project Source Field** — which Truein `inOuts` field is your Project
   (`jobCode` / `costCenter` / `attendanceSite`). Values that match an existing ERPNext
   **Project** name are linked; others are left blank (and the row is still created).
4. Leave **Enabled** checked. The `hourly_long` scheduler runs it every hour.

### Run on demand (testing)
```bash
bench --site yoursite.local execute truein_sync.sync.hourly_sync --kwargs "{'force': True}"
```
or from **Truein Settings → ... → Run Now** (calls `run_now`).

Check **Last Run Status** / **Last Run** on the Settings form, and **Error Log** for
unmatched employees or failures.

## Notes / tunables (Truein Settings)
- **Employee Status Filter** — only sync these Employee statuses (default `Active`).
- **Include Absent** — absentees have no punches, so no child row is created regardless;
  enable only if you want them in fetched logs.
- Make sure the bench has scheduler enabled: `bench --site yoursite.local enable-scheduler`.
