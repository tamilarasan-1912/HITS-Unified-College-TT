from collections import defaultdict
from typing import Dict, List, Optional, Tuple
from ortools.sat.python import cp_model
from models import (
    STRICT_WEEKLY_ACTIVITY_CAPS,
    ClashDetail,
    ClearSlotRequest,
    CollegeInput,
    ManualAllocationRequest,
    SwapSlotsRequest,
    TimetableSlot,
    detect_capped_activity_keys,
)


class CollegeTimetableEngine:
    """
    Global Multi-Semester 4-Stage College Timetable Coordinator (Google OR-Tools CP-SAT):
      - Solves ALL semesters & sections simultaneously (SEM 4 + SEM 6 = 8 sections)
      1. Priority 1: Pre-allocated Laboratories locked first (+ external IT Dept / 5 Sem / 7 Sem reservations)
      2. Priority 2: Common / Other-Department Faculty (SHM, SHL, ADM, AUT) + NE anchored in Period 7
      3. Priority 3: Core DISC Faculty across BOTH semesters (hard max 4 periods/day, 2-hr Design Project blocks,
                     soft penalties against consecutive same-subject theory) coordinated with faculty-assigned
                     LIB / SEM / MENTOR periods so those faculty are guaranteed available
      4. Priority 4: Auto-fill any leftover unassigned slots with strictly max 1 LIB, 1 SEM, 1 MENTOR per section/week
    """

    def __init__(self, data: CollegeInput):
        self.data = data
        self.num_days = len(data.days)
        self.num_periods = data.periods_per_day
        self.total_week_periods = self.num_days * self.num_periods

        self.faculty_map = {f.id: f for f in data.faculty}
        self.room_map = {r.id: r for r in data.rooms}
        self.subject_map = {s.id: s for s in data.subjects}
        self.classrooms = [r for r in data.rooms if r.room_type == "CLASSROOM"]

        self.slots: List[TimetableSlot] = []

    @staticmethod
    def _var_index(var) -> int:
        return var.Index() if hasattr(var, "Index") else var.index

    def _allowed_rooms_for_subject(self, subj) -> List[str]:
        if subj.requires_lab or subj.category == "LAB":
            if subj.preferred_lab_id and subj.preferred_lab_id in self.room_map:
                room = self.room_map[subj.preferred_lab_id]
                if room.room_type == "LAB":
                    return [room.id]
            eligible = [
                rid for rid in subj.eligible_lab_ids
                if rid in self.room_map and self.room_map[rid].room_type == "LAB"
            ]
            if eligible:
                return eligible
            labs = [r.id for r in self.data.rooms if r.room_type == "LAB"]
            if labs:
                return labs
        meta = self.data.section_meta.get(subj.section_key)
        if meta and meta.room_id and meta.room_id in self.room_map:
            return [meta.room_id]
        return [r.id for r in self.classrooms]

    def _allowed_classrooms_for_subject(self, subj) -> List[str]:
        meta = self.data.section_meta.get(subj.section_key)
        if meta and meta.room_id and meta.room_id in self.room_map:
            room = self.room_map[meta.room_id]
            if room.room_type == "CLASSROOM":
                return [room.id]
        return [r.id for r in self.classrooms]

    # ------------------------------------------------------------------
    # STAGE 1: FIRST PRIORITY - LOCK PRE-ALLOCATED LABORATORIES
    # ------------------------------------------------------------------
    def _stage1_lock_labs(self) -> Tuple[bool, List[str]]:
        errors: List[str] = []
        used_lab: Dict[Tuple[str, int, int], str] = {}
        used_section: Dict[Tuple[str, int, int], TimetableSlot] = {}
        used_faculty: Dict[Tuple[str, int, int], TimetableSlot] = {}
        fac_day_counts: Dict[Tuple[str, int], int] = defaultdict(int)

        for ext in self.data.external_lab_bookings:
            for p in ext.periods:
                if 0 <= ext.day < self.num_days and 0 <= p < self.num_periods:
                    used_lab[(ext.lab_id, ext.day, p)] = f"{ext.label} ({ext.lab_name})"

        for idx, fl in enumerate(self.data.fixed_labs):
            subj = self.subject_map.get(fl.subject_id)
            fac = self.faculty_map.get(fl.faculty_id) if fl.faculty_id else None
            room = self.room_map.get(fl.lab_id)
            if not subj or not room:
                errors.append(f"Invalid fixed lab reference: {fl.subject_id} / {fl.lab_id}")
                continue

            day_name = self.data.days[fl.day]
            mg = f"LAB_{idx}_{subj.id}"
            for p in fl.periods:
                if (fl.lab_id, fl.day, p) in used_lab:
                    errors.append(
                        f"Fixed Lab Clash: {room.name} on {day_name} Period {p + 1} is already booked by {used_lab[(fl.lab_id, fl.day, p)]}."
                    )
                if (fl.section_key, fl.day, p) in used_section:
                    ex = used_section[(fl.section_key, fl.day, p)]
                    errors.append(
                        f"Section Clash in Fixed Labs: {fl.section_key} on {day_name} Period {p + 1} already has {ex.course_code}."
                    )
                if fl.faculty_id and (fl.faculty_id, fl.day, p) in used_faculty:
                    ex = used_faculty[(fl.faculty_id, fl.day, p)]
                    errors.append(
                        f"Faculty Clash in Fixed Labs: {fac.name if fac else fl.faculty_id} on {day_name} Period {p + 1} "
                        f"is already teaching {ex.section_key} ({ex.course_code})."
                    )

                slot = TimetableSlot(
                    day=fl.day,
                    period=p,
                    semester=fl.semester,
                    department=fl.department,
                    section_key=fl.section_key,
                    section_label=fl.section_label,
                    subject_id=subj.id,
                    course_code=subj.course_code,
                    subject_name=subj.name,
                    faculty_id=fac.id if fac else None,
                    faculty_name=fac.name if fac else subj.faculty_name,
                    room_id=room.id,
                    room_name=room.name,
                    allocation_type="LAB",
                    color_hex=subj.color_hex,
                    locked=True,
                    merge_group=mg,
                )
                used_lab[(fl.lab_id, fl.day, p)] = f"{fl.section_key} ({subj.course_code})"
                used_section[(fl.section_key, fl.day, p)] = slot
                if fl.faculty_id:
                    used_faculty[(fl.faculty_id, fl.day, p)] = slot
                    fac_day_counts[(fl.faculty_id, fl.day)] += 1
                self.slots.append(slot)

        for (fid, d), cnt in fac_day_counts.items():
            fac = self.faculty_map.get(fid)
            if fac and cnt > fac.max_periods_per_day:
                errors.append(
                    f"Faculty Daily Limit Exceeded in Fixed Labs: {fac.name} has {cnt} lab periods on {self.data.days[d]}."
                )

        return (len(errors) == 0, errors)

    # ------------------------------------------------------------------
    # STAGE 2 (COMMON + ELECTIVE) & STAGE 3 (CORE + ASSIGNED INSTITUTIONAL)
    # ------------------------------------------------------------------
    def _solve_stage(
        self,
        categories: List[str],
        stage_label: str,
        anchor_ne_period7: bool = True,
        diagnose_on_fail: bool = True,
    ) -> Tuple[bool, List[str]]:
        already_allocated = defaultdict(int)
        for sl in self.slots:
            already_allocated[sl.subject_id] += 1

        target_items = []
        for s in self.data.subjects:
            if s.category not in categories and not (
                stage_label == "LAB_PRACTICAL"
                and s.practical_tch > 0
                and s.requires_lab
            ):
                continue
            if stage_label == "LAB_PRACTICAL" and s.practical_tch > 0:
                lab_allocated = sum(
                    1 for sl in self.slots
                    if sl.subject_id == s.id and sl.allocation_type == "LAB"
                )
                rem = s.practical_tch - lab_allocated
            elif stage_label == "3_CORE_FACULTY" and s.practical_tch > 0:
                theory_allocated = sum(
                    1 for sl in self.slots
                    if sl.subject_id == s.id and sl.allocation_type != "LAB"
                )
                rem = s.theory_tch - theory_allocated
            else:
                rem = s.required_tch - already_allocated[s.id]
            if rem < 0:
                return False, [
                    f"TCH Overflow: {s.section_key} {s.course_code} has {already_allocated[s.id]} locked periods > {s.required_tch} TCH."
                ]
            if rem > 0:
                target_items.append((s, rem))

        if not target_items:
            return True, []

        model = cp_model.CpModel()

        locked_sec = {(s.section_key, s.day, s.period) for s in self.slots}
        locked_fac = {(s.faculty_id, s.day, s.period) for s in self.slots if s.faculty_id}
        locked_room = {(s.room_id, s.day, s.period) for s in self.slots if s.room_id}
        locked_fac_day: Dict[Tuple[str, int], int] = defaultdict(int)
        for s in self.slots:
            if s.faculty_id:
                locked_fac_day[(s.faculty_id, s.day)] += 1

        single_x = {}
        pair_x = {}
        occ = defaultdict(list)
        valid_pairs = [(0, 1), (2, 3), (4, 5), (5, 6)]

        for s, rem in target_items:
            if s.category == "LAB" and stage_label == "3_CORE_FACULTY":
                allowed_rooms = ["NONE"] if False else self._allowed_classrooms_for_subject(s)
            elif stage_label == "3_CORE_FACULTY" and s.practical_tch > 0:
                allowed_rooms = self._allowed_classrooms_for_subject(s)
            elif stage_label == "LAB_PRACTICAL" and s.practical_tch > 0:
                allowed_rooms = self._allowed_rooms_for_subject(s)
            else:
                allowed_rooms = ["NONE"] if s.category in ("ELECTIVE", "INSTITUTIONAL") else self._allowed_rooms_for_subject(s)
            if s.is_two_hour_block and rem == 2:
                for rid in allowed_rooms:
                    for d in range(self.num_days):
                        for p1, p2 in valid_pairs:
                            if (s.section_key, d, p1) in locked_sec or (s.section_key, d, p2) in locked_sec:
                                continue
                            if s.faculty_id and ((s.faculty_id, d, p1) in locked_fac or (s.faculty_id, d, p2) in locked_fac):
                                continue
                            if rid != "NONE" and ((rid, d, p1) in locked_room or (rid, d, p2) in locked_room):
                                continue
                            v = model.NewBoolVar(f"px_{s.id}_{rid}_{d}_{p1}_{p2}")
                            pair_x[(s.id, rid, d, p1, p2)] = v
                            occ[(s.id, rid, d, p1)].append(v)
                            occ[(s.id, rid, d, p2)].append(v)
            else:
                for rid in allowed_rooms:
                    for d in range(self.num_days):
                        for p in range(self.num_periods):
                            if s.category == "ELECTIVE" and anchor_ne_period7 and p != (self.num_periods - 1):
                                continue
                            if (s.section_key, d, p) in locked_sec:
                                continue
                            if s.faculty_id and (s.faculty_id, d, p) in locked_fac:
                                continue
                            if rid != "NONE" and (rid, d, p) in locked_room:
                                continue
                            v = model.NewBoolVar(f"x_{s.id}_{rid}_{d}_{p}")
                            single_x[(s.id, rid, d, p)] = v
                            occ[(s.id, rid, d, p)].append(v)

        assumptions = []
        assumption_labels: Dict[int, str] = {}

        # 1. Exact TCH / As Per TT requirement per subject
        for s, rem in target_items:
            a = model.NewBoolVar(f"assume_tch_{s.id}")
            assumptions.append(a)
            fac_disp = self.faculty_map[s.faculty_id].name if s.faculty_id in self.faculty_map else (s.faculty_name or "Concerned Faculty")
            assumption_labels[self._var_index(a)] = (
                f"TCH Constraint: {s.section_key} - {s.course_code} ({s.name}) requires {rem} periods/week (Faculty: {fac_disp})."
            )
            if s.is_two_hour_block and rem == 2:
                pvars = [v for (sid, _, _, _, _), v in pair_x.items() if sid == s.id]
                model.Add(sum(pvars) == 1).OnlyEnforceIf(a)
            else:
                svars = [v for (sid, _, _, _), v in single_x.items() if sid == s.id]
                model.Add(sum(svars) == rem).OnlyEnforceIf(a)

        # 2. College-Wide Faculty No-Clash & Daily Max 4 Periods/Day across ALL semesters combined
        faculty_ids = sorted({s.faculty_id for s, _ in target_items if s.faculty_id})
        fac_to_sids = {fid: {s.id for s, _ in target_items if s.faculty_id == fid} for fid in faculty_ids}
        for fid in faculty_ids:
            sids = fac_to_sids[fid]
            max_day = self.faculty_map[fid].max_periods_per_day if fid in self.faculty_map else 4
            for d in range(self.num_days):
                for p in range(self.num_periods):
                    vars_fp = [v for (sid, _, dd, pp), vlist in occ.items() if dd == d and pp == p and sid in sids for v in vlist]
                    if len(vars_fp) > 1:
                        model.Add(sum(vars_fp) <= 1)

                a_cap = model.NewBoolVar(f"assume_cap_{fid}_{d}")
                assumptions.append(a_cap)
                fac_name = self.faculty_map[fid].name if fid in self.faculty_map else fid
                assumption_labels[self._var_index(a_cap)] = (
                    f"Faculty Daily Limit: {fac_name} cannot exceed {max_day} periods on {self.data.days[d]}."
                )
                vars_fd = [v for (sid, _, dd, _), vlist in occ.items() if dd == d and sid in sids for v in vlist]
                already = locked_fac_day[(fid, d)]
                model.Add(sum(vars_fd) + already <= max_day).OnlyEnforceIf(a_cap)

        # 3. Student Section No-Clash (+ preserve unfragmented pairs for Stage 3 Design Projects)
        sec_keys = sorted({s.section_key for s, _ in target_items})
        sec_to_sids = {sk: {s.id for s, _ in target_items if s.section_key == sk} for sk in sec_keys}
        for sk in sec_keys:
            sids = sec_to_sids[sk]
            for d in range(self.num_days):
                for p in range(self.num_periods):
                    vars_sp = [v for (sid, _, dd, pp), vlist in occ.items() if dd == d and pp == p and sid in sids for v in vlist]
                    if len(vars_sp) > 1:
                        model.Add(sum(vars_sp) <= 1)

            if "COMMON" in categories:
                proj_subjs = [
                    ps for ps in self.data.subjects
                    if ps.section_key == sk and ps.category == "CORE" and ps.is_two_hour_block
                ]
                for ps in proj_subjs:
                    free_pair_flags = []
                    for d in range(self.num_days):
                        for p1, p2 in valid_pairs:
                            if (sk, d, p1) in locked_sec or (sk, d, p2) in locked_sec:
                                continue
                            if ps.faculty_id and ((ps.faculty_id, d, p1) in locked_fac or (ps.faculty_id, d, p2) in locked_fac):
                                continue
                            occ_vars = [
                                v for (sid, _, dd, pp), vlist in occ.items()
                                if dd == d and pp in (p1, p2) and sid in sids for v in vlist
                            ]
                            fp = model.NewBoolVar(f"keep_pair_{ps.id}_{d}_{p1}_{p2}")
                            if occ_vars:
                                model.Add(sum(occ_vars) == 0).OnlyEnforceIf(fp)
                            free_pair_flags.append(fp)
                    if free_pair_flags:
                        model.Add(sum(free_pair_flags) >= min(2, len(free_pair_flags)))

        # 4. Classroom No-Clash across entire college
        room_ids = sorted({rid for (_, rid, _, _) in occ.keys() if rid != "NONE"})
        for rid in room_ids:
            for d in range(self.num_days):
                for p in range(self.num_periods):
                    vars_rp = [v for (_, r_id, dd, pp), vlist in occ.items() if r_id == rid and dd == d and pp == p for v in vlist]
                    if len(vars_rp) > 1:
                        model.Add(sum(vars_rp) <= 1)

        # 5. Soft Objectives: Avoid consecutive same-subject theory periods, spread across week, balance daily load
        penalties = []
        for s, rem in target_items:
            if s.is_two_hour_block and rem == 2:
                continue
            for d in range(self.num_days):
                day_vars = [v for (sid, _, dd, _), v in single_x.items() if sid == s.id and dd == d]
                if day_vars:
                    over_one = model.NewIntVar(0, self.num_periods, f"spread_{s.id}_{d}")
                    model.Add(over_one >= sum(day_vars) - 1)
                    penalties.append(over_one * 6)

                for p in range(self.num_periods - 1):
                    v1 = [v for (sid, _, dd, pp), v in single_x.items() if sid == s.id and dd == d and pp == p]
                    v2 = [v for (sid, _, dd, pp), v in single_x.items() if sid == s.id and dd == d and pp == p + 1]
                    if v1 and v2:
                        consec = model.NewBoolVar(f"consec_{s.id}_{d}_{p}")
                        model.Add(sum(v1) + sum(v2) - 1 <= consec)
                        penalties.append(consec * 15)

        for fid in faculty_ids:
            sids = fac_to_sids[fid]
            for d in range(self.num_days):
                vars_fd = [v for (sid, _, dd, _), vlist in occ.items() if dd == d and sid in sids for v in vlist]
                if vars_fd:
                    already = locked_fac_day[(fid, d)]
                    heavy = model.NewIntVar(0, self.num_periods, f"heavy_{fid}_{d}")
                    model.Add(heavy >= sum(vars_fd) + already - 3)
                    penalties.append(heavy * 2)

        model.AddAssumptions(assumptions)
        if penalties:
            model.Minimize(sum(penalties))

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = 20.0
        status = solver.Solve(model)

        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            for (sid, rid, d, p), var in single_x.items():
                if solver.Value(var) != 1:
                    continue
                subj = self.subject_map[sid]
                fac = self.faculty_map.get(subj.faculty_id) if subj.faculty_id else None
                room = self.room_map.get(rid) if rid != "NONE" else None
                self.slots.append(
                    TimetableSlot(
                        day=d, period=p, semester=subj.semester, department=subj.department,
                        section_key=subj.section_key, section_label=subj.section_label,
                        subject_id=subj.id, course_code=subj.course_code, subject_name=subj.name,
                        faculty_id=fac.id if fac else None,
                        faculty_name=fac.name if fac else subj.faculty_name,
                        room_id=room.id if room else None,
                        room_name=room.name if room else None,
                        allocation_type=("LAB" if stage_label == "LAB_PRACTICAL" else ("CORE" if subj.category == "LAB" else subj.category)), color_hex=subj.color_hex,
                        locked=False, merge_group=None,
                    )
                )
            for (sid, rid, d, p1, p2), var in pair_x.items():
                if solver.Value(var) != 1:
                    continue
                subj = self.subject_map[sid]
                fac = self.faculty_map.get(subj.faculty_id) if subj.faculty_id else None
                room = self.room_map.get(rid) if rid != "NONE" else None
                mg = f"PROJ_{sid}_{d}_{p1}_{p2}"
                for p in (p1, p2):
                    self.slots.append(
                        TimetableSlot(
                            day=d, period=p, semester=subj.semester, department=subj.department,
                            section_key=subj.section_key, section_label=subj.section_label,
                            subject_id=subj.id, course_code=subj.course_code, subject_name=subj.name,
                            faculty_id=fac.id if fac else None,
                            faculty_name=fac.name if fac else subj.faculty_name,
                            room_id=room.id if room else None,
                            room_name=room.name if room else None,
                            allocation_type=("LAB" if stage_label == "LAB_PRACTICAL" else ("CORE" if subj.category == "LAB" else subj.category)), color_hex=subj.color_hex,
                            locked=False, merge_group=mg,
                        )
                    )
            return True, []

        if diagnose_on_fail and status == cp_model.INFEASIBLE:
            diag_model = model.Clone()
            diag_model.ClearObjective()
            diag_solver = cp_model.CpSolver()
            diag_solver.parameters.num_workers = 1
            diag_solver.parameters.cp_model_presolve = False
            diag_solver.Solve(diag_model)
            core = diag_solver.SufficientAssumptionsForInfeasibility()
            reasons = [assumption_labels[idx] for idx in core if idx in assumption_labels]
            if not reasons:
                reasons = [f"Stage {stage_label} is infeasible due to conflicting resource constraints."]
            return False, reasons

        return False, [f"Solver stopped in stage {stage_label} with status: {solver.StatusName(status)}"]

    # ------------------------------------------------------------------
    # STAGE 4: FILL ANY LEFTOVER OPEN SLOTS (STRICT MAX 1 LIB/SEM/MENTOR)
    # ------------------------------------------------------------------
    def _stage4_fill_remaining_institutional(self):
        for sh_name, sec_keys in self.data.sections_by_semester.items():
            for sk in sec_keys:
                meta = self.data.section_meta[sk]
                occupied = {(s.day, s.period) for s in self.slots if s.section_key == sk}
                free_slots = [
                    (d, p)
                    for d in range(self.num_days)
                    for p in range(self.num_periods)
                    if (d, p) not in occupied
                ]
                if not free_slots:
                    continue

                used_caps: Dict[str, int] = {k: 0 for k in STRICT_WEEKLY_ACTIVITY_CAPS}
                for sl in self.slots:
                    if sl.section_key == sk and sl.allocation_type == "INSTITUTIONAL":
                        for k in set(detect_capped_activity_keys(sl.subject_name) + detect_capped_activity_keys(sl.course_code)):
                            used_caps[k] += 1

                queue = []
                for rule in self.data.institutional_activities:
                    for _ in range(rule.periods_per_week):
                        keys = set(detect_capped_activity_keys(rule.name))
                        if any(used_caps[k] >= STRICT_WEEKLY_ACTIVITY_CAPS[k] for k in keys):
                            continue
                        for k in keys:
                            used_caps[k] += 1
                        queue.append(rule.name)

                for idx, (d, p) in enumerate(sorted(free_slots, key=lambda dp: (-dp[1], dp[0]))):
                    lbl = queue[idx] if idx < len(queue) else "FREE"
                    self.slots.append(
                        TimetableSlot(
                            day=d, period=p, semester=sh_name, department=meta.department,
                            section_key=sk, section_label=meta.section_label,
                            subject_id=f"INST_{lbl}", course_code=lbl, subject_name=lbl,
                            allocation_type="INSTITUTIONAL", locked=False,
                        )
                    )

    # ------------------------------------------------------------------
    # MASTER PIPELINE
    # ------------------------------------------------------------------
    def generate(self) -> Dict:
        previous_slots = list(self.slots)
        self.slots = []

        # Priority 1: Pre-allocated Laboratories locked first globally
        ok1, err1 = self._stage1_lock_labs()
        if not ok1:
            self.slots = previous_slots
            return {"status": "INFEASIBLE", "stage": "1_LABS", "errors": err1}

        # Practical/lab component stage: schedule remaining P periods in compatible LAB rooms.
        ok_lab, err_lab = self._solve_stage(["CORE", "COMMON", "LAB", "ELECTIVE"], "LAB_PRACTICAL", anchor_ne_period7=False)
        if not ok_lab:
            self.slots = previous_slots
            return {"status": "INFEASIBLE", "stage": "LAB_PRACTICAL", "errors": err_lab}

        # Priority 2: Common / Other-Department Faculty + NE Electives in Period 7
        ok2, err2 = self._solve_stage(["COMMON", "ELECTIVE"], "2_COMMON_FACULTY", anchor_ne_period7=True)
        if not ok2:
            ok2, err2 = self._solve_stage(["COMMON", "ELECTIVE"], "2_COMMON_FACULTY", anchor_ne_period7=False)
            if not ok2:
                self.slots = previous_slots
                return {"status": "INFEASIBLE", "stage": "2_COMMON_FACULTY", "errors": err2}

        # Priority 3: Core DISC Faculty coordinated with faculty-assigned LIB/SEM/MENTOR hours
        ok3, err3 = self._solve_stage(["CORE", "INSTITUTIONAL", "LAB"], "3_CORE_FACULTY", anchor_ne_period7=False)
        if not ok3:
            self.slots = previous_slots
            return {"status": "INFEASIBLE", "stage": "3_CORE_FACULTY", "errors": err3}

        # Priority 4: Auto-fill any remaining open slots (max 1 LIB, 1 SEM, 1 MENTOR/week)
        self._stage4_fill_remaining_institutional()
        return self.build_response()

    def build_response(self) -> Dict:
        return {
            "status": "SUCCESS",
            "institution_name": self.data.institution_name,
            "department_full_name": self.data.department_full_name,
            "timetable_title": self.data.timetable_title,
            "days": self.data.days,
            "period_timings": self.data.period_timings,
            "break_timing": self.data.break_timing,
            "lunch_timing": self.data.lunch_timing,
            "periods_per_day": self.num_periods,
            "semesters": self.data.semesters,
            "sections_by_semester": self.data.sections_by_semester,
            "section_meta": {k: v.model_dump() for k, v in self.data.section_meta.items()},
            "signatories_by_semester": self.data.signatories_by_semester,
            "slots": [s.model_dump() for s in self.slots],
            "tch_report": self.get_tch_report(),
            "section_summary": self.get_section_summary(),
            "faculty_workload": self.get_faculty_workload(),
            "lab_tt_view": self.get_lab_tt_view(),
            "faculty_ind_tt": self.get_faculty_ind_tt(),
        }

    def get_tch_report(self) -> List[Dict]:
        alloc_counts: Dict[str, int] = defaultdict(int)
        for s in self.slots:
            alloc_counts[s.subject_id] += 1
        report = []
        for subj in self.data.subjects:
            alloc = alloc_counts[subj.id]
            fac = self.faculty_map.get(subj.faculty_id) if subj.faculty_id else None
            report.append({
                "subject_id": subj.id,
                "semester": subj.semester,
                "section_key": subj.section_key,
                "section_label": subj.section_label,
                "course_code": subj.course_code,
                "subject_name": subj.name,
                "category": subj.category,
                "color_hex": subj.color_hex,
                "faculty_code": fac.id if fac else "",
                "faculty_name": fac.name if fac else (subj.faculty_name or "CONCERNED FACULTY"),
                "L": subj.L, "T": subj.T, "P": subj.P, "C": subj.C,
                "syllabus_tch": subj.syllabus_tch,
                "required_tch": subj.required_tch,
                "allocated_tch": alloc,
                "status": "MATCHED" if alloc == subj.required_tch else "MISMATCH",
            })
        return report

    def get_section_summary(self) -> List[Dict]:
        summary = []
        for sh, sec_keys in self.data.sections_by_semester.items():
            for sk in sec_keys:
                meta = self.data.section_meta[sk]
                subjs = [s for s in self.data.subjects if s.section_key == sk]
                syl_tch = sum(s.syllabus_tch for s in subjs if s.category != "INSTITUTIONAL")
                as_per_tt = sum(1 for sl in self.slots if sl.section_key == sk and sl.course_code != "FREE")
                inst_slots = [sl for sl in self.slots if sl.section_key == sk and sl.allocation_type == "INSTITUTIONAL"]

                mentor_cnt = sum(1 for sl in inst_slots if "mentor" in detect_capped_activity_keys(sl.subject_name + " " + sl.course_code))
                lib_cnt = sum(1 for sl in inst_slots if "library" in detect_capped_activity_keys(sl.subject_name + " " + sl.course_code))
                sem_cnt = sum(1 for sl in inst_slots if "seminar" in detect_capped_activity_keys(sl.subject_name + " " + sl.course_code))

                summary.append({
                    "semester": sh,
                    "section_key": sk,
                    "section_label": meta.section_label,
                    "total_available_periods": self.total_week_periods,
                    "syllabus_tch": syl_tch,
                    "as_per_tt_allocated": as_per_tt,
                    "mentor_hours": mentor_cnt,
                    "library_hours": lib_cnt,
                    "seminar_hours": sem_cnt,
                })
        return summary

    def get_faculty_workload(self) -> List[Dict]:
        out = []
        for fac in self.data.faculty:
            daily = [0] * self.num_days
            sem_counts = defaultdict(int)
            secs = set()
            for sl in self.slots:
                if sl.faculty_id == fac.id:
                    daily[sl.day] += 1
                    sem_counts[sl.semester] += 1
                    secs.add(f"{sl.semester} {sl.section_label}")
            out.append({
                "faculty_id": fac.id,
                "faculty_name": fac.name,
                "home_department": fac.home_department,
                "designation": fac.designation,
                "is_common": fac.is_common,
                "sections_taught": sorted(secs),
                "daily_periods": {self.data.days[d]: daily[d] for d in range(self.num_days)},
                "max_daily_assigned": max(daily) if daily else 0,
                "max_daily_limit": fac.max_periods_per_day,
                "sem4_hours": sem_counts.get("SEM 4", 0),
                "sem6_hours": sem_counts.get("SEM 6", 0),
                "other_sem_tch": fac.other_sem_tch,
                "total_weekly_tch": sum(daily) + fac.other_sem_tch,
            })
        return out

    def get_lab_tt_view(self) -> List[Dict]:
        labs = [r for r in self.data.rooms if r.room_type == "LAB"]
        views = []
        for lab in labs:
            grid = {}
            for ext in self.data.external_lab_bookings:
                if ext.lab_id == lab.id:
                    for p in ext.periods:
                        grid[f"{ext.day}_{p}"] = {"label": ext.label, "type": "EXTERNAL", "color_hex": "#E2E8F0"}
            for sl in self.slots:
                if sl.room_id == lab.id and sl.allocation_type == "LAB":
                    s_num = "4" if "4" in sl.semester else "6"
                    grid[f"{sl.day}_{sl.period}"] = {
                        "label": f"{sl.course_code} ({s_num} {sl.section_label})",
                        "faculty": sl.faculty_name or "",
                        "type": "LAB",
                        "color_hex": sl.color_hex or "#FEF3C7",
                    }
            views.append({"lab_id": lab.id, "lab_name": lab.name, "grid": grid})
        return views

    def get_faculty_ind_tt(self) -> List[Dict]:
        disc_facs = list(self.data.faculty)
        views = []
        for fac in disc_facs:
            grid = {}
            total = 0
            for sl in self.slots:
                if sl.faculty_id == fac.id:
                    total += 1
                    grid[f"{sl.day}_{sl.period}"] = {
                        "course_code": sl.course_code,
                        "subject_name": sl.subject_name,
                        "semester": sl.semester,
                        "section_label": sl.section_label,
                        "room_name": sl.room_name or "",
                        "allocation_type": sl.allocation_type,
                        "color_hex": sl.color_hex,
                    }
            views.append({
                "faculty_id": fac.id,
                "faculty_name": fac.name,
                "designation": fac.designation,
                "total_hours": total,
                "grid": grid,
            })
        return views

    # ------------------------------------------------------------------
    # MANUAL EDITING (CLEAR, ALLOCATE/REPLACE, SWAP) WITH CLASH POPUPS
    # ------------------------------------------------------------------
    def clear_slot(self, req: ClearSlotRequest) -> Tuple[bool, Optional[ClashDetail]]:
        for idx, ex in enumerate(self.slots):
            if ex.day == req.day and ex.period == req.period and ex.section_key == req.section_key:
                if ex.locked and not req.force_unlock:
                    return False, ClashDetail(
                        clash_type="LOCKED_SLOT",
                        message=f"Cannot clear locked LAB period ({ex.course_code} {ex.subject_name}) on {self.data.days[ex.day]} Period {ex.period + 1}. Check 'Unlock Lab Slot' to override.",
                        faculty_name=ex.faculty_name,
                        existing_semester=ex.semester,
                        existing_department=ex.department,
                        existing_section=ex.section_label,
                        existing_subject=f"{ex.course_code} - {ex.subject_name}",
                        existing_day=self.data.days[ex.day],
                        existing_period=ex.period + 1,
                        existing_room=ex.room_name,
                    )
                self.slots.pop(idx)
                return True, None
        return True, None

    def manual_allocate(self, req: ManualAllocationRequest) -> Tuple[bool, Optional[ClashDetail]]:
        if not (0 <= req.day < self.num_days) or not (0 <= req.period < self.num_periods):
            return False, ClashDetail(clash_type="INVALID_INPUT", message="Day or period out of bounds.")

        meta = self.data.section_meta.get(req.section_key)
        if not meta:
            return False, ClashDetail(clash_type="INVALID_INPUT", message=f"Unknown section: {req.section_key}")

        day_name = self.data.days[req.day]
        subj = self.subject_map.get(req.subject_id) if not req.is_institutional else None
        fac = self.faculty_map.get(req.faculty_id) if req.faculty_id else None
        room = self.room_map.get(req.room_id) if req.room_id else None

        existing_in_cell = next(
            (ex for ex in self.slots if ex.day == req.day and ex.period == req.period and ex.section_key == req.section_key),
            None,
        )

        # 1. Faculty Clash across ALL semesters & sections (SEM 4 + SEM 6)
        if req.faculty_id:
            for ex in self.slots:
                if ex is existing_in_cell:
                    continue
                if ex.day == req.day and ex.period == req.period and ex.faculty_id == req.faculty_id:
                    return False, ClashDetail(
                        clash_type="FACULTY_CLASH",
                        message=(
                            f"{ex.faculty_name} is already teaching {ex.semester} {ex.section_label} "
                            f"({ex.course_code} {ex.subject_name}) on {day_name} Period {req.period + 1} ({ex.room_name or 'N/A'})."
                        ),
                        faculty_name=ex.faculty_name,
                        existing_semester=ex.semester,
                        existing_department=ex.department,
                        existing_section=f"{ex.semester} {ex.section_label}",
                        existing_subject=f"{ex.course_code} - {ex.subject_name}",
                        existing_day=day_name,
                        existing_period=req.period + 1,
                        existing_room=ex.room_name,
                    )

        # 2. Lab / Classroom Clash across ALL semesters & external bookings (IT Dept, 5/7 Sem)
        if req.room_id and room:
            if room.room_type == "LAB":
                for ext in self.data.external_lab_bookings:
                    if ext.lab_id == req.room_id and ext.day == req.day and req.period in ext.periods:
                        return False, ClashDetail(
                            clash_type="LAB_CLASH",
                            message=f"{room.name} is already reserved by {ext.label} on {day_name} Period {req.period + 1}.",
                            existing_department="External / Other Sem",
                            existing_section=ext.label,
                            existing_subject=ext.label,
                            existing_day=day_name,
                            existing_period=req.period + 1,
                            existing_room=room.name,
                        )
            for ex in self.slots:
                if ex is existing_in_cell:
                    continue
                if ex.day == req.day and ex.period == req.period and ex.room_id == req.room_id:
                    ctype = "LAB_CLASH" if room.room_type == "LAB" else "CLASSROOM_CLASH"
                    return False, ClashDetail(
                        clash_type=ctype,
                        message=(
                            f"{room.name} is already booked by {ex.semester} {ex.section_label} "
                            f"({ex.course_code} {ex.subject_name}) on {day_name} Period {req.period + 1}."
                        ),
                        faculty_name=ex.faculty_name,
                        existing_semester=ex.semester,
                        existing_department=ex.department,
                        existing_section=f"{ex.semester} {ex.section_label}",
                        existing_subject=f"{ex.course_code} - {ex.subject_name}",
                        existing_day=day_name,
                        existing_period=req.period + 1,
                        existing_room=ex.room_name,
                    )

        # 3. Section Clash
        if existing_in_cell is not None:
            if not req.replace_existing:
                return False, ClashDetail(
                    clash_type="SECTION_CLASH",
                    message=f"{meta.semester} {meta.section_label} already has {existing_in_cell.course_code} on {day_name} Period {req.period + 1}.",
                    faculty_name=existing_in_cell.faculty_name,
                    existing_semester=existing_in_cell.semester,
                    existing_department=existing_in_cell.department,
                    existing_section=f"{existing_in_cell.semester} {existing_in_cell.section_label}",
                    existing_subject=f"{existing_in_cell.course_code} - {existing_in_cell.subject_name}",
                    existing_day=day_name,
                    existing_period=req.period + 1,
                    existing_room=existing_in_cell.room_name,
                )
            if existing_in_cell.locked and not req.force_unlock:
                return False, ClashDetail(
                    clash_type="LOCKED_SLOT",
                    message=f"Locked LAB slot ({existing_in_cell.course_code}) on {day_name} Period {req.period + 1}. Check 'Unlock Lab Slot' to override.",
                    faculty_name=existing_in_cell.faculty_name,
                    existing_semester=existing_in_cell.semester,
                    existing_department=existing_in_cell.department,
                    existing_section=f"{existing_in_cell.semester} {existing_in_cell.section_label}",
                    existing_subject=f"{existing_in_cell.course_code} - {existing_in_cell.subject_name}",
                    existing_day=day_name,
                    existing_period=req.period + 1,
                    existing_room=existing_in_cell.room_name,
                )

        # 4. Faculty Daily Max 4 Periods/Day across BOTH semesters
        if req.faculty_id and fac:
            day_cnt = sum(1 for ex in self.slots if ex is not existing_in_cell and ex.day == req.day and ex.faculty_id == req.faculty_id)
            if day_cnt >= fac.max_periods_per_day:
                return False, ClashDetail(
                    clash_type="FACULTY_DAILY_LIMIT",
                    message=f"{fac.name} already has {day_cnt} teaching periods on {day_name} across SEM 4 & SEM 6 (max {fac.max_periods_per_day}/day).",
                    faculty_name=fac.name,
                    existing_department=fac.home_department,
                    existing_day=day_name,
                    existing_period=req.period + 1,
                )

        # 5. Subject TCH Limit
        if subj and subj.category != "INSTITUTIONAL":
            cur_tch = sum(1 for ex in self.slots if ex is not existing_in_cell and ex.subject_id == subj.id)
            if cur_tch >= subj.required_tch:
                return False, ClashDetail(
                    clash_type="TCH_EXCEEDED",
                    message=f"{subj.course_code} {subj.name} for {meta.semester} {meta.section_label} already reached {cur_tch}/{subj.required_tch} periods.",
                    faculty_name=fac.name if fac else None,
                    existing_semester=meta.semester,
                    existing_department=meta.department,
                    existing_section=f"{meta.semester} {meta.section_label}",
                    existing_subject=f"{subj.course_code} - {subj.name}",
                    existing_day=day_name,
                    existing_period=req.period + 1,
                )

        # 6. Strict Weekly Cap: Max 1 LIB, 1 SEM, 1 MENTOR per week per section
        inst_check_name = (req.institutional_name or req.subject_id) if req.is_institutional else (subj.name if subj and subj.category == "INSTITUTIONAL" else "")
        if inst_check_name:
            for cap_key in detect_capped_activity_keys(inst_check_name):
                existing_act = next(
                    (
                        ex for ex in self.slots
                        if ex is not existing_in_cell
                        and ex.section_key == req.section_key
                        and ex.allocation_type == "INSTITUTIONAL"
                        and cap_key in detect_capped_activity_keys(ex.subject_name + " " + ex.course_code)
                    ),
                    None,
                )
                if existing_act is not None:
                    return False, ClashDetail(
                        clash_type="ACTIVITY_WEEKLY_LIMIT",
                        message=(
                            f"{meta.semester} {meta.section_label} already has 1 {cap_key.title()} hour this week "
                            f"({self.data.days[existing_act.day]} Period {existing_act.period + 1}). Max allowed is 1/week."
                        ),
                        existing_semester=existing_act.semester,
                        existing_department=existing_act.department,
                        existing_section=f"{existing_act.semester} {existing_act.section_label}",
                        existing_subject=existing_act.subject_name,
                        existing_day=self.data.days[existing_act.day],
                        existing_period=existing_act.period + 1,
                    )

        if existing_in_cell is not None:
            self.slots.remove(existing_in_cell)

        label = req.institutional_name if req.is_institutional and req.institutional_name else (subj.name if subj else req.subject_id)
        code = label.upper()[:10] if req.is_institutional else subj.course_code
        atype = (
            "INSTITUTIONAL" if req.is_institutional
            else ("LAB" if room and room.room_type == "LAB" else subj.category)
        )

        self.slots.append(
            TimetableSlot(
                day=req.day,
                period=req.period,
                semester=meta.semester,
                department=meta.department,
                section_key=meta.section_key,
                section_label=meta.section_label,
                subject_id=req.subject_id,
                course_code=code,
                subject_name=label,
                faculty_id=req.faculty_id,
                faculty_name=fac.name if fac else (subj.faculty_name if subj else None),
                room_id=req.room_id,
                room_name=room.name if room else None,
                allocation_type=atype,
                color_hex=subj.color_hex if subj else None,
                locked=False,
            )
        )
        return True, None

    def swap_slots(self, req: SwapSlotsRequest) -> Tuple[bool, Optional[ClashDetail]]:
        if req.day1 == req.day2 and req.period1 == req.period2:
            return True, None

        s1 = next((s for s in self.slots if s.section_key == req.section_key and s.day == req.day1 and s.period == req.period1), None)
        s2 = next((s for s in self.slots if s.section_key == req.section_key and s.day == req.day2 and s.period == req.period2), None)
        if not s1 and not s2:
            return True, None

        for sl in (s1, s2):
            if sl and sl.locked and not req.force_unlock:
                return False, ClashDetail(
                    clash_type="LOCKED_SLOT",
                    message=f"Cannot swap locked LAB slot ({sl.course_code}) on {self.data.days[sl.day]} Period {sl.period + 1}. Check 'Unlock Lab Slot' to override.",
                    faculty_name=sl.faculty_name,
                    existing_semester=sl.semester,
                    existing_department=sl.department,
                    existing_section=f"{sl.semester} {sl.section_label}",
                    existing_subject=f"{sl.course_code} - {sl.subject_name}",
                    existing_day=self.data.days[sl.day],
                    existing_period=sl.period + 1,
                    existing_room=sl.room_name,
                )

        if s1:
            self.slots.remove(s1)
        if s2:
            self.slots.remove(s2)

        def _req(sl: TimetableSlot, d: int, p: int) -> ManualAllocationRequest:
            is_inst = sl.allocation_type == "INSTITUTIONAL" and sl.subject_id.startswith("INST_")
            return ManualAllocationRequest(
                day=d, period=p, section_key=sl.section_key, subject_id=sl.subject_id,
                faculty_id=sl.faculty_id, room_id=sl.room_id,
                is_institutional=is_inst, institutional_name=sl.subject_name if is_inst else None,
            )

        if s1:
            ok1, c1 = self.manual_allocate(_req(s1, req.day2, req.period2))
            if not ok1:
                self.slots.append(s1)
                if s2:
                    self.slots.append(s2)
                return False, c1

        if s2:
            ok2, c2 = self.manual_allocate(_req(s2, req.day1, req.period1))
            if not ok2:
                moved = next((s for s in self.slots if s.section_key == req.section_key and s.day == req.day2 and s.period == req.period2), None)
                if moved:
                    self.slots.remove(moved)
                if s1:
                    self.slots.append(s1)
                self.slots.append(s2)
                return False, c2

        return True, None
