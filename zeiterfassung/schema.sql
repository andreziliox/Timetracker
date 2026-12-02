CREATE TABLE employees (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            badge_id TEXT UNIQUE,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            soll_hours REAL NOT NULL DEFAULT 8.0,
            soll_monday REAL NOT NULL DEFAULT 8.0,
            soll_tuesday REAL NOT NULL DEFAULT 8.0,
            soll_wednesday REAL NOT NULL DEFAULT 8.0,
            soll_thursday REAL NOT NULL DEFAULT 8.0,
            soll_friday REAL NOT NULL DEFAULT 8.0
        , slug TEXT);
CREATE TABLE sqlite_sequence(name,seq);
CREATE TABLE bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_id INTEGER,
            action TEXT NOT NULL,
            source TEXT NOT NULL,
            created_at TEXT NOT NULL, note TEXT,
            FOREIGN KEY(employee_id) REFERENCES employees(id)
        );
CREATE TABLE kiosk_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            state TEXT NOT NULL,
            employee_id INTEGER,
            employee_name TEXT,
            badge_id TEXT,
            updated_at TEXT NOT NULL
        , refresh_requested INTEGER NOT NULL DEFAULT 0);
CREATE TABLE absences (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_id INTEGER NOT NULL,
            absence_type TEXT NOT NULL,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            note TEXT,
            created_at TEXT NOT NULL, half_day TEXT NOT NULL DEFAULT 'full',
            FOREIGN KEY(employee_id) REFERENCES employees(id)
        );
CREATE TABLE time_corrections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_id INTEGER NOT NULL,
            work_date TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            break_minutes INTEGER NOT NULL DEFAULT 0,
            note TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(employee_id) REFERENCES employees(id)
        );
CREATE TABLE change_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_id INTEGER,
            employee_name TEXT,
            action TEXT NOT NULL,
            target_table TEXT,
            target_id INTEGER,
            old_value TEXT,
            new_value TEXT,
            note TEXT,
            created_at TEXT NOT NULL
        );
CREATE UNIQUE INDEX idx_employees_slug ON employees(slug);
CREATE TABLE settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
