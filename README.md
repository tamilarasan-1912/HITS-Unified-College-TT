# HITS DISC Unified College Timetable Suite (v5)

## Quick Start in VS Code (PowerShell)

```powershell
if (Test-Path .\college-timetable-generator) { cd .\college-timetable-generator }
python -m venv .venv
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python test_timetable.py
python -m uvicorn main:app --reload
```

Open `http://127.0.0.1:8000` in your browser.

## Blank-first workflow

- The application starts with no teaching-period allocations.
- Auto-generation runs only when **Auto-Generate Full College TT** is used.
- Workbook upload and reset/start-new actions do not generate a timetable.
- Export is blocked until a valid generated or manually saved timetable is available.
- Faculty and course master records are persisted in `timetable_master.sqlite3`.

## Management features

- Upload `.xlsx` workbooks directly; semester, workload, lab and faculty data are extracted from recognized sheets while unrelated sheets and columns are ignored.
- Search, add, edit and delete courses and faculty from their management tabs.
- Edit timetable, lab, faculty, course and audit table cells in place; add/delete timetable and lab templates and extend audit tables.
- Save drafts to SQLite and open a saved draft in a separate browser tab.
- Sync master allocations to individual faculty timetables with clash-checked lab editing.
- Export only a timetable that has been explicitly saved as validated.
- Review audit events and import history through `/api/audit` and `/api/import/history`.
- Optionally preview faculty candidates, duplicates, fixed lab sessions and external reservations in Import Review.

## Persistence and backup

Permanent records are stored in `timetable_master.sqlite3`. Preserve this file, `uploads/active_college_workbook.xlsx`,
and the `sample_templates/` workbook together. For backup, copy the SQLite database and active workbook while the
service is stopped.
