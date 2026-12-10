import copy
import io
import re
from collections import defaultdict
from typing import Dict, List, Optional, Tuple
import openpyxl
from openpyxl.cell.cell import MergedCell
from openpyxl.styles import Alignment, PatternFill
from models import (
    CollegeInput,
    ExternalLabBooking,
    Faculty,
    FixedLabAllocation,
    InstitutionalActivityRule,
    Room,
    SectionMeta,
    Subject,
    TimetableSlot,
    detect_capped_activity_keys,
)

DAY_NAME_TO_IDX = {
    "MON": 0, "MONDAY": 0,
    "TUE": 1, "TUES": 1, "TUESDAY": 1,
    "WED": 2, "WEDNESDAY": 2,
    "THU": 3, "THUR": 3, "THURS": 3, "THURSDAY": 3,
    "FRI": 4, "FRIDAY": 4,
}

# 1-indexed Excel columns for the HITS DISC grid:
# B=2(P1), C=3(P2), D=4(BREAK), E=5(P3), F=6(P4), G=7(LUNCH), H=8(P5), I=9(P6), J=10(P7)
PERIOD_TO_EXCEL_COL = {0: 2, 1: 3, 2: 5, 3: 6, 4: 8, 5: 9, 6: 10}
EXCEL_COL_TO_LAB_PERIODS = {
    2: [0, 1],
    3: [1],
    5: [2, 3],
    6: [3],
    8: [4, 5],
    9: [5, 6],
    10: [6],
}


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text.strip()).strip("_").upper() or "ID"


def _int_val(val, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(float(str(val).strip()))
    except Exception:
        return default


def _get_fill_hex(cell) -> Optional[str]:
    fl = cell.fill
    if fl and fl.fill_type == "solid" and fl.fgColor and fl.fgColor.type == "rgb":
        rgb = str(fl.fgColor.rgb)
        if len(rgb) >= 6 and rgb[-6:].upper() not in ("000000", "FFFFFF"):
            return "#" + rgb[-6:].upper()
    return None


def normalize_section_label(raw: str) -> str:
    s = raw.upper()
    s = re.sub(r"\bDISC\b", "", s)
    s = s.replace("&", "").replace("-", " ").strip()
    s = re.sub(r"^[46]\s*", "", s).strip()
    s = re.sub(r"\s+", " ", s)
    if s in ("AIDSA", "AIDS A", "AI DS A"):
        return "AIDS A"
    if s in ("AIDSB", "AIDS B", "AI DS B"):
        return "AIDS B"
    if "AIML" in s:
        return "AIML"
    if "CYBER" in s:
        return "CYBER"
    return s


def _lab_name_matches_course_title(lab_name: str, course_title: str) -> bool:
    ln = lab_name.lower()
    ct = course_title.lower()
    if "millenium-i" in ln and "millenium-ii" not in ln:
        return ("millenium lab-i" in ct or "mil 1" in ct or "mil-1" in ct) and "ii" not in ct and "2" not in ct
    if "millenium-ii" in ln:
        return "millenium lab ii" in ct or "millenium ii" in ct or "mil - 2" in ct or "mil -2" in ct or "mil-2" in ct
    if "ibm" in ln:
        return "ibm" in ct
    if "boss" in ln:
        return "boss" in ct or "mool" in ct
    if "data science" in ln:
        return "data science" in ct
    if "huffman" in ln:
        return "huffman" in ct
    return False


def classify_subject(course_code: str, course_name: str, faculty_code: str, practical_tch: int = 0) -> str:
    code_up = (course_code or "").strip().upper()
    name_up = (course_name or "").strip().upper()
    fcode_up = (faculty_code or "").strip().upper()

    if detect_capped_activity_keys(name_up) or name_up in ("LIB", "SEM", "MENTOR", "LIB/SEM"):
        return "INSTITUTIONAL"
    if "*" in code_up or name_up == "NE":
        return "ELECTIVE"
    if practical_tch > 0 and "lab" in name_up:
        return "LAB"
    if fcode_up and not (fcode_up.startswith("CSF") or fcode_up.startswith("CST")):
        return "COMMON"
    return "CORE"


def _canon_name_tokens(name: str) -> set:
    cleaned = re.sub(r"^(?:dr|mr|ms|mrs|prof)\.?\s*", "", (name or "").strip(), flags=re.IGNORECASE)
    tokens = [t for t in re.split(r"[^A-Za-z]+", cleaned.upper()) if len(t) >= 2]
    return set(tokens)


def _match_faculty_by_ind_header(header_text: str, faculty_list: List[Faculty]) -> Optional[Faculty]:
    h_tokens = _canon_name_tokens(header_text)
    if not h_tokens:
        return None
    best_fac = None
    best_score = 0
    for fac in faculty_list:
        f_tokens = _canon_name_tokens(fac.name)
        if not f_tokens:
            continue
        score = 0
        for ht in h_tokens:
            for ft in f_tokens:
                if ht == ft:
                    score += 3
                elif len(ht) >= 4 and len(ft) >= 4 and (ht[:4] == ft[:4]):
                    score += 2
        if score > best_score:
            best_score = score
            best_fac = fac
    return best_fac if best_score >= 2 else None


def parse_college_workbook(xlsx_bytes: bytes) -> Tuple[CollegeInput, Dict]:
    wb_v = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    wb_f = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)

    sem_sheets = [
        name for name in wb_v.sheetnames
        if re.match(r"^SEM\s*\d+$", name.strip(), re.IGNORECASE)
    ]
    if not sem_sheets:
        raise ValueError("No semester timetable sheets (e.g. 'SEM 4', 'SEM 6') found in the uploaded workbook.")

    inst_name = "HINDUSTAN INSTITUTE OF TECHNOLOGY AND SCIENCE"
    dept_full = "DEPARTMENT OF INTELLIGENT SYSTEMS AND CYBERSECURITY"
    tt_title = "MASTER TIME TABLE - EVEN SEM 2026 - 2027"

    first_ws = wb_v[sem_sheets[0]]
    if first_ws.cell(1, 1).value:
        inst_name = str(first_ws.cell(1, 1).value).strip()
    if first_ws.cell(2, 1).value:
        dept_full = str(first_ws.cell(2, 1).value).strip()
    if first_ws.cell(3, 1).value:
        tt_title = str(first_ws.cell(3, 1).value).strip()

    fac_map: Dict[str, Faculty] = {}
    room_map: Dict[str, Room] = {}
    subjects: List[Subject] = []
    sections_by_sem: Dict[str, List[str]] = {}
    section_meta: Dict[str, SectionMeta] = {}
    signatories_by_sem: Dict[str, List[Dict[str, str]]] = {}

    for sh_name in sem_sheets:
        ws_v = wb_v[sh_name]
        ws_f = wb_f[sh_name]
        sem_num = re.sub(r"[^0-9]", "", sh_name) or "4"
        sections_by_sem[sh_name] = []

        for r in range(1, ws_v.max_row + 1):
            if str(ws_v.cell(r, 1).value or "").strip().upper() != "DEPARTMENT":
                continue

            dept_code = str(ws_v.cell(r, 2).value or "DISC").strip().upper()
            cls_year = str(ws_v.cell(r, 4).value or ("IV" if sem_num == "4" else "VI")).strip()
            sec_label = normalize_section_label(str(ws_v.cell(r, 8).value or "").strip())
            sec_key = f"{sh_name}::{sec_label}"
            strength_raw = ws_v.cell(r, 10).value
            strength = str(int(strength_raw)) if isinstance(strength_raw, (int, float)) else str(strength_raw or "").strip()

            class_teacher = str(ws_v.cell(r + 1, 3).value or "").strip()
            wef = str(ws_v.cell(r + 1, 7).value or "8-12-26").strip()
            room_no = str(ws_v.cell(r + 1, 10).value or "").strip()
            rev_raw = ws_v.cell(r + 1, 13).value
            rev_no = str(int(rev_raw)) if isinstance(rev_raw, (int, float)) else str(rev_raw or "0").strip()

            room_id = f"CR_{_slug(room_no)}" if room_no else f"CR_{_slug(sec_key)}"
            if room_id not in room_map:
                room_map[room_id] = Room(id=room_id, name=room_no or f"Room {sec_label}", room_type="CLASSROOM")

            grid_start = r + 5
            for gr in range(r + 3, min(r + 8, ws_v.max_row + 1)):
                if str(ws_v.cell(gr, 1).value or "").strip().upper() == "MON":
                    grid_start = gr
                    break

            course_hdr = None
            total_row = None
            for cr in range(grid_start + 5, min(grid_start + 26, ws_v.max_row + 1)):
                c1 = str(ws_v.cell(cr, 1).value or "").strip().upper()
                if c1 == "S. NO":
                    course_hdr = cr
                    continue
                if course_hdr is not None:
                    has_total_lbl = any(str(ws_v.cell(cr, cc).value or "").strip().upper() == "TOTAL" for cc in (1, 2, 6, 7))
                    f_l = str(ws_f.cell(cr, 12).value or "")
                    f_m = str(ws_f.cell(cr, 13).value or "")
                    has_sum = f_l.startswith("=SUM") or f_m.startswith("=SUM")
                    sno_v = ws_v.cell(cr, 1).value
                    name_v = str(ws_v.cell(cr, 3).value or "").strip()
                    if has_total_lbl or has_sum or (sno_v is None and not name_v):
                        total_row = cr
                        break

            if sh_name not in signatories_by_sem and total_row:
                for sr in range(total_row + 1, min(total_row + 5, ws_v.max_row + 1)):
                    role_cells = []
                    for c_i in range(1, 14):
                        rv = str(ws_v.cell(sr, c_i).value or "").strip()
                        if rv:
                            nv = str(ws_v.cell(sr + 1, c_i).value or "").strip()
                            role_cells.append({"role": rv, "name": nv})
                    if len(role_cells) >= 3:
                        signatories_by_sem[sh_name] = role_cells
                        break

            sections_by_sem[sh_name].append(sec_key)
            section_meta[sec_key] = SectionMeta(
                section_key=sec_key,
                semester=sh_name,
                sem_num=sem_num,
                department=dept_code,
                class_year=cls_year,
                section_label=sec_label,
                strength=strength,
                class_teacher=class_teacher,
                with_effect_from=wef,
                room_id=room_id,
                room_name=room_no or room_id,
                revision_no=rev_no,
                sheet_name=sh_name,
                dept_row=r,
                grid_start_row=grid_start,
                course_start_row=(course_hdr + 1) if course_hdr else 0,
                total_row=total_row or 0,
            )

            if course_hdr and total_row:
                for cr in range(course_hdr + 1, total_row):
                    raw_code = str(ws_v.cell(cr, 2).value or "").strip().upper()
                    raw_name = str(ws_v.cell(cr, 3).value or "").strip()
                    if not raw_code and not raw_name:
                        continue

                    fcode = str(ws_v.cell(cr, 6).value or "").strip().upper()
                    fname = str(ws_v.cell(cr, 7).value or "").strip()
                    if "TRAINING COURSE" in fcode or "CONCERN" in fcode:
                        fcode = ""

                    L = _int_val(ws_v.cell(cr, 8).value, 0)
                    T = _int_val(ws_v.cell(cr, 9).value, 0)
                    P = _int_val(ws_v.cell(cr, 10).value, 0)
                    C = _int_val(ws_v.cell(cr, 11).value, 0)
                    syl_tch = _int_val(ws_v.cell(cr, 12).value, L + T + P)
                    as_per_tt = _int_val(ws_v.cell(cr, 13).value, syl_tch)
                    sched_tch = as_per_tt if as_per_tt > 0 else max(1, syl_tch)

                    cat = classify_subject(raw_code, raw_name, fcode, P)
                    color_hex = _get_fill_hex(ws_f.cell(cr, 2)) or _get_fill_hex(ws_f.cell(cr, 3))

                    fac_id = ""
                    if cat != "ELECTIVE" and fcode:
                        fac_id = fcode
                        home_dept = "DISC" if (fcode.startswith("CSF") or fcode.startswith("CST")) else (re.sub(r"\d+$", "", fcode) or "COMMON")
                        if fac_id not in fac_map:
                            fac_map[fac_id] = Faculty(
                                id=fac_id,
                                name=fname or fac_id,
                                home_department=home_dept,
                                is_common=(cat == "COMMON"),
                                max_periods_per_day=4,
                            )
                        else:
                            if fname:
                                fac_map[fac_id].name = fname
                            if cat == "COMMON":
                                fac_map[fac_id].is_common = True

                    is_project_block = ("design project" in raw_name.lower() and sched_tch == 2)
                    sid = f"{_slug(sh_name)}_{_slug(sec_label)}__{_slug(raw_code or raw_name)}"
                    subjects.append(
                        Subject(
                            id=sid,
                            semester=sh_name,
                            section_key=sec_key,
                            section_label=sec_label,
                            course_code=raw_code or raw_name.upper(),
                            name=raw_name or raw_code,
                            department=dept_code,
                            faculty_id=fac_id,
                            faculty_name=fname or ("CONCERNED FACULTY" if cat == "ELECTIVE" else ""),
                            L=L, T=T, P=P, C=C,
                            syllabus_tch=syl_tch,
                            required_tch=sched_tch,
                            category=cat,
                            color_hex=color_hex,
                            is_two_hour_block=is_project_block,
                            template_row=cr,
                            practical_tch=P,
                            theory_tch=max(0, sched_tch - P),
                            requires_lab=(P > 0 and "lab" in raw_name.lower()),
                            eligible_lab_ids=[],
                            lab_block_length=2 if P >= 2 else 1,
                            lab_review_status="CONFIRMED" if ("lab" in raw_name.lower() and P > 0) else ("NEEDS_REVIEW" if P > 0 else "NOT_REQUIRED"),
                        )
                    )

    if "Workload" in wb_v.sheetnames:
        ws_w = wb_v["Workload"]
        cur_emp = ""
        cur_name = ""
        cur_desig = ""
        other_hrs = defaultdict(int)
        for r in range(4, ws_w.max_row + 1):
            c1 = str(ws_w.cell(r, 1).value or "").strip()
            c2 = str(ws_w.cell(r, 2).value or "").strip().upper()
            if c1.isdigit() and c2:
                cur_emp = c2
                cur_name = str(ws_w.cell(r, 3).value or "").strip()
                cur_desig = str(ws_w.cell(r, 4).value or "").strip()
                if cur_emp not in fac_map:
                    fac_map[cur_emp] = Faculty(
                        id=cur_emp, name=cur_name, home_department="DISC",
                        designation=cur_desig, is_common=False, max_periods_per_day=4,
                    )
                else:
                    fac_map[cur_emp].designation = cur_desig or fac_map[cur_emp].designation
            if not cur_emp:
                continue
            sem_v = str(ws_w.cell(r, 8).value or "").strip()
            if sem_v and sem_v not in ("4", "6"):
                other_hrs[cur_emp] += _int_val(ws_w.cell(r, 19).value, 0)
        for emp, hrs in other_hrs.items():
            if emp in fac_map:
                fac_map[emp].other_sem_tch = hrs

    # Consolidate identifiable employee codes from all faculty-containing sheets.
    code_pattern = re.compile(r"\b([A-Z]{2,5}\d{2,5})\b")
    for ws in wb_v.worksheets:
        if ws.title not in ("Workload",) and not any(
            token in ws.title.upper()
            for token in ("DISC IND", "CLASSCOURSE")
        ):
            continue
        for row in ws.iter_rows():
            for cell in row:
                text = str(cell.value or "").strip()
                if not text:
                    continue
                match = code_pattern.search(text.upper())
                if not match:
                    continue
                fac_id = match.group(1)
                candidate_name = text.replace(match.group(0), "", 1).strip(" -:()")
                if not candidate_name or len(candidate_name) < 2:
                    candidate_name = fac_id
                if fac_id not in fac_map:
                    prefix = re.sub(r"\d+$", "", fac_id)
                    fac_map[fac_id] = Faculty(
                        id=fac_id,
                        name=candidate_name,
                        home_department=prefix or "DISC",
                        is_common=("COMMON" in ws.title.upper()),
                        max_periods_per_day=4,
                    )
                elif candidate_name != fac_id:
                    current = fac_map[fac_id]
                    if not current.name or current.name == fac_id:
                        current.name = candidate_name

    fixed_labs: List[FixedLabAllocation] = []
    external_labs: List[ExternalLabBooking] = []
    labs_found = []

    if "Lab TT" in wb_v.sheetnames:
        ws_l = wb_v["Lab TT"]
        subj_by_key = {(s.semester, s.section_label, s.course_code.upper()): s for s in subjects}

        raw_lab_entries = []
        cur_lab_name = None
        cur_lab_id = None
        for r in range(1, ws_l.max_row + 1):
            ne = [(c, str(ws_l.cell(r, c).value).strip()) for c in range(1, 12) if ws_l.cell(r, c).value is not None and str(ws_l.cell(r, c).value).strip() != ""]
            if not ne:
                continue
            first_up = ne[0][1].upper()
            if first_up in ("TIME", "DAY"):
                continue
            if first_up not in DAY_NAME_TO_IDX:
                cur_lab_name = ne[0][1]
                cur_lab_id = f"LAB_{_slug(cur_lab_name)}"
                if cur_lab_id not in room_map:
                    room_map[cur_lab_id] = Room(id=cur_lab_id, name=cur_lab_name, room_type="LAB")
                if cur_lab_name not in labs_found:
                    labs_found.append(cur_lab_name)
                continue

            if not cur_lab_id or not cur_lab_name:
                continue
            day_idx = DAY_NAME_TO_IDX[first_up]
            for col_i, val in ne[1:]:
                periods = EXCEL_COL_TO_LAB_PERIODS.get(col_i)
                if not periods:
                    continue
                m = re.match(r"^([A-Z]{2,4}\d{5})\s*([46])\s*(.+)$", val, re.IGNORECASE)
                if m:
                    c_code = m.group(1).upper()
                    s_num = m.group(2)
                    sh_lbl = f"SEM {s_num}"
                    sec_lbl = normalize_section_label(m.group(3))
                    raw_lab_entries.append((cur_lab_id, cur_lab_name, day_idx, periods, sh_lbl, sec_lbl, c_code, val))
                else:
                    external_labs.append(
                        ExternalLabBooking(lab_id=cur_lab_id, lab_name=cur_lab_name, day=day_idx, periods=periods, label=val)
                    )

        assigned_subj_ids = set()
        used_sec_slot = set()
        used_fac_slot = set()
        used_lab_slot = set()
        unmatched_entries = []

        def _try_lock(entry, strict_title_match: bool) -> bool:
            lid, lname, d_idx, periods, sh_lbl, sec_lbl, c_code, raw_val = entry
            subj = subj_by_key.get((sh_lbl, sec_lbl, c_code))
            if not subj:
                return False
            if strict_title_match and not _lab_name_matches_course_title(lname, subj.name):
                return False
            if subj.id in assigned_subj_ids:
                return False
            if any((lid, d_idx, p) in used_lab_slot or (subj.section_key, d_idx, p) in used_sec_slot for p in periods):
                return False
            if subj.faculty_id and any((subj.faculty_id, d_idx, p) in used_fac_slot for p in periods):
                return False

            assigned_subj_ids.add(subj.id)
            subj.preferred_lab_id = lid
            for p in periods:
                used_lab_slot.add((lid, d_idx, p))
                used_sec_slot.add((subj.section_key, d_idx, p))
                if subj.faculty_id:
                    used_fac_slot.add((subj.faculty_id, d_idx, p))
            fixed_labs.append(
                FixedLabAllocation(
                    lab_id=lid, lab_name=lname, subject_id=subj.id, course_code=c_code,
                    semester=sh_lbl, department=subj.department, section_key=subj.section_key,
                    section_label=subj.section_label, faculty_id=subj.faculty_id,
                    day=d_idx, periods=periods,
                )
            )
            return True

        for entry in raw_lab_entries:
            if not _try_lock(entry, strict_title_match=True):
                unmatched_entries.append(entry)

        for entry in unmatched_entries:
            lid, lname, d_idx, periods, sh_lbl, sec_lbl, c_code, raw_val = entry
            if _try_lock(entry, strict_title_match=False):
                continue
            placed_sibling = False
            for s in subjects:
                if s.semester == sh_lbl and s.course_code == c_code and s.id not in assigned_subj_ids:
                    if _lab_name_matches_course_title(lname, s.name):
                        sib_entry = (lid, lname, d_idx, periods, sh_lbl, s.section_label, c_code, raw_val)
                        if _try_lock(sib_entry, strict_title_match=False):
                            placed_sibling = True
                            break
            if not placed_sibling:
                external_labs.append(
                    ExternalLabBooking(lab_id=lid, lab_name=lname, day=d_idx, periods=periods, label=raw_val)
                )

    cfg = CollegeInput(
        institution_name=inst_name,
        department_full_name=dept_full,
        timetable_title=tt_title,
        semesters=sem_sheets,
        departments=["DISC"],
        sections_by_semester=sections_by_sem,
        section_meta=section_meta,
        faculty=list(fac_map.values()),
        rooms=list(room_map.values()),
        subjects=subjects,
        fixed_labs=fixed_labs,
        external_lab_bookings=external_labs,
        institutional_activities=[
            InstitutionalActivityRule(name="LIB", periods_per_week=1),
            InstitutionalActivityRule(name="SEM", periods_per_week=1),
            InstitutionalActivityRule(name="MENTOR", periods_per_week=1),
        ],
        signatories_by_semester=signatories_by_sem,
    )
    return cfg, {
        "semesters_imported": sem_sheets,
        "sections_imported": len(section_meta),
        "subjects_imported": len(subjects),
        "faculty_imported": len(fac_map),
        "labs_detected": len(labs_found),
        "lab_sessions_locked": len(fixed_labs),
        "external_lab_reservations": len(external_labs),
    }


def _unmerge_horizontal_in_rows(ws, min_row: int, max_row: int, min_col: int = 2, max_col: int = 10):
    to_unmerge = []
    for mr in list(ws.merged_cells.ranges):
        if mr.min_row >= min_row and mr.max_row <= max_row and mr.min_col >= min_col and mr.max_col <= max_col:
            if mr.min_col in (4, 7) and mr.max_col in (4, 7):
                continue
            if mr.max_col > mr.min_col and mr.min_row == mr.max_row:
                to_unmerge.append(str(mr))
    for rng in to_unmerge:
        ws.unmerge_cells(rng)


def _apply_cell_fill(cell, color_hex: Optional[str]):
    if color_hex:
        clean = color_hex.lstrip("#").upper()
        cell.fill = PatternFill(fill_type="solid", fgColor=f"FF{clean}")
    else:
        cell.fill = PatternFill(fill_type="solid", fgColor="FFFFFFFF")


def _course_short_label(name: str) -> str:
    clean = re.sub(r"\([^)]*\)", "", name or "").strip()
    words = [w for w in re.split(r"[^A-Za-z0-9]+", clean) if w and w.lower() not in ("and", "of", "the", "for", "in")]
    if not words:
        return ""
    if len(words) == 1:
        return words[0][:6].upper()
    return "".join(w[0].upper() for w in words[:4])


def export_exact_styled_workbook(
    template_xlsx_bytes: bytes,
    config: CollegeInput,
    slots: List[TimetableSlot],
    tch_report: List[Dict],
    drop_draft_copies: bool = True,
) -> bytes:
    wb = openpyxl.load_workbook(io.BytesIO(template_xlsx_bytes))

    if drop_draft_copies:
        for sh in list(wb.sheetnames):
            if sh.lower().startswith("copy of "):
                wb.remove(wb[sh])

    slot_by_sec = {(s.section_key, s.day, s.period): s for s in slots}
    tch_by_sid = {r["subject_id"]: r["allocated_tch"] for r in tch_report}

    # 1. Update SEM 4 & SEM 6 IN PLACE preserving every original font, border, color, width, height & =SUM() formula!
    for sec_key, meta in config.section_meta.items():
        if meta.sheet_name not in wb.sheetnames or not meta.grid_start_row:
            continue
        ws = wb[meta.sheet_name]
        g_start = meta.grid_start_row
        g_end = g_start + len(config.days) - 1

        ref_cell = ws.cell(g_start, 2)
        ref_font = copy.copy(ref_cell.font)
        ref_border = copy.copy(ref_cell.border)
        ref_align = Alignment(horizontal="center", vertical="center", wrap_text=True)

        _unmerge_horizontal_in_rows(ws, g_start, g_end, min_col=2, max_col=10)

        for d_idx in range(len(config.days)):
            r = g_start + d_idx
            for p_idx, col_i in PERIOD_TO_EXCEL_COL.items():
                cell = ws.cell(r, col_i)
                cell.font = copy.copy(ref_font)
                cell.border = copy.copy(ref_border)
                cell.alignment = copy.copy(ref_align)

                sl = slot_by_sec.get((sec_key, d_idx, p_idx))
                if sl:
                    disp = "NE" if sl.allocation_type == "ELECTIVE" else sl.course_code
                    cell.value = disp
                    _apply_cell_fill(cell, sl.color_hex)
                else:
                    cell.value = None
                    _apply_cell_fill(cell, None)

            # Re-merge consecutive 2-period LAB or Design Project blocks (avoiding overlapping merges)
            merged_periods = set()
            for p_a, p_b in ((0, 1), (2, 3), (4, 5), (5, 6)):
                if p_a in merged_periods or p_b in merged_periods:
                    continue
                s_a = slot_by_sec.get((sec_key, d_idx, p_a))
                s_b = slot_by_sec.get((sec_key, d_idx, p_b))
                if (
                    s_a and s_b
                    and s_a.subject_id == s_b.subject_id
                    and (
                        s_a.allocation_type == "LAB"
                        or (s_a.merge_group and s_a.merge_group == s_b.merge_group)
                    )
                ):
                    c_a = PERIOD_TO_EXCEL_COL[p_a]
                    c_b = PERIOD_TO_EXCEL_COL[p_b]
                    ws.cell(r, c_b).value = None
                    ws.merge_cells(start_row=r, start_column=c_a, end_row=r, end_column=c_b)
                    merged_periods.update((p_a, p_b))

        for subj in config.subjects:
            if subj.section_key == sec_key and subj.template_row:
                ws.cell(subj.template_row, 13).value = tch_by_sid.get(subj.id, subj.required_tch)

    # 2. Auto-sync 'DISC IND TT' (all 13 individual faculty timetables) with exact course colors!
    if "DISC IND TT" in wb.sheetnames:
        ws_ind = wb["DISC IND TT"]
        slots_by_fac: Dict[Tuple[str, int, int], TimetableSlot] = {
            (s.faculty_id, s.day, s.period): s for s in slots if s.faculty_id
        }

        for r in range(1, ws_ind.max_row + 1):
            if str(ws_ind.cell(r, 1).value or "").strip().upper() != "MON":
                continue
            fac_header = ""
            for back in range(1, 7):
                if r - back >= 1:
                    v = str(ws_ind.cell(r - back, 1).value or "").strip()
                    if v and v.upper() not in ("DAY", "PERIOD", "TIME", "DISC - INDIVIDUAL TT"):
                        fac_header = v
                        break
            fac = _match_faculty_by_ind_header(fac_header, config.faculty)
            if not fac:
                continue

            _unmerge_horizontal_in_rows(ws_ind, r, r + 4, min_col=2, max_col=10)
            ref_f = copy.copy(ws_ind.cell(r, 2).font)
            ref_b = copy.copy(ws_ind.cell(r, 2).border)
            ref_a = Alignment(horizontal="center", vertical="center", wrap_text=True)

            for d_idx in range(len(config.days)):
                rr = r + d_idx
                for p_idx, col_i in PERIOD_TO_EXCEL_COL.items():
                    cell = ws_ind.cell(rr, col_i)
                    cell.font = copy.copy(ref_f)
                    cell.border = copy.copy(ref_b)
                    cell.alignment = copy.copy(ref_a)
                    sl = slots_by_fac.get((fac.id, d_idx, p_idx))
                    if sl:
                        sem_roman = "IV" if "4" in sl.semester else "VI"
                        if sl.allocation_type == "INSTITUTIONAL":
                            lbl = f"{sl.course_code} {sem_roman} {sl.section_label}"
                        else:
                            abbr = _course_short_label(sl.subject_name)
                            lbl = f"{sl.course_code}-{abbr} {sl.section_label}" if abbr else f"{sl.course_code} {sl.section_label}"
                        cell.value = lbl
                        _apply_cell_fill(cell, sl.color_hex)
                    else:
                        cell.value = None
                        _apply_cell_fill(cell, None)

                merged_p = set()
                for p_a, p_b in ((0, 1), (2, 3), (4, 5), (5, 6)):
                    if p_a in merged_p or p_b in merged_p:
                        continue
                    s_a = slots_by_fac.get((fac.id, d_idx, p_a))
                    s_b = slots_by_fac.get((fac.id, d_idx, p_b))
                    if s_a and s_b and s_a.subject_id == s_b.subject_id and (s_a.allocation_type == "LAB" or (s_a.merge_group and s_a.merge_group == s_b.merge_group)):
                        c_a, c_b = PERIOD_TO_EXCEL_COL[p_a], PERIOD_TO_EXCEL_COL[p_b]
                        ws_ind.cell(rr, c_b).value = None
                        ws_ind.merge_cells(start_row=rr, start_column=c_a, end_row=rr, end_column=c_b)
                        merged_p.update((p_a, p_b))

    # 3. Auto-sync 'Lab TT' safely (respecting existing merged lab ranges)
    if "Lab TT" in wb.sheetnames:
        ws_lab = wb["Lab TT"]
        lab_slots_map: Dict[Tuple[str, int, int], TimetableSlot] = {
            (s.room_id, s.day, s.period): s for s in slots if s.allocation_type == "LAB" and s.room_id
        }

        for row in ws_lab.iter_rows():
            for cell in row:
                if isinstance(cell, MergedCell):
                    continue
                value = str(cell.value or "").strip()
                if re.match(r"^[A-Z]{2,4}\d{5}\s+[46]\s+", value, re.IGNORECASE):
                    cell.value = None
                    cell.fill = PatternFill(fill_type=None)

        cur_lid = None
        for r in range(1, ws_lab.max_row + 1):
            c1 = str(ws_lab.cell(r, 1).value or "").strip()
            c2 = str(ws_lab.cell(r, 2).value or "").strip()
            head_txt = c1 or c2
            if not head_txt:
                continue
            up = head_txt.upper()
            if up in ("TIME", "DAY"):
                continue
            if up not in DAY_NAME_TO_IDX:
                cur_lid = f"LAB_{_slug(head_txt)}"
                continue
            if not cur_lid:
                continue

            d_idx = DAY_NAME_TO_IDX[up]
            for p_a, _ in ((0, 1), (2, 3), (4, 5)):
                s_a = lab_slots_map.get((cur_lid, d_idx, p_a))
                col_a = PERIOD_TO_EXCEL_COL[p_a]
                if s_a:
                    cell = ws_lab.cell(r, col_a)
                    if isinstance(cell, MergedCell):
                        continue
                    sem_num = "4" if "4" in s_a.semester else "6"
                    cell.value = f"{s_a.course_code} {sem_num} {s_a.section_label}"
                    _apply_cell_fill(cell, s_a.color_hex)

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return out.getvalue()
