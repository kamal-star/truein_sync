app_name = "truein_sync"
app_title = "Truein Sync"
app_publisher = "Designsmith"
app_description = "Hourly sync of Truein attendance into the Employee Attendance doctype."
app_email = "kamal.maharofficial@gmail.com"
app_license = "MIT"

# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------
# Runs once per hour. The job itself checks Truein Settings.enabled and skips
# if disabled, so you can pause syncing from the UI without touching code.
scheduler_events = {
    "hourly_long": [
        "truein_sync.sync.hourly_sync",
    ],
}
