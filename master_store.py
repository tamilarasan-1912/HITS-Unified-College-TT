import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        try:
            super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()
        return False


class MasterStore:
    def __init__(self, db_path: str = "timetable_master.sqlite3"):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, factory=ClosingConnection)
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS faculty (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    department TEXT NOT NULL DEFAULT '',
                    designation TEXT NOT NULL DEFAULT '',
                    active INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS courses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    course_code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    department TEXT NOT NULL DEFAULT 'DISC',
                    category TEXT NOT NULL DEFAULT 'CORE',
                    l INTEGER NOT NULL DEFAULT 0,
                    t INTEGER NOT NULL DEFAULT 0,
                    p INTEGER NOT NULL DEFAULT 0,
                    c INTEGER NOT NULL DEFAULT 0,
                    required_tch INTEGER NOT NULL DEFAULT 1,
                    active INTEGER NOT NULL DEFAULT 1,
                    UNIQUE(course_code)
                );
                CREATE TABLE IF NOT EXISTS timetable_drafts (
                    id INTEGER PRIMARY KEY,
                    workbook_name TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS course_offerings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    course_id INTEGER NOT NULL,
                    semester TEXT NOT NULL,
                    section_key TEXT NOT NULL,
                    faculty_id TEXT NOT NULL DEFAULT '',
                    required_tch INTEGER NOT NULL DEFAULT 1,
                    lab_id TEXT NOT NULL DEFAULT '',
                    active INTEGER NOT NULL DEFAULT 1,
                    UNIQUE(course_id,semester,section_key)
                );
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    details TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS import_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT NOT NULL,
                    review_json TEXT NOT NULL,
                    confirmed INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS saved_timetables (
                    id INTEGER PRIMARY KEY,
                    workbook_name TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    validation_status TEXT NOT NULL DEFAULT 'PENDING',
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS rooms (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    room_type TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS faculty_review (
                    candidate_id TEXT PRIMARY KEY,
                    candidate_name TEXT NOT NULL,
                    department TEXT NOT NULL DEFAULT '',
                    source_sheet TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    employee_code TEXT NOT NULL DEFAULT '',
                    resolved_name TEXT NOT NULL DEFAULT ''
                );
                """
            )
            existing = {row[1] for row in conn.execute("PRAGMA table_info(course_offerings)").fetchall()}
            for column, ddl in {
                "practical_tch": "INTEGER NOT NULL DEFAULT 0",
                "theory_tch": "INTEGER NOT NULL DEFAULT 0",
                "requires_lab": "INTEGER NOT NULL DEFAULT 0",
                "eligible_lab_ids": "TEXT NOT NULL DEFAULT ''",
                "preferred_lab_id": "TEXT NOT NULL DEFAULT ''",
                "lab_block_length": "INTEGER NOT NULL DEFAULT 2",
                "lab_review_status": "TEXT NOT NULL DEFAULT 'NOT_REQUIRED'",
            }.items():
                if column not in existing:
                    conn.execute(f"ALTER TABLE course_offerings ADD COLUMN {column} {ddl}")

    def faculty_list(self, include_inactive: bool = False) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM faculty"
        if not include_inactive:
            sql += " WHERE active = 1"
        sql += " ORDER BY name COLLATE NOCASE"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql).fetchall()]

    def faculty_upsert(self, faculty_id: str, name: str, department: str = "", designation: str = "") -> Dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO faculty(id, name, department, designation, active)
                   VALUES (?, ?, ?, ?, 1)
                   ON CONFLICT(id) DO UPDATE SET
                   name=excluded.name, department=excluded.department,
                   designation=excluded.designation, active=1""",
                (faculty_id, name, department, designation),
            )
            return dict(conn.execute("SELECT * FROM faculty WHERE id=?", (faculty_id,)).fetchone())

    def faculty_update(self, faculty_id: str, values: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        allowed = {"name": "name", "department": "department", "designation": "designation", "active": "active"}
        sets = []
        params: List[Any] = []
        for key, column in allowed.items():
            if key in values and values[key] is not None:
                sets.append(f"{column}=?")
                params.append(int(values[key]) if key == "active" else values[key])
        if not sets:
            return self.faculty_get(faculty_id)
        params.append(faculty_id)
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE faculty SET {','.join(sets)} WHERE id=?", params)
            if cur.rowcount == 0:
                return None
            return dict(conn.execute("SELECT * FROM faculty WHERE id=?", (faculty_id,)).fetchone())

    def faculty_get(self, faculty_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM faculty WHERE id=?", (faculty_id,)).fetchone()
            return dict(row) if row else None

    def courses(self, search: str = "") -> List[Dict[str, Any]]:
        sql = "SELECT * FROM courses WHERE active=1"
        params = ()
        if search.strip():
            sql += " AND (course_code LIKE ? OR name LIKE ?)"
            term = f"%{search.strip()}%"
            params = (term, term)
        sql += " ORDER BY course_code"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def course_create(self, values: Dict[str, Any]) -> Dict[str, Any]:
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO courses(course_code,name,department,category,l,t,p,c,required_tch,active)
                   VALUES(?,?,?,?,?,?,?,?,?,1)""",
                (
                    values["course_code"].strip().upper(), values["name"].strip(),
                    values["department"], values["category"], values["L"], values["T"],
                    values["P"], values["C"], values["required_tch"],
                ),
            )
            return dict(conn.execute("SELECT * FROM courses WHERE id=?", (cur.lastrowid,)).fetchone())

    def course_update(self, course_id: int, values: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        columns = {
            "course_code": "course_code", "name": "name", "department": "department",
            "category": "category", "L": "l", "T": "t", "P": "p", "C": "c",
            "required_tch": "required_tch", "active": "active",
        }
        sets = []
        params: List[Any] = []
        for key, column in columns.items():
            if key in values and values[key] is not None:
                value = values[key]
                if key == "course_code":
                    value = value.strip().upper()
                if key == "active":
                    value = int(value)
                sets.append(f"{column}=?")
                params.append(value)
        if not sets:
            return self.course_get(course_id)
        params.append(course_id)
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE courses SET {','.join(sets)} WHERE id=?", params)
            if cur.rowcount == 0:
                return None
            return dict(conn.execute("SELECT * FROM courses WHERE id=?", (course_id,)).fetchone())

    def course_get(self, course_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM courses WHERE id=?", (course_id,)).fetchone()
            return dict(row) if row else None

    def course_get_by_code(self, course_code: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM courses WHERE course_code=?",
                (course_code.upper(),),
            ).fetchone()
            return dict(row) if row else None

    def save_draft(self, workbook_name: str, state_json: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO timetable_drafts(id,workbook_name,state_json,updated_at)
                   VALUES(1,?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(id) DO UPDATE SET
                   workbook_name=excluded.workbook_name,
                   state_json=excluded.state_json,
                   updated_at=CURRENT_TIMESTAMP""",
                (workbook_name, state_json),
            )

    def load_draft(self) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM timetable_drafts WHERE id=1").fetchone()
            return dict(row) if row else None

    def audit(self, event_type: str, details: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO audit_events(event_type,details) VALUES(?,?)",
                (event_type, details),
            )

    def offering_create(self, values: Dict[str, Any]) -> Dict[str, Any]:
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO course_offerings(
                   course_id,semester,section_key,faculty_id,required_tch,lab_id,active,
                   practical_tch,theory_tch,requires_lab,eligible_lab_ids,preferred_lab_id,
                   lab_block_length,lab_review_status)
                   VALUES(?,?,?,?,?,?,1,?,?,?,?,?,?,?)
                   ON CONFLICT(course_id,semester,section_key) DO UPDATE SET
                   faculty_id=excluded.faculty_id,required_tch=excluded.required_tch,
                   lab_id=excluded.lab_id,active=1,
                   practical_tch=excluded.practical_tch,theory_tch=excluded.theory_tch,
                   requires_lab=excluded.requires_lab,eligible_lab_ids=excluded.eligible_lab_ids,
                   preferred_lab_id=excluded.preferred_lab_id,
                   lab_block_length=excluded.lab_block_length,
                   lab_review_status=excluded.lab_review_status""",
                (
                    values["course_id"], values["semester"], values["section_key"],
                    values.get("faculty_id", ""), values["required_tch"], values.get("lab_id", ""),
                    values.get("practical_tch", 0), values.get("theory_tch", 0),
                    int(values.get("requires_lab", False)),
                    ",".join(values.get("eligible_lab_ids", [])),
                    values.get("preferred_lab_id", values.get("lab_id", "")),
                    values.get("lab_block_length", 2),
                    values.get("lab_review_status", "NOT_REQUIRED"),
                ),
            )
            row = conn.execute(
                "SELECT * FROM course_offerings WHERE course_id=? AND semester=? AND section_key=?",
                (values["course_id"], values["semester"], values["section_key"]),
            ).fetchone()
            return dict(row)

    def offerings(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT o.*, c.course_code,c.name,c.category,c.department,c.l,c.t,c.p,c.c
                   FROM course_offerings o JOIN courses c ON c.id=o.course_id
                   WHERE o.active=1 ORDER BY o.semester,o.section_key,c.course_code"""
            ).fetchall()
            return [dict(r) for r in rows]

    def offering_deactivate(self, course_id: int, semester: str, section_key: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                """UPDATE course_offerings SET active=0
                   WHERE course_id=? AND semester=? AND section_key=?""",
                (course_id, semester, section_key),
            )
            return cur.rowcount > 0

    def record_import_review(self, filename: str, review_json: str, confirmed: bool = False) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO import_history(filename,review_json,confirmed) VALUES(?,?,?)",
                (filename, review_json, int(confirmed)),
            )
            return cur.lastrowid

    def save_validated_timetable(self, workbook_name: str, state_json: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO saved_timetables(id,workbook_name,state_json,validation_status,updated_at)
                   VALUES(1,?,?, 'VALID', CURRENT_TIMESTAMP)
                   ON CONFLICT(id) DO UPDATE SET
                   workbook_name=excluded.workbook_name,
                   state_json=excluded.state_json,
                   validation_status='VALID',
                   updated_at=CURRENT_TIMESTAMP""",
                (workbook_name, state_json),
            )

    def load_validated_timetable(self) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM saved_timetables WHERE id=1 AND validation_status='VALID'"
            ).fetchone()
            return dict(row) if row else None

    def room_upsert(self, room_id: str, name: str, room_type: str) -> Dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO rooms(id,name,room_type,active)
                   VALUES(?,?,?,1)
                   ON CONFLICT(id) DO UPDATE SET
                   name=excluded.name,room_type=excluded.room_type,active=1""",
                (room_id, name, room_type),
            )
            return dict(conn.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone())

    def rooms(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM rooms WHERE active=1 ORDER BY name"
            ).fetchall()]

    def faculty_review_upsert(
        self,
        candidate_id: str,
        candidate_name: str,
        department: str = "",
        source_sheet: str = "",
        status: str = "PENDING",
    ) -> Dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO faculty_review(candidate_id,candidate_name,department,source_sheet,status)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(candidate_id) DO UPDATE SET
                   candidate_name=excluded.candidate_name,
                   department=excluded.department,
                   source_sheet=excluded.source_sheet""",
                (candidate_id, candidate_name, department, source_sheet, status),
            )
            return dict(conn.execute(
                "SELECT * FROM faculty_review WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone())

    def faculty_review_list(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM faculty_review ORDER BY candidate_name COLLATE NOCASE"
            ).fetchall()]

    def faculty_review_resolve(
        self,
        candidate_id: str,
        status: str,
        employee_code: str = "",
        resolved_name: str = "",
    ) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            cur = conn.execute(
                """UPDATE faculty_review SET status=?,employee_code=?,resolved_name=?
                   WHERE candidate_id=?""",
                (status, employee_code.strip().upper(), resolved_name.strip(), candidate_id),
            )
            if cur.rowcount == 0:
                return None
            return dict(conn.execute(
                "SELECT * FROM faculty_review WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone())
