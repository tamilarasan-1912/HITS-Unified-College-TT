from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field, model_validator

STRICT_WEEKLY_ACTIVITY_CAPS: Dict[str, int] = {
    "mentor": 1,
    "library": 1,
    "seminar": 1,
}


def detect_capped_activity_keys(name: str) -> List[str]:
    """Detect all capped institutional keys ('mentor', 'library', 'seminar') in a label like 'LIB/SEM'."""
    low = (name or "").strip().lower()
    found = []
    if "mentor" in low:
        found.append("mentor")
    if "lib" in low:
        found.append("library")
    if "sem" in low and "semester" not in low:
        found.append("seminar")
    return found


class Faculty(BaseModel):
    id: str                         # e.g. CSF129, SHM14, ADM269
    name: str
    home_department: str            # DISC, SHM, SHL, ADM, AUT
    designation: str = ""
    is_common: bool = False
    max_periods_per_day: int = 4
    other_sem_tch: int = 0          # SEM 2 / SEM 8 hours from Workload sheet


class Room(BaseModel):
    id: str
    name: str
    room_type: Literal["CLASSROOM", "LAB"]


class SectionMeta(BaseModel):
    section_key: str                # Unique across semesters: e.g. "SEM 4::AIDS A"
    semester: str                   # "SEM 4" or "SEM 6"
    sem_num: str                    # "4" or "6"
    department: str = "DISC"
    class_year: str = "IV"
    section_label: str              # Display name: "AIDS A", "AIDS B", "AIML", "CYBER"
    strength: str = ""
    class_teacher: str = ""
    with_effect_from: str = "8-12-26"
    room_id: str = ""
    room_name: str = ""
    revision_no: str = "0"
    sheet_name: str = ""
    dept_row: int = 0
    grid_start_row: int = 0
    course_start_row: int = 0
    total_row: int = 0


class Subject(BaseModel):
    id: str                         # Unique: e.g. "SEM_4_AIDS_A__ECS51007"
    semester: str                   # "SEM 4" or "SEM 6"
    section_key: str                # "SEM 4::AIDS A"
    section_label: str              # "AIDS A"
    course_code: str                # e.g. "ECS51007" or "LIB" / "SEM" / "MENTOR" / "LIB/SEM"
    name: str
    department: str = "DISC"
    faculty_id: str = ""
    faculty_name: str = ""
    L: int = 0
    T: int = 0
    P: int = 0
    C: int = 0
    syllabus_tch: int = 0           # L+T+P syllabus TCH column
    required_tch: int = Field(ge=1) # "As Per TT" periods to schedule
    category: Literal["LAB", "COMMON", "CORE", "ELECTIVE", "INSTITUTIONAL"]
    color_hex: Optional[str] = None # Exact Excel legend fill hex e.g. "#CC4125"
    preferred_lab_id: Optional[str] = None
    is_two_hour_block: bool = False # True for Design Project-2 / Design Project-4
    template_row: int = 0           # Row index in original sheet's COURSE AND FACULTY DETAILS
    practical_tch: int = 0
    theory_tch: int = 0
    requires_lab: bool = False
    eligible_lab_ids: List[str] = Field(default_factory=list)
    lab_block_length: int = 2
    lab_review_status: Literal["NOT_REQUIRED", "NEEDS_REVIEW", "CONFIRMED"] = "NOT_REQUIRED"


class FixedLabAllocation(BaseModel):
    lab_id: str
    lab_name: str
    subject_id: str
    course_code: str
    semester: str
    department: str
    section_key: str
    section_label: str
    faculty_id: str
    day: int = Field(ge=0)
    periods: List[int]              # Consecutive e.g. [0, 1], [2, 3], [4, 5]


class ExternalLabBooking(BaseModel):
    lab_id: str
    lab_name: str
    day: int
    periods: List[int]
    label: str                      # e.g. "IT Department", "EAL51005 7 AIML"


class InstitutionalActivityRule(BaseModel):
    name: str
    periods_per_week: int = Field(ge=0)
    allow_combined: bool = False
    combined_activities: List[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def enforce_strict_weekly_caps(self):
        names = [self.name] + list(self.combined_activities)
        for nm in names:
            for k in detect_capped_activity_keys(nm):
                max_allowed = STRICT_WEEKLY_ACTIVITY_CAPS[k]
                if self.periods_per_week > max_allowed:
                    raise ValueError(
                        f"'{self.name}' cannot exceed {max_allowed} period per week per section "
                        f"(requested {self.periods_per_week})."
                    )
        return self


class CollegeInput(BaseModel):
    institution_name: str = "HINDUSTAN INSTITUTE OF TECHNOLOGY AND SCIENCE"
    department_full_name: str = "DEPARTMENT OF INTELLIGENT SYSTEMS AND CYBERSECURITY"
    timetable_title: str = "MASTER TIME TABLE - EVEN SEM 2026 - 2027"
    days: List[str] = Field(default_factory=lambda: ["MON", "TUE", "WED", "THU", "FRI"])
    period_timings: List[str] = Field(
        default_factory=lambda: [
            "8.30-9.25",
            "9.25-10.20",
            "10.40-11.35",
            "11.35-12.30",
            "01.20- 02.15",
            "02.15-3.10",
            "3.10-4.05",
        ]
    )
    break_timing: str = "10.20-10.40"
    lunch_timing: str = "12.30-01.20"
    periods_per_day: int = Field(default=7, ge=1)
    semesters: List[str] = Field(default_factory=lambda: ["SEM 4", "SEM 6"])
    departments: List[str] = Field(default_factory=lambda: ["DISC"])
    sections_by_semester: Dict[str, List[str]] = Field(default_factory=dict)
    section_meta: Dict[str, SectionMeta] = Field(default_factory=dict)
    faculty: List[Faculty] = Field(default_factory=list)
    rooms: List[Room] = Field(default_factory=list)
    subjects: List[Subject] = Field(default_factory=list)
    fixed_labs: List[FixedLabAllocation] = Field(default_factory=list)
    external_lab_bookings: List[ExternalLabBooking] = Field(default_factory=list)
    institutional_activities: List[InstitutionalActivityRule] = Field(default_factory=list)
    signatories_by_semester: Dict[str, List[Dict[str, str]]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def enforce_total_activity_caps(self):
        totals: Dict[str, int] = {k: 0 for k in STRICT_WEEKLY_ACTIVITY_CAPS}
        for rule in self.institutional_activities:
            keys = set()
            for nm in [rule.name] + list(rule.combined_activities):
                keys.update(detect_capped_activity_keys(nm))
            for k in keys:
                totals[k] += rule.periods_per_week
                if totals[k] > STRICT_WEEKLY_ACTIVITY_CAPS[k]:
                    raise ValueError(
                        f"Total weekly '{k.title()}' hours cannot exceed {STRICT_WEEKLY_ACTIVITY_CAPS[k]} per section."
                    )
        return self


class TimetableSlot(BaseModel):
    day: int
    period: int
    semester: str
    department: str
    section_key: str
    section_label: str
    subject_id: str
    course_code: str
    subject_name: str
    faculty_id: Optional[str] = None
    faculty_name: Optional[str] = None
    room_id: Optional[str] = None
    room_name: Optional[str] = None
    allocation_type: Literal["LAB", "COMMON", "CORE", "ELECTIVE", "INSTITUTIONAL"]
    color_hex: Optional[str] = None
    locked: bool = False
    merge_group: Optional[str] = None


class ManualAllocationRequest(BaseModel):
    day: int = Field(ge=0)
    period: int = Field(ge=0)
    section_key: str
    subject_id: str
    faculty_id: Optional[str] = None
    room_id: Optional[str] = None
    is_institutional: bool = False
    institutional_name: Optional[str] = None
    replace_existing: bool = False
    force_unlock: bool = False


class SwapSlotsRequest(BaseModel):
    section_key: str
    day1: int = Field(ge=0)
    period1: int = Field(ge=0)
    day2: int = Field(ge=0)
    period2: int = Field(ge=0)
    force_unlock: bool = False


class ClearSlotRequest(BaseModel):
    day: int = Field(ge=0)
    period: int = Field(ge=0)
    section_key: str
    force_unlock: bool = False


class ClashDetail(BaseModel):
    clash_type: Literal[
        "FACULTY_CLASH",
        "LAB_CLASH",
        "CLASSROOM_CLASH",
        "SECTION_CLASH",
        "FACULTY_DAILY_LIMIT",
        "TCH_EXCEEDED",
        "ACTIVITY_WEEKLY_LIMIT",
        "INVALID_INPUT",
        "LOCKED_SLOT",
    ]
    message: str
    faculty_name: Optional[str] = None
    existing_semester: Optional[str] = None
    existing_department: Optional[str] = None
    existing_section: Optional[str] = None
    existing_subject: Optional[str] = None
    existing_day: Optional[str] = None
    existing_period: Optional[int] = None
    existing_room: Optional[str] = None
