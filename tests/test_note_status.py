"""Schema v18 (note dismissal) and per-user isolation of the note status."""

from __future__ import annotations

import sqlite3

from jfyi.database import Database


def test_v17_database_gains_dismissed_at_and_keeps_notes(tmp_path):
    path = tmp_path / "jfyi.db"
    db = Database(path)
    db.create_user("dev@example.com")
    note_id = db.add_note(1, "Prefers small functions")
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE profile_notes DROP COLUMN dismissed_at")
    conn.execute("PRAGMA user_version = 17")
    conn.commit()
    conn.close()

    notes = Database(path).get_notes(1)
    assert [(n["id"], n["status"]) for n in notes] == [(note_id, "new")]
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == Database.SCHEMA_VERSION
    conn.close()


def test_dismiss_ignores_other_users_notes(tmp_path):
    db = Database(tmp_path / "jfyi.db")
    user = db.create_user("dev@example.com")
    other = db.create_user("other@example.com", "Other")
    note_id = db.add_note(other, "Not yours")
    assert db.set_notes_dismissed(user, [note_id]) == 0
    assert db.get_notes(other)[0]["status"] == "new"


def test_rule_built_on_a_dismissed_note_takes_it_back_into_use(tmp_path):
    db = Database(tmp_path / "jfyi.db")
    user = db.create_user("dev@example.com")
    note_id = db.add_note(user, "Prefers small functions")
    db.set_notes_dismissed(user, [note_id])
    db.add_rule(user, "Keep functions small", source_note_ids=[note_id])
    assert db.get_notes(user)[0]["status"] == "used"
