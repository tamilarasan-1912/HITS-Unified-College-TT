import io
import json
import uuid
from typing import Literal
from pathlib import Path
from fastapi import Body, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field
from models import (
    ClearSlotRequest,
    CollegeInput,
    Faculty,
    ManualAllocationRequest,
    Subject,
    SwapSlotsRequest,
    TimetableSlot,
)
from master_store import MasterStore
from solver import CollegeTimetableEngine
from workbook_io import export_exact_styled_workbook, parse_college_workbook

app = FastAPI(
    title="HITS DISC Unified College Timetable Suite (v5)",
    description="Multi-semester (SEM 4 + SEM 6) Timetable Generator with Lab TT, auto-synced DISC IND TT, Workload, Click-to-Edit Clash Detection, and Pixel-Exact Excel Export.",
)

BASE_PATH = Path(__file__).parent
STATIC_INDEX = BASE_PATH / "static" / "index.html"
DEFAULT_XLSX = BASE_PATH / "sample_templates" / "DISC EVEN SEM TT 2026-2027.xlsx"
UPLOAD_DIR = BASE_PATH / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
ACTIVE_XLSX = UPLOAD_DIR / "active_college_workbook.xlsx"

active_workbook_bytes: bytes = ACTIVE_XLSX.read_bytes() if ACTIVE_XLSX.exists() else DEFAULT_XLSX.read_bytes()
active_workbook_name: str = "DISC EVEN SEM TT 2026-2027.xlsx"

initial_cfg, _ = parse_college_workbook(active_workbook_bytes)
initial_cfg.fixed_labs = []
engine = CollegeTimetableEngine(initial_cfg)
master_store = MasterStore(str(BASE_PATH / "timetable_master.sqlite3"))
timetable_is_saved = False
pending_import_fixed_labs: set[str] = set()
import_confirmed = False
draft_engines: dict[str, CollegeTimetableEngine] = {}

for parsed_faculty in initial_cfg.faculty:
    master_store.faculty_upsert(
        parsed_faculty.id,
        parsed_faculty.name,
        parsed_faculty.home_department,
        parsed_faculty.designation,
    )
for parsed_subject in initial_cfg.subjects:
    with master_store._connect() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO courses(course_code,name,department,category,l,t,p,c,required_tch,active)
               VALUES(?,?,?,?,?,?,?,?,?,1)""",
            (
                parsed_subject.course_code, parsed_subject.name, parsed_subject.department,
                parsed_subject.category, parsed_subject.L, parsed_subject.T, parsed_subject.P,
                parsed_subject.C, parsed_subject.required_tch,
            ),
        )
    course_row = master_store.course_get_by_code(parsed_subject.course_code)
    master_store.offering_create({
        "course_id": course_row["id"],
        "semester": parsed_subject.semester,
        "section_key": parsed_subject.section_key,
        "faculty_id": parsed_subject.faculty_id,
        "required_tch": parsed_subject.required_tch,
        "lab_id": parsed_subject.preferred_lab_id or "",
        "practical_tch": parsed_subject.practical_tch,
        "theory_tch": parsed_subject.theory_tch,
        "requires_lab": parsed_subject.requires_lab,
        "eligible_lab_ids": parsed_subject.eligible_lab_ids,
        "preferred_lab_id": parsed_subject.preferred_lab_id or "",
        "lab_block_length": parsed_subject.lab_block_length,
        "lab_review_status": parsed_subject.lab_review_status,
    })
for parsed_room in initial_cfg.rooms:
    master_store.room_upsert(parsed_room.id, parsed_room.name, parsed_room.room_type)
for stored_faculty in master_store.faculty_list():
    if not any(f.id == stored_faculty["id"] for f in engine.data.faculty):
        engine.data.faculty.append(Faculty(
            id=stored_faculty["id"],
            name=stored_faculty["name"],
            home_department=stored_faculty["department"] or "DISC",
            designation=stored_faculty["designation"] or "",
        ))
engine.faculty_map = {f.id: f for f in engine.data.faculty}


def apply_persisted_offerings():
    for offering in master_store.offerings():
        matching_subject = next(
            (
                subject for subject in engine.data.subjects
                if subject.section_key == offering["section_key"]
                and subject.course_code.upper() == offering["course_code"].upper()
            ),
            None,
        )
        if matching_subject is None:
            meta = engine.data.section_meta.get(offering["section_key"])
            if meta:
                subject_id = (
                    f"{offering['semester'].replace(' ', '_')}_"
                    f"{meta.section_label.replace(' ', '_')}__"
                    f"{offering['course_code'].replace(' ', '_')}"
                )
                faculty = next(
                    (f for f in engine.data.faculty if f.id == offering["faculty_id"]),
                    None,
                )
                matching_subject = Subject(
                    id=subject_id,
                    semester=offering["semester"],
                    section_key=offering["section_key"],
                    section_label=meta.section_label,
                    course_code=offering["course_code"],
                    name=offering["name"],
                    department=offering["department"],
                    faculty_id=offering["faculty_id"],
                    faculty_name=faculty.name if faculty else "",
                    L=offering["l"],
                    T=offering["t"],
                    P=offering["p"],
                    C=offering["c"],
                    syllabus_tch=offering["l"] + offering["t"] + offering["p"],
                    required_tch=offering["required_tch"],
                    category=offering["category"],
                    preferred_lab_id=offering["lab_id"] or None,
                )
                engine.data.subjects.append(matching_subject)

        if matching_subject:
            if offering["faculty_id"]:
                matching_subject.faculty_id = offering["faculty_id"]
            matching_subject.required_tch = offering["required_tch"]
            matching_subject.preferred_lab_id = offering["lab_id"] or None
            matching_subject.practical_tch = offering["practical_tch"]
            matching_subject.theory_tch = offering["theory_tch"]
            matching_subject.requires_lab = bool(offering["requires_lab"])
            matching_subject.eligible_lab_ids = (
                [rid for rid in (offering["eligible_lab_ids"] or "").split(",") if rid]
            )
            matching_subject.lab_block_length = offering["lab_block_length"]
            matching_subject.lab_review_status = offering["lab_review_status"]
            if offering["faculty_id"]:
                faculty = next(
                    (f for f in engine.data.faculty if f.id == offering["faculty_id"]),
                    None,
                )
                if faculty:
                    matching_subject.faculty_name = faculty.name
    engine.faculty_map = {f.id: f for f in engine.data.faculty}
    engine.subject_map = {s.id: s for s in engine.data.subjects}


apply_persisted_offerings()


def engine_for_draft(draft_id: str | None) -> CollegeTimetableEngine:
    if not draft_id:
        return engine
    draft_engine = draft_engines.get(draft_id)
    if draft_engine is None:
        raise HTTPException(status_code=404, detail="This draft editing session has expired. Open the saved draft again.")
    return draft_engine


class FacultyCreateRequest(BaseModel):
    id: str = ""
    name: str = Field(min_length=1)
    department: str = ""
    designation: str = ""


class FacultyUpdateRequest(BaseModel):
    name: str | None = None
    department: str | None = None
    designation: str | None = None
    active: bool | None = None
    assigned_subject_ids: list[str] | None = None


class CourseCreateRequest(BaseModel):
    course_code: str = Field(min_length=1)
    name: str = Field(min_length=1)
    department: str = "DISC"
    category: Literal["LAB", "COMMON", "CORE", "ELECTIVE", "INSTITUTIONAL"] = "CORE"
    L: int = Field(default=0, ge=0)
    T: int = Field(default=0, ge=0)
    P: int = Field(default=0, ge=0)
    C: int = Field(default=0, ge=0)
    required_tch: int = Field(default=1, ge=1)


class CourseUpdateRequest(BaseModel):
    course_code: str | None = None
    name: str | None = None
    department: str | None = None
    category: Literal["LAB", "COMMON", "CORE", "ELECTIVE", "INSTITUTIONAL"] | None = None
    L: int | None = Field(default=None, ge=0)
    T: int | None = Field(default=None, ge=0)
    P: int | None = Field(default=None, ge=0)
    C: int | None = Field(default=None, ge=0)
    required_tch: int | None = Field(default=None, ge=1)
    active: bool | None = None


class OfferingRequest(BaseModel):
    course_id: int
    semester: str
    section_key: str
    faculty_id: str = ""
    required_tch: int = Field(default=1, ge=1)
    lab_id: str = ""
    practical_tch: int = Field(default=0, ge=0)
    theory_tch: int = Field(default=0, ge=0)
    requires_lab: bool = False
    eligible_lab_ids: list[str] = Field(default_factory=list)
    preferred_lab_id: str = ""
    lab_block_length: int = Field(default=2, ge=1)
    lab_review_status: Literal["NOT_REQUIRED", "NEEDS_REVIEW", "CONFIRMED"] = "NOT_REQUIRED"


class FacultyReviewRequest(BaseModel):
    status: str = Field(pattern="^(APPROVED|MERGED|REJECTED|PENDING)$")
    employee_code: str = ""
    resolved_name: str = ""


class ImportConfirmRequest(BaseModel):
    filename: str
    approved_fixed_labs: list[str] = Field(default_factory=list)


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    return STATIC_INDEX.read_text(encoding="utf-8")


@app.get("/api/config")
def get_config(draft_id: str | None = Header(default=None, alias="X-Draft-Id")):
    target = engine_for_draft(draft_id)
    return {
        "workbook_name": active_workbook_name,
        "config": target.data.model_dump(),
        "blank": not bool(target.slots),
        "state": target.build_response(),
    }


@app.get("/api/faculty")
def list_faculty(search: str = "", include_inactive: bool = False):
    rows = master_store.faculty_list(include_inactive)
    if search.strip():
        needle = search.strip().lower()
        rows = [r for r in rows if needle in r["id"].lower() or needle in r["name"].lower()]
    return {"faculty": rows}


@app.post("/api/faculty")
def create_faculty(req: FacultyCreateRequest):
    faculty_id = req.id.strip().upper() or f"NEW{abs(hash((req.name, req.department))) % 100000:05d}"
    row = master_store.faculty_upsert(faculty_id, req.name.strip(), req.department.strip(), req.designation.strip())
    existing = next((f for f in engine.data.faculty if f.id == faculty_id), None)
    if existing:
        existing.name = req.name.strip()
        existing.home_department = req.department.strip()
        existing.designation = req.designation.strip()
    else:
        engine.data.faculty.append(Faculty(
            id=faculty_id,
            name=req.name.strip(),
            home_department=req.department.strip(),
            designation=req.designation.strip(),
        ))
    engine.faculty_map = {f.id: f for f in engine.data.faculty}
    return {"faculty": row}


@app.put("/api/faculty/{faculty_id}")
def update_faculty(faculty_id: str, req: FacultyUpdateRequest):
    values = req.model_dump(exclude_unset=True)
    row = master_store.faculty_update(
        faculty_id.upper(),
        {key: value for key, value in values.items() if key != "assigned_subject_ids"},
    )
    if not row:
        raise HTTPException(status_code=404, detail="Faculty member not found.")
    existing = next((f for f in engine.data.faculty if f.id == faculty_id.upper()), None)
    if existing:
        if req.name is not None:
            existing.name = req.name
        if req.department is not None:
            existing.home_department = req.department
        if req.designation is not None:
            existing.designation = req.designation
    if req.active is not False and req.name is not None:
        for subject in engine.data.subjects:
            if subject.faculty_id == faculty_id.upper():
                subject.faculty_name = req.name
        for slot in engine.slots:
            if slot.faculty_id == faculty_id.upper():
                slot.faculty_name = req.name
    if req.active is False and existing:
        engine.data.faculty.remove(existing)
    if req.active is False or req.assigned_subject_ids is not None:
        assigned_ids = set(req.assigned_subject_ids or [])
        for subject in engine.data.subjects:
            should_assign = subject.id in assigned_ids
            if not should_assign and subject.faculty_id != faculty_id.upper():
                continue
            new_faculty_id = faculty_id.upper() if should_assign and req.active is not False else ""
            faculty = next((f for f in engine.data.faculty if f.id == new_faculty_id), None)
            subject.faculty_id = new_faculty_id
            subject.faculty_name = faculty.name if faculty else ""
            course = master_store.course_get_by_code(subject.course_code)
            if course:
                master_store.offering_create({
                    "course_id": course["id"],
                    "semester": subject.semester,
                    "section_key": subject.section_key,
                    "faculty_id": new_faculty_id,
                    "required_tch": subject.required_tch,
                    "lab_id": subject.preferred_lab_id or "",
                    "practical_tch": subject.practical_tch,
                    "theory_tch": subject.theory_tch,
                    "requires_lab": subject.requires_lab,
                    "eligible_lab_ids": subject.eligible_lab_ids,
                    "preferred_lab_id": subject.preferred_lab_id or "",
                    "lab_block_length": subject.lab_block_length,
                    "lab_review_status": subject.lab_review_status,
                })
        if req.active is False:
            for slot in engine.slots:
                if slot.faculty_id == faculty_id.upper():
                    slot.faculty_id = None
                    slot.faculty_name = None
    engine.faculty_map = {f.id: f for f in engine.data.faculty}
    return {"faculty": row}


@app.get("/api/faculty/review")
def list_faculty_review():
    return {"candidates": master_store.faculty_review_list()}


@app.put("/api/faculty/review/{candidate_id}")
def resolve_faculty_review(candidate_id: str, req: FacultyReviewRequest):
    row = master_store.faculty_review_resolve(
        candidate_id,
        req.status,
        req.employee_code,
        req.resolved_name,
    )
    if not row:
        raise HTTPException(status_code=404, detail="Faculty review candidate not found.")
    if req.status == "APPROVED":
        employee_code = req.employee_code.strip().upper()
        name = req.resolved_name.strip()
        if employee_code and name:
            master_store.faculty_upsert(employee_code, name, row["department"])
            master_store.audit(
                "FACULTY_REVIEW_APPROVED",
                f"{candidate_id}:{employee_code}:{name}",
            )
            existing = next(
                (f for f in engine.data.faculty if f.id == employee_code),
                None,
            )
            if existing:
                existing.name = name
                existing.home_department = row["department"]
            else:
                engine.data.faculty.append(Faculty(
                    id=employee_code,
                    name=name,
                    home_department=row["department"],
                ))
            engine.faculty_map = {f.id: f for f in engine.data.faculty}
    return {"candidate": row}


@app.get("/api/courses")
def list_courses(search: str = ""):
    return {"courses": master_store.courses(search)}


@app.get("/api/rooms")
def list_rooms():
    return {"rooms": master_store.rooms()}


@app.post("/api/courses")
def create_course(req: CourseCreateRequest):
    try:
        row = master_store.course_create(req.model_dump())
    except Exception as exc:
        raise HTTPException(status_code=409, detail=f"Course could not be created: {exc}")
    return {"course": row}


@app.put("/api/courses/{course_id}")
def update_course(course_id: int, req: CourseUpdateRequest):
    previous = master_store.course_get(course_id)
    if not previous:
        raise HTTPException(status_code=404, detail="Course not found.")
    row = master_store.course_update(course_id, req.model_dump(exclude_unset=True))
    if not row:
        raise HTTPException(status_code=404, detail="Course not found.")
    old_course_code = previous["course_code"]
    for subject in engine.data.subjects:
        if subject.course_code.upper() != old_course_code.upper():
            continue
        if req.course_code is not None:
            subject.course_code = req.course_code.strip().upper()
        if req.name is not None:
            subject.name = req.name.strip()
        if req.department is not None:
            subject.department = req.department
        if req.category is not None:
            subject.category = req.category
        if req.L is not None:
            subject.L = req.L
        if req.T is not None:
            subject.T = req.T
        if req.P is not None:
            subject.P = req.P
        if req.C is not None:
            subject.C = req.C
        if req.required_tch is not None:
            subject.required_tch = req.required_tch
    master_store.audit("COURSE_UPDATED", json.dumps(row))
    engine.subject_map = {s.id: s for s in engine.data.subjects}
    return {"course": row}


@app.post("/api/generate")
def generate_timetable(draft_id: str | None = Header(default=None, alias="X-Draft-Id")):
    global timetable_is_saved
    target = engine_for_draft(draft_id)
    result = target.generate()
    if not draft_id:
        timetable_is_saved = False
    if result.get("status") == "SUCCESS":
        master_store.audit("GENERATION_COMPLETED", f"{active_workbook_name}: {len(target.slots)} slots")
    else:
        master_store.audit("GENERATION_FAILED", json.dumps(result))
    return result


@app.post("/api/sync-faculty")
def sync_faculty_timetables(draft_id: str | None = Header(default=None, alias="X-Draft-Id")):
    return engine_for_draft(draft_id).build_response()


@app.post("/api/reset-default")
def reset_default(draft_id: str | None = Header(default=None, alias="X-Draft-Id")):
    global active_workbook_bytes, active_workbook_name, engine
    global timetable_is_saved, pending_import_fixed_labs, import_confirmed
    if draft_id:
        target = engine_for_draft(draft_id)
        target.slots = []
        return target.build_response()
    timetable_is_saved = False
    pending_import_fixed_labs = set()
    import_confirmed = False
    active_workbook_bytes = DEFAULT_XLSX.read_bytes()
    active_workbook_name = DEFAULT_XLSX.name
    if ACTIVE_XLSX.exists():
        ACTIVE_XLSX.unlink()
    cfg, _ = parse_college_workbook(active_workbook_bytes)
    cfg.fixed_labs = []
    engine = CollegeTimetableEngine(cfg)
    for parsed_room in engine.data.rooms:
        master_store.room_upsert(parsed_room.id, parsed_room.name, parsed_room.room_type)
    for stored_faculty in master_store.faculty_list():
        if not any(f.id == stored_faculty["id"] for f in engine.data.faculty):
            engine.data.faculty.append(Faculty(
                id=stored_faculty["id"], name=stored_faculty["name"],
                home_department=stored_faculty["department"] or "DISC",
                designation=stored_faculty["designation"] or "",
            ))
    engine.faculty_map = {f.id: f for f in engine.data.faculty}
    apply_persisted_offerings()
    return engine.build_response()


@app.post("/api/import/preview")
async def preview_workbook(file: UploadFile = File(...)):
    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Please upload a valid .xlsx Excel workbook.")
    raw = await file.read()
    try:
        preview_cfg, stats = parse_college_workbook(raw)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Workbook Parse Error: {exc}")
    review = {
        "stats": stats,
        "faculty_candidates": len(preview_cfg.faculty),
        "fixed_lab_sessions": len(preview_cfg.fixed_labs),
        "external_reservations": len(preview_cfg.external_lab_bookings),
    }
    for faculty in preview_cfg.faculty:
        status = "PENDING" if faculty.name.strip() == "" or faculty.name.strip().upper() == faculty.id else "PENDING"
        master_store.faculty_review_upsert(
            faculty.id,
            faculty.name,
            faculty.home_department,
            "Workbook faculty candidates",
            status,
        )
    master_store.record_import_review(file.filename or "uploaded.xlsx", json.dumps(review), False)
    names_to_ids: dict[str, list[str]] = {}
    for faculty in preview_cfg.faculty:
        normalized = " ".join(faculty.name.lower().split())
        if normalized:
            names_to_ids.setdefault(normalized, []).append(faculty.id)
    duplicate_candidates = [
        {"name": name, "candidate_ids": ids}
        for name, ids in names_to_ids.items()
        if len(set(ids)) > 1
    ]
    lab_review = []
    warnings = []
    for subject in preview_cfg.subjects:
        mismatched_tch = (subject.L + subject.T + subject.P) != subject.required_tch
        item = {
            "subject_id": subject.id,
            "course_code": subject.course_code,
            "course_name": subject.name,
            "semester": subject.semester,
            "section_key": subject.section_key,
            "practical_tch": subject.P,
            "suggested_requires_lab": subject.requires_lab,
            "suggested_lab_id": subject.preferred_lab_id or "",
            "lab_review_status": subject.lab_review_status,
            "ltpc_matches_as_per_tt": not mismatched_tch,
        }
        lab_review.append(item)
        if "lab" in subject.name.lower() and subject.P == 0:
            warnings.append(f"{subject.course_code}: title mentions Lab but P is zero.")
        if subject.P > 0 and subject.lab_review_status == "NEEDS_REVIEW":
            warnings.append(f"{subject.course_code}: positive P requires lab requirement confirmation.")
        if mismatched_tch:
            warnings.append(f"{subject.course_code}: L+T+P differs from As Per TT.")
    fixed_ids = {
        f"{lab.subject_id}:{lab.day}:{','.join(str(p) for p in lab.periods)}"
        for lab in preview_cfg.fixed_labs
    }
    room_ids = {room.id for room in preview_cfg.rooms}
    unknown_fixed = [
        lab.model_dump() for lab in preview_cfg.fixed_labs
        if lab.lab_id not in room_ids
    ]
    if unknown_fixed:
        warnings.append("One or more fixed lab sessions reference unknown rooms.")
    return {
        "filename": file.filename,
        "stats": stats,
        "duplicates": duplicate_candidates,
        "lab_review": lab_review,
        "warnings": warnings,
        "fixed_lab_ids": sorted(fixed_ids),
        "faculty_candidates": [
            {
                "id": f.id,
                "name": f.name,
                "department": f.home_department,
                "designation": f.designation,
            }
            for f in preview_cfg.faculty
        ],
        "fixed_labs": [f.model_dump() for f in preview_cfg.fixed_labs],
        "external_reservations": [b.model_dump() for b in preview_cfg.external_lab_bookings],
        "requires_confirmation": True,
    }


@app.post("/api/import/confirm")
def confirm_import(req: ImportConfirmRequest):
    global pending_import_fixed_labs, import_confirmed
    pending_import_fixed_labs = set(req.approved_fixed_labs)
    import_confirmed = True
    master_store.record_import_review(
        req.filename,
        json.dumps({
            "confirmed": True,
            "approved_fixed_labs": sorted(pending_import_fixed_labs),
        }),
        True,
    )
    master_store.audit("IMPORT_CONFIRMED", req.filename)
    return {
        "status": "CONFIRMED",
        "filename": req.filename,
        "approved_fixed_lab_sessions": len(pending_import_fixed_labs),
    }


@app.post("/api/upload/workbook")
async def upload_workbook(
    file: UploadFile = File(...),
    apply_review: bool = Form(False),
    draft_id: str | None = Header(default=None, alias="X-Draft-Id"),
):
    global active_workbook_bytes, active_workbook_name, engine
    global timetable_is_saved, pending_import_fixed_labs, import_confirmed
    timetable_is_saved = False
    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Please upload a valid .xlsx Excel workbook.")
    raw = await file.read()
    try:
        cfg, stats = parse_college_workbook(raw)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Workbook Parse Error: {exc}")
    if apply_review:
        if not import_confirmed:
            raise HTTPException(status_code=409, detail="Confirm the workbook review before applying approved lab sessions.")
        cfg.fixed_labs = [
            lab for lab in cfg.fixed_labs
            if f"{lab.subject_id}:{lab.day}:{','.join(str(p) for p in lab.periods)}"
            in pending_import_fixed_labs
        ]
    else:
        cfg.fixed_labs = list(cfg.fixed_labs)
    import_confirmed = False
    pending_import_fixed_labs = set()

    if draft_id:
        target = CollegeTimetableEngine(cfg)
        for stored_faculty in master_store.faculty_list():
            if not any(f.id == stored_faculty["id"] for f in target.data.faculty):
                target.data.faculty.append(Faculty(
                    id=stored_faculty["id"],
                    name=stored_faculty["name"],
                    home_department=stored_faculty["department"] or "DISC",
                    designation=stored_faculty["designation"] or "",
                ))
        target.faculty_map = {f.id: f for f in target.data.faculty}
        draft_engines[draft_id] = target
        return {
            "status": "UPLOADED",
            "filename": file.filename or "college_timetable.xlsx",
            "stats": stats,
            "blank": True,
            "state": target.build_response(),
        }

    active_workbook_bytes = raw
    active_workbook_name = file.filename or "college_timetable.xlsx"
    ACTIVE_XLSX.write_bytes(raw)

    engine = CollegeTimetableEngine(cfg)
    for parsed_room in engine.data.rooms:
        master_store.room_upsert(parsed_room.id, parsed_room.name, parsed_room.room_type)
    for stored_faculty in master_store.faculty_list():
        if not any(f.id == stored_faculty["id"] for f in engine.data.faculty):
            engine.data.faculty.append(Faculty(
                id=stored_faculty["id"], name=stored_faculty["name"],
                home_department=stored_faculty["department"] or "DISC",
                designation=stored_faculty["designation"] or "",
            ))
    engine.faculty_map = {f.id: f for f in engine.data.faculty}
    apply_persisted_offerings()
    return {
        "status": "UPLOADED",
        "filename": active_workbook_name,
        "stats": stats,
        "blank": True,
        "state": engine.build_response(),
    }


@app.post("/api/manual-allocate")
def manual_allocate(
    req: ManualAllocationRequest,
    draft_id: str | None = Header(default=None, alias="X-Draft-Id"),
):
    global timetable_is_saved
    target = engine_for_draft(draft_id)
    ok, clash = target.manual_allocate(req)
    if not ok and clash:
        raise HTTPException(status_code=409, detail=clash.model_dump())
    if not draft_id:
        timetable_is_saved = False
    master_store.audit("MANUAL_ALLOCATION", json.dumps(req.model_dump()))
    return target.build_response()


@app.post("/api/swap-slots")
def swap_slots(
    req: SwapSlotsRequest,
    draft_id: str | None = Header(default=None, alias="X-Draft-Id"),
):
    global timetable_is_saved
    target = engine_for_draft(draft_id)
    ok, clash = target.swap_slots(req)
    if not ok and clash:
        raise HTTPException(status_code=409, detail=clash.model_dump())
    if ok:
        if not draft_id:
            timetable_is_saved = False
        master_store.audit("SLOTS_SWAPPED", json.dumps(req.model_dump()))
    return target.build_response()


@app.post("/api/clear-slot")
def clear_slot(
    req: ClearSlotRequest,
    draft_id: str | None = Header(default=None, alias="X-Draft-Id"),
):
    global timetable_is_saved
    target = engine_for_draft(draft_id)
    ok, clash = target.clear_slot(req)
    if not ok and clash:
        raise HTTPException(status_code=409, detail=clash.model_dump())
    if ok:
        if not draft_id:
            timetable_is_saved = False
        master_store.audit("SLOT_CLEARED", json.dumps(req.model_dump()))
    return target.build_response()


@app.post("/api/save-draft")
def save_draft(
    payload: dict = Body(default={}),
    draft_id: str | None = Header(default=None, alias="X-Draft-Id"),
):
    global timetable_is_saved
    target = engine_for_draft(draft_id)
    state = target.build_response()
    state["ui_state"] = payload
    state["draft_config"] = target.data.model_dump()
    state_json = json.dumps(state)
    master_store.save_draft(active_workbook_name, state_json)
    master_store.save_validated_timetable(active_workbook_name, state_json)
    if not draft_id:
        timetable_is_saved = True
    master_store.audit("DRAFT_SAVED", f"{active_workbook_name}: {len(target.slots)} slots")
    return {"status": "SAVED", "workbook_name": active_workbook_name, "slots": len(target.slots)}


@app.get("/api/drafts")
def get_draft():
    draft = master_store.load_draft()
    if not draft:
        return {"draft": None}
    state = json.loads(draft["state_json"])
    draft_config = CollegeInput.model_validate(
        state.get("draft_config", engine.data.model_dump())
    )
    draft_engine = CollegeTimetableEngine(draft_config)
    draft_engine.slots = [
        TimetableSlot.model_validate(slot) for slot in state.get("slots", [])
    ]
    draft_id = uuid.uuid4().hex
    draft_engines[draft_id] = draft_engine
    return {
        "draft": draft,
        "state": state,
        "config": draft_config.model_dump(),
        "draft_id": draft_id,
    }


@app.post("/api/drafts/load")
def load_draft():
    draft = master_store.load_draft()
    if not draft:
        raise HTTPException(status_code=404, detail="No saved draft found.")
    state = json.loads(draft["state_json"])
    master_store.audit("DRAFT_OPENED", draft["workbook_name"])
    return state


@app.post("/api/offerings")
def create_offering(req: OfferingRequest):
    course = master_store.course_get(req.course_id)
    if not course:
        raise HTTPException(status_code=404, detail="Course not found.")
    if req.faculty_id:
        faculty = master_store.faculty_get(req.faculty_id)
        if not faculty or not faculty["active"]:
            raise HTTPException(status_code=422, detail="Faculty assignment is invalid or inactive.")
    if req.section_key not in engine.data.section_meta:
        raise HTTPException(status_code=422, detail="Unknown semester/section offering.")
    row = master_store.offering_create(req.model_dump())
    master_store.audit("OFFERING_SAVED", json.dumps(row))
    matching_subject = next(
        (
            subject for subject in engine.data.subjects
            if subject.section_key == req.section_key
            and subject.course_code.upper() == course["course_code"].upper()
        ),
        None,
    )
    meta = engine.data.section_meta.get(req.section_key)
    if matching_subject is None and meta:
        faculty = next(
            (f for f in engine.data.faculty if f.id == req.faculty_id),
            None,
        )
        matching_subject = Subject(
            id=f"{req.semester.replace(' ', '_')}_{meta.section_label.replace(' ', '_')}__{course['course_code'].replace(' ', '_')}",
            semester=req.semester,
            section_key=req.section_key,
            section_label=meta.section_label,
            course_code=course["course_code"],
            name=course["name"],
            department=course["department"],
            faculty_id=req.faculty_id,
            faculty_name=faculty.name if faculty else "",
            L=course["l"],
            T=course["t"],
            P=course["p"],
            C=course["c"],
            syllabus_tch=course["l"] + course["t"] + course["p"],
            required_tch=req.required_tch,
            category=course["category"],
            preferred_lab_id=req.lab_id or None,
            practical_tch=req.practical_tch,
            theory_tch=req.theory_tch,
            requires_lab=req.requires_lab,
            eligible_lab_ids=req.eligible_lab_ids,
            lab_block_length=req.lab_block_length,
            lab_review_status=req.lab_review_status,
        )
        engine.data.subjects.append(matching_subject)
    elif matching_subject:
        matching_subject.faculty_id = req.faculty_id
        matching_subject.required_tch = req.required_tch
        matching_subject.preferred_lab_id = req.lab_id or None
        matching_subject.practical_tch = req.practical_tch
        matching_subject.theory_tch = req.theory_tch
        matching_subject.requires_lab = req.requires_lab
        matching_subject.eligible_lab_ids = req.eligible_lab_ids
        matching_subject.lab_block_length = req.lab_block_length
        matching_subject.lab_review_status = req.lab_review_status
        faculty = next(
            (f for f in engine.data.faculty if f.id == req.faculty_id),
            None,
        )
        if faculty:
            matching_subject.faculty_name = faculty.name
    engine.faculty_map = {f.id: f for f in engine.data.faculty}
    engine.subject_map = {s.id: s for s in engine.data.subjects}
    return {"offering": row}


@app.get("/api/offerings")
def list_offerings():
    return {"offerings": master_store.offerings()}


@app.delete("/api/offerings")
def deactivate_offering(course_id: int, semester: str, section_key: str):
    removed = master_store.offering_deactivate(course_id, semester, section_key)
    if not removed:
        raise HTTPException(status_code=404, detail="Offering not found.")
    for subject in engine.data.subjects:
        if subject.section_key == section_key:
            course = master_store.course_get(course_id)
            if course and subject.course_code == course["course_code"]:
                subject.faculty_id = ""
                subject.faculty_name = ""
                subject.preferred_lab_id = None
    engine.subject_map = {s.id: s for s in engine.data.subjects}
    master_store.audit("OFFERING_ARCHIVED", f"{course_id}:{semester}:{section_key}")
    return {"status": "ARCHIVED"}


@app.get("/api/audit")
def list_audit():
    with master_store._connect() as conn:
        rows = conn.execute("SELECT * FROM audit_events ORDER BY id DESC LIMIT 200").fetchall()
    return {"audit": [dict(r) for r in rows]}


@app.get("/api/import/history")
def import_history():
    with master_store._connect() as conn:
        rows = conn.execute("SELECT * FROM import_history ORDER BY id DESC LIMIT 200").fetchall()
    return {"history": [dict(r) for r in rows]}


@app.get("/api/export/exact-excel")
def export_exact_excel():
    if not engine.slots or not timetable_is_saved:
        raise HTTPException(
            status_code=400,
            detail="No saved timetable is available. Save Draft/Save Timetable before export.",
        )

    out_bytes = export_exact_styled_workbook(
        template_xlsx_bytes=active_workbook_bytes,
        config=engine.data,
        slots=engine.slots,
        tch_report=engine.get_tch_report(),
        drop_draft_copies=True,
    )
    stem = active_workbook_name.rsplit(".", 1)[0]
    out_name = f"{stem} (Generated Exact Format).xlsx"
    return StreamingResponse(
        io.BytesIO(out_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{out_name}"'},
    )
