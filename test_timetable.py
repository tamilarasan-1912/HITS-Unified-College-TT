import io
import json
import unittest
from collections import defaultdict
from pathlib import Path
import openpyxl
from pydantic import ValidationError
import tempfile
import shutil
import gc
from master_store import MasterStore
from fastapi.testclient import TestClient
import main
from main import app
from models import (
    InstitutionalActivityRule,
    ManualAllocationRequest,
)
from solver import CollegeTimetableEngine
from workbook_io import export_exact_styled_workbook, parse_college_workbook

DEFAULT_XLSX = Path(__file__).parent / "sample_templates" / "DISC EVEN SEM TT 2026-2027.xlsx"


class TestUnifiedCollegeTimetableSuiteV5(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw_xlsx = DEFAULT_XLSX.read_bytes()
        cls.cfg, cls.stats = parse_college_workbook(cls.raw_xlsx)
        cls.engine = CollegeTimetableEngine(cls.cfg)
        cls.result = cls.engine.generate()

    def test_01_full_workbook_parsed_both_semesters_and_solved(self):
        self.assertEqual(self.result["status"], "SUCCESS", f"Solver failed: {self.result}")
        self.assertEqual(self.stats["semesters_imported"], ["SEM 4", "SEM 6"])
        self.assertEqual(self.stats["sections_imported"], 8)
        self.assertGreaterEqual(self.stats["lab_sessions_locked"], 30)

    def test_02_zero_clashes_across_sem4_and_sem6_combined(self):
        seen_fac, seen_room, seen_sec = set(), set(), set()
        for sl in self.engine.slots:
            sk = (sl.section_key, sl.day, sl.period)
            self.assertNotIn(sk, seen_sec, f"Section clash: {sk}")
            seen_sec.add(sk)
            if sl.faculty_id:
                fk = (sl.faculty_id, sl.day, sl.period)
                self.assertNotIn(fk, seen_fac, f"Cross-semester faculty clash: {fk}")
                seen_fac.add(fk)
            if sl.room_id:
                rk = (sl.room_id, sl.day, sl.period)
                self.assertNotIn(rk, seen_room, f"Room/Lab clash: {rk}")
                seen_room.add(rk)

    def test_03_faculty_max_4_periods_per_day_combined(self):
        daily = defaultdict(int)
        for sl in self.engine.slots:
            if sl.faculty_id:
                daily[(sl.faculty_id, sl.day)] += 1
        for (fid, d), cnt in daily.items():
            limit = self.engine.faculty_map[fid].max_periods_per_day
            self.assertLessEqual(cnt, limit, f"{fid} exceeded {limit}/day on day {d}: {cnt}")

    def test_04_exact_as_per_tt_and_strict_1_lib_sem_mentor_cap(self):
        for r in self.engine.get_tch_report():
            self.assertEqual(r["allocated_tch"], r["required_tch"], f"Mismatch: {r}")

        for s in self.engine.get_section_summary():
            self.assertLessEqual(s["library_hours"], 1)
            self.assertLessEqual(s["seminar_hours"], 1)
            self.assertLessEqual(s["mentor_hours"], 1)

        for nm in ("LIB", "SEM", "MENTOR"):
            with self.assertRaises(ValidationError):
                InstitutionalActivityRule(name=nm, periods_per_week=2)

    def test_05_cross_semester_clash_popup_and_manual_swap(self):
        eng = CollegeTimetableEngine(self.cfg)
        eng.generate()

        # Cross-semester faculty clash (Dr. Christy Daniel in SEM 6 vs SEM 4 AIDS B)
        s6_slot = next(s for s in eng.slots if s.semester == "SEM 6" and s.faculty_id == "CSF145")
        s4_subj = next(s for s in self.cfg.subjects if s.section_key == "SEM 4::AIDS B" and s.faculty_id == "CSF145")
        ok, clash = eng.manual_allocate(
            ManualAllocationRequest(
                day=s6_slot.day, period=s6_slot.period, section_key="SEM 4::AIDS B",
                subject_id=s4_subj.id, faculty_id="CSF145", room_id=None, replace_existing=True
            )
        )
        self.assertFalse(ok)
        self.assertEqual(clash.clash_type, "FACULTY_CLASH")
        self.assertEqual(clash.existing_semester, "SEM 6")

        # External IT Department Lab clash in Huffman on MON P1
        busy = {s.faculty_id for s in eng.slots if s.day == 0 and s.period == 0 and s.faculty_id}
        free_fac = next(fid for fid in eng.faculty_map if fid not in busy)
        ok_lab, clash_lab = eng.manual_allocate(
            ManualAllocationRequest(
                day=0, period=0, section_key="SEM 4::AIML",
                subject_id="SEM_4_AIML__EAL51502", faculty_id=free_fac,
                room_id="LAB_HUFFMAN", replace_existing=True
            )
        )
        self.assertFalse(ok_lab)
        self.assertEqual(clash_lab.clash_type, "LAB_CLASH")
        self.assertIn("IT Department", clash_lab.message)

    def test_05_blank_engine_and_persistence_crud(self):
        blank = CollegeTimetableEngine(self.cfg)
        self.assertEqual(blank.slots, [])

        td = tempfile.mkdtemp()
        try:
            store = MasterStore(str(Path(td) / "master.sqlite3"))
            faculty = store.faculty_upsert("TEST001", "Test Faculty", "DISC", "Professor")
            self.assertEqual(faculty["name"], "Test Faculty")
            store.faculty_update("TEST001", {"active": False})
            self.assertFalse(store.faculty_get("TEST001")["active"])

            course = store.course_create({
                "course_code": "TEST5001", "name": "Test Course", "department": "DISC",
                "category": "CORE", "L": 3, "T": 0, "P": 0, "C": 3, "required_tch": 3,
            })
            self.assertEqual(store.course_get(course["id"])["course_code"], "TEST5001")
            store.save_draft("test.xlsx", '{"slots":[]}')
            self.assertEqual(store.load_draft()["workbook_name"], "test.xlsx")
            store.save_validated_timetable("test.xlsx", '{"slots":[{"valid":true}]}')
            self.assertEqual(store.load_validated_timetable()["validation_status"], "VALID")
            offering = store.offering_create({
                "course_id": course["id"], "semester": "SEM 4",
                "section_key": "SEM 4::AIDS A", "faculty_id": "TEST001",
                "required_tch": 3, "lab_id": "",
            })
            self.assertEqual(offering["faculty_id"], "TEST001")
            self.assertTrue(store.offering_deactivate(
                course["id"], "SEM 4", "SEM 4::AIDS A"
            ))
            review = store.faculty_review_upsert(
                "CSF999", "Ambiguous Faculty", "DISC", "DISC IND TT"
            )
            resolved = store.faculty_review_resolve(
                "CSF999", "APPROVED", "CSF999", "Ambiguous Faculty"
            )
            self.assertEqual(review["status"], "PENDING")
            self.assertEqual(resolved["status"], "APPROVED")
        finally:
            gc.collect()
            shutil.rmtree(td, ignore_errors=True)

    def test_06_startup_blank_reset_and_export_protection(self):
        with TestClient(app) as client:
            config = client.get("/api/config")
            self.assertEqual(config.status_code, 200)
            self.assertTrue(config.json()["blank"])
            self.assertEqual(config.json()["state"]["slots"], [])

            reset = client.post("/api/reset-default")
            self.assertEqual(reset.status_code, 200)
            self.assertEqual(reset.json()["slots"], [])

            uploaded = client.post(
                "/api/upload/workbook",
                files={"file": ("sample.xlsx", self.raw_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
            self.assertEqual(uploaded.status_code, 200, uploaded.text)
            self.assertTrue(uploaded.json()["blank"])
            self.assertEqual(uploaded.json()["state"]["slots"], [])
            client.post("/api/reset-default")

            prior_draft = main.master_store.load_draft()
            try:
                draft_state = main.engine.build_response()
                draft_state["slots"] = [self.result["slots"][0]]
                draft_state["draft_config"] = main.engine.data.model_dump()
                main.master_store.save_draft("session-isolation.xlsx", json.dumps(draft_state))
                opened = client.get("/api/drafts").json()
                draft_id = opened["draft_id"]
                client.post("/api/reset-default")
                draft_view = client.post("/api/sync-faculty", headers={"X-Draft-Id": draft_id})
                self.assertEqual(len(draft_view.json()["slots"]), 1)
                self.assertEqual(client.get("/api/config").json()["state"]["slots"], [])
            finally:
                if prior_draft:
                    main.master_store.save_draft(prior_draft["workbook_name"], prior_draft["state_json"])
                else:
                    with main.master_store._connect() as conn:
                        conn.execute("DELETE FROM timetable_drafts WHERE id=1")

            export = client.get("/api/export/exact-excel")
            self.assertEqual(export.status_code, 400)

            faculty = client.get("/api/faculty")
            courses = client.get("/api/courses")
            rooms = client.get("/api/rooms")
            self.assertEqual(faculty.status_code, 200)
            self.assertEqual(courses.status_code, 200)
            self.assertEqual(rooms.status_code, 200)

    def test_07_unassigned_faculty_does_not_block_generation(self):
        eng = CollegeTimetableEngine(self.cfg)
        generated = eng.generate()
        self.assertEqual(generated["status"], "SUCCESS")

        for subj in eng.data.subjects:
            if subj.category in ("CORE", "COMMON", "LAB"):
                subj.faculty_id = ""
                break

        regenerated = eng.generate()
        self.assertEqual(regenerated["status"], "SUCCESS", f"Solver failed: {regenerated}")
        self.assertGreater(len(eng.slots), 0)

    def test_08_pixel_exact_styled_excel_export_preserves_fonts_colors_formulas_and_ind_tt(self):
        out_bytes = export_exact_styled_workbook(
            template_xlsx_bytes=self.raw_xlsx,
            config=self.cfg,
            slots=self.engine.slots,
            tch_report=self.engine.get_tch_report(),
            drop_draft_copies=True,
        )
        wb = openpyxl.load_workbook(io.BytesIO(out_bytes), data_only=False)
        self.assertEqual(wb.sheetnames, ["SEM 4", "ClassCourse Committee Chair", "SEM 6", "Lab TT", "DISC IND TT", "Workload"])

        ws4 = wb["SEM 4"]
        self.assertEqual(ws4["A1"].value, "HINDUSTAN INSTITUTE OF TECHNOLOGY AND SCIENCE")
        self.assertEqual(ws4["B9"].font.name, "Times New Roman")
        self.assertEqual(ws4["B9"].font.size, 16.0)
        self.assertEqual(ws4["H26"].value, "=SUM(H16:H25)")
        self.assertEqual(ws4["M26"].value, "=SUM(M16:M25)")
        self.assertEqual(ws4["A14"].fill.fgColor.rgb[-6:], "00FF00")

        colored_cells = 0
        for r in range(9, 14):
            for c in (2, 3, 5, 6, 8, 9, 10):
                val = ws4.cell(r, c).value
                if val in ("ECS51007", "ECS51008", "ECS51011", "ECS51508", "EMA51007", "GLS51004", "ETP51853", "GGE51034"):
                    rgb = ws4.cell(r, c).fill.fgColor.rgb[-6:]
                    self.assertNotIn(rgb, ("000000", "FFFFFF"), f"Missing course fill on {val} at R{r}C{c}")
                    colored_cells += 1
        self.assertGreater(colored_cells, 20)

        ws6 = wb["SEM 6"]
        self.assertEqual(ws6["B9"].font.name, "Times New Roman")
        self.assertEqual(ws6["B9"].font.size, 11.0)
        self.assertEqual(ws6["M27"].value, "=SUM(M16:M26)")

        ws_ind = wb["DISC IND TT"]
        christy_cells = [
            ws_ind.cell(r, c).value
            for r in range(33, 38)
            for c in (2, 3, 5, 6, 8, 9, 10)
            if ws_ind.cell(r, c).value
        ]
        self.assertGreaterEqual(len(christy_cells), 12)


    def test_09_practical_metadata_and_lab_views(self):
        practical = [s for s in self.cfg.subjects if s.P > 0]
        self.assertGreaterEqual(len(practical), 64)
        lab_required = [s for s in practical if s.requires_lab]
        self.assertGreater(len(lab_required), 0)
        lab_slots = [sl for sl in self.engine.slots if sl.allocation_type == "LAB"]
        self.assertGreater(len(lab_slots), 0)
        for sl in lab_slots:
            self.assertTrue(sl.room_id)
            subject = self.engine.subject_map[sl.subject_id]
            self.assertEqual(sl.room_id, subject.preferred_lab_id or sl.room_id)

    def test_10_parser_ignores_unrelated_sheets_and_columns(self):
        wb = openpyxl.load_workbook(io.BytesIO(self.raw_xlsx))
        wb["SEM 4"]["AZ1"] = "Unrelated extra column"
        wb.create_sheet("Notes")["A1"] = "Unrelated sheet"
        output = io.BytesIO()
        wb.save(output)

        config, stats = parse_college_workbook(output.getvalue())

        self.assertEqual(stats["semesters_imported"], ["SEM 4", "SEM 6"])
        self.assertEqual(stats["sections_imported"], self.stats["sections_imported"])
        self.assertEqual(len(config.subjects), len(self.cfg.subjects))

    def test_11_manual_lab_assignment_updates_lab_and_faculty_views(self):
        eng = CollegeTimetableEngine(self.cfg)
        eng.generate()
        candidates = [
            subject for subject in eng.data.subjects
            if subject.P > 0 and subject.requires_lab
        ]
        allocated = None
        for subject in candidates:
            for slot in eng.slots:
                if slot.subject_id != subject.id or slot.allocation_type == "LAB" or slot.locked:
                    continue
                lab = next(
                    (room for room in eng.data.rooms if room.room_type == "LAB"
                     and not any(existing is not slot and existing.day == slot.day
                                 and existing.period == slot.period and existing.room_id == room.id
                                 for existing in eng.slots)),
                    None,
                )
                if not lab:
                    continue
                ok, _ = eng.manual_allocate(ManualAllocationRequest(
                    day=slot.day, period=slot.period, section_key=slot.section_key,
                    subject_id=subject.id, faculty_id=subject.faculty_id or None,
                    room_id=lab.id, replace_existing=True,
                ))
                if ok:
                    allocated = (subject, slot, lab)
                    break
            if allocated:
                break

        self.assertIsNotNone(allocated, "Expected one clash-free practical period to move into a lab.")
        subject, original_slot, lab = allocated
        updated = next(
            slot for slot in eng.slots
            if slot.section_key == original_slot.section_key
            and slot.day == original_slot.day and slot.period == original_slot.period
        )
        self.assertEqual(updated.allocation_type, "LAB")
        self.assertEqual(updated.room_id, lab.id)
        self.assertIn(
            f"{original_slot.day}_{original_slot.period}",
            next(view for view in eng.get_lab_tt_view() if view["lab_id"] == lab.id)["grid"],
        )
        if updated.faculty_id:
            faculty_view = next(
                view for view in eng.get_faculty_ind_tt()
                if view["faculty_id"] == updated.faculty_id
            )
            self.assertIn(f"{updated.day}_{updated.period}", faculty_view["grid"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
