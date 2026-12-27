"""SQLite helpers for WAL-safe, schema-tolerant conversation_summaries.db sync."""

import os
import sqlite3
from modules.config import SUMMARIES_DB

FTS_COLUMNS = (
    "conversation_id",
    "chunk_index",
    "chunk_first_step",
    "chunk_last_step",
    "last_modified_time",
    "step_count",
    "last_step_created_at",
    "archived",
    "user_step_byte_offsets",
    "agent_step_byte_offsets",
    "title",
    "workspace",
    "project",
    "user_body",
    "agent_body",
)
FTS_COLS_SQL = ", ".join(FTS_COLUMNS)
FTS_PLACEHOLDERS = ",".join(["?"] * len(FTS_COLUMNS))


def _table_exists(cursor, table_name):
    cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
        (table_name,),
    )
    return cursor.fetchone() is not None


def _get_table_columns(cursor, table_name):
    cursor.execute(f"PRAGMA table_info({table_name})")
    return [row[1] for row in cursor.fetchall()]


def _normalize_summary_row(cols, row_list):
    """Ensure status and last_user_input_time are valid so agy lists the session."""
    if "status" in cols:
        idx_st = cols.index("status")
        if not row_list[idx_st]:
            row_list[idx_st] = "CASCADE_RUN_STATUS_IDLE"

    if "last_user_input_time" in cols and "last_modified_time" in cols:
        idx_luit = cols.index("last_user_input_time")
        idx_lmt = cols.index("last_modified_time")
        if not row_list[idx_luit] or str(row_list[idx_luit]).startswith("0001-01-01"):
            row_list[idx_luit] = row_list[idx_lmt]

    return row_list


def _should_replace_row(dst_row, src_row, common_cols):
    """Prefer the row with newer last_modified_time, falling back to higher step_count."""
    if dst_row is None:
        return True
    if "last_modified_time" in common_cols:
        idx = common_cols.index("last_modified_time")
        dst_ts = str(dst_row[idx] or "")
        src_ts = str(src_row[idx] or "")
        if src_ts > dst_ts:
            return True
        if src_ts < dst_ts:
            return False
    if "step_count" in common_cols:
        idx = common_cols.index("step_count")
        dst_steps = int(dst_row[idx] or 0)
        src_steps = int(src_row[idx] or 0)
        if src_steps >= dst_steps:
            return True
        return False
    return True


def get_db_titles(db_path=SUMMARIES_DB):
    """Return a mapping of conversation_id -> {'title': title, 'preview': preview}."""
    titles = {}
    if not os.path.exists(db_path):
        return titles
    conn = None
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        c = conn.cursor()
        c.execute("SELECT conversation_id, title, preview FROM conversation_summaries")
        for cid, title, preview in c.fetchall():
            if cid:
                titles[cid] = {
                    "title": (title or "").strip(),
                    "preview": (preview or "").strip(),
                }
    except Exception:
        pass
    finally:
        if conn:
            conn.close()
    return titles


def export_db_snapshot(db_path, output_path):
    """Create a WAL-safe consistent snapshot of db_path using SQLite backup API."""
    if not os.path.exists(db_path):
        return False
    if os.path.exists(output_path):
        os.remove(output_path)
    conn_src = None
    conn_dst = None
    try:
        conn_src = sqlite3.connect(db_path, timeout=10)
        conn_dst = sqlite3.connect(output_path)
        conn_src.backup(conn_dst)
        conn_dst.commit()
        return True
    except Exception as e:
        print(f"Warning: Failed to snapshot {db_path}: {e}")
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass
        return False
    finally:
        if conn_dst:
            conn_dst.close()
        if conn_src:
            conn_src.close()


def merge_db_snapshot(db_path, input_path, target_id=None, skip_id=None):
    """Merge conversation_summaries, conversations_fts, and conversation_parents from input_path into db_path.

    Uses column intersection so differing agy schema versions merge cleanly without losing local rows.
    If target_id is given, merges only that conversation. If skip_id is given, skips that conversation.
    """
    if not os.path.exists(input_path):
        return False
    if not os.path.exists(db_path):
        # No destination DB yet: copy snapshot directly
        return export_db_snapshot(input_path, db_path)

    conn_dst = None
    conn_src = None
    try:
        conn_dst = sqlite3.connect(db_path, timeout=10)
        conn_src = sqlite3.connect(input_path, timeout=10)
        c_dst = conn_dst.cursor()
        c_src = conn_src.cursor()

        if not _table_exists(c_src, "conversation_summaries") or not _table_exists(
            c_dst, "conversation_summaries"
        ):
            return False

        src_cols = _get_table_columns(c_src, "conversation_summaries")
        dst_cols = _get_table_columns(c_dst, "conversation_summaries")
        common_cols = [col for col in src_cols if col in dst_cols]
        if "conversation_id" not in common_cols:
            return False

        cols_sql = ",".join(common_cols)
        placeholders = ",".join(["?"] * len(common_cols))
        cid_idx = common_cols.index("conversation_id")

        if target_id:
            c_src.execute(
                f"SELECT {cols_sql} FROM conversation_summaries WHERE conversation_id = ?",
                (target_id,),
            )
        else:
            c_src.execute(f"SELECT {cols_sql} FROM conversation_summaries")
        src_rows = c_src.fetchall()

        merged_cids = set()
        for row in src_rows:
            cid = row[cid_idx]
            if not cid or (skip_id and cid == skip_id):
                continue
            c_dst.execute(
                f"SELECT {cols_sql} FROM conversation_summaries WHERE conversation_id = ?",
                (cid,),
            )
            dst_row = c_dst.fetchone()
            row_list = _normalize_summary_row(common_cols, list(row))
            if _should_replace_row(dst_row, row_list, common_cols):
                c_dst.execute(
                    f"INSERT OR REPLACE INTO conversation_summaries ({cols_sql}) VALUES ({placeholders})",
                    row_list,
                )
                merged_cids.add(cid)

        # Merge FTS rows for conversations that were added/updated (or target_id)
        fts_table_src = "fts_export" if _table_exists(c_src, "fts_export") else "conversations_fts"
        if _table_exists(c_src, fts_table_src) and _table_exists(c_dst, "conversations_fts"):
            for cid in merged_cids:
                try:
                    c_src.execute(
                        f"SELECT {FTS_COLS_SQL} FROM {fts_table_src} WHERE conversation_id = ?",
                        (cid,),
                    )
                    fts_rows = c_src.fetchall()
                    if fts_rows:
                        c_dst.execute(
                            "DELETE FROM conversations_fts WHERE conversation_id = ?",
                            (cid,),
                        )
                        c_dst.executemany(
                            f"INSERT INTO conversations_fts VALUES ({FTS_PLACEHOLDERS})",
                            fts_rows,
                        )
                except Exception as e:
                    print(f"Warning: Failed to merge FTS for {cid}: {e}")

        # Merge conversation_parents if present in both DBs
        if _table_exists(c_src, "conversation_parents") and _table_exists(
            c_dst, "conversation_parents"
        ):
            try:
                if target_id:
                    c_src.execute(
                        "SELECT conversation_id, parent_id FROM conversation_parents WHERE conversation_id = ?",
                        (target_id,),
                    )
                else:
                    c_src.execute(
                        "SELECT conversation_id, parent_id FROM conversation_parents"
                    )
                for cid, parent_id in c_src.fetchall():
                    if not cid or (skip_id and cid == skip_id):
                        continue
                    c_dst.execute(
                        "INSERT OR REPLACE INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
                        (cid, parent_id),
                    )
            except Exception as e:
                print(f"Warning: Failed to merge conversation_parents: {e}")

        conn_dst.commit()
        return True
    except Exception as e:
        print(f"Warning: Failed to merge DB summary from {input_path}: {e}")
        return False
    finally:
        if conn_dst:
            conn_dst.close()
        if conn_src:
            conn_src.close()


def export_conversation_row(db_path, target_id, output_path):
    """Export conversation_summaries, conversations_fts, and conversation_parents for target_id."""
    if not os.path.exists(db_path):
        return False
    conn_src = None
    conn_dst = None
    try:
        conn_src = sqlite3.connect(db_path, timeout=10)
        c_src = conn_src.cursor()

        if not _table_exists(c_src, "conversation_summaries"):
            return False

        c_src.execute(
            "SELECT * FROM conversation_summaries WHERE conversation_id = ?",
            (target_id,),
        )
        row_cs = c_src.fetchone()
        if not row_cs:
            return False

        cols_cs = [d[0] for d in c_src.description]
        cols_sql = ",".join(cols_cs)
        placeholders_cs = ",".join(["?"] * len(cols_cs))

        if os.path.exists(output_path):
            os.remove(output_path)

        conn_dst = sqlite3.connect(output_path)
        c_dst = conn_dst.cursor()

        c_dst.execute(f"CREATE TABLE conversation_summaries ({cols_sql})")
        c_dst.execute(
            f"INSERT INTO conversation_summaries VALUES ({placeholders_cs})", row_cs
        )

        # Export FTS rows if available
        if _table_exists(c_src, "conversations_fts"):
            try:
                c_src.execute(
                    f"SELECT {FTS_COLS_SQL} FROM conversations_fts WHERE conversation_id = ?",
                    (target_id,),
                )
                rows_fts = c_src.fetchall()
                if rows_fts:
                    c_dst.execute(f"CREATE TABLE fts_export ({FTS_COLS_SQL})")
                    c_dst.executemany(
                        f"INSERT INTO fts_export VALUES ({FTS_PLACEHOLDERS})",
                        rows_fts,
                    )
            except Exception:
                pass

        # Export conversation_parents if available
        if _table_exists(c_src, "conversation_parents"):
            try:
                c_src.execute(
                    "SELECT conversation_id, parent_id FROM conversation_parents WHERE conversation_id = ?",
                    (target_id,),
                )
                parent_rows = c_src.fetchall()
                if parent_rows:
                    c_dst.execute(
                        "CREATE TABLE conversation_parents (conversation_id, parent_id)"
                    )
                    c_dst.executemany(
                        "INSERT INTO conversation_parents VALUES (?, ?)",
                        parent_rows,
                    )
            except Exception:
                pass

        conn_dst.commit()
        return True
    except Exception as e:
        print(f"Warning: Failed to export DB summary for {target_id}: {e}")
        return False
    finally:
        if conn_dst:
            conn_dst.close()
        if conn_src:
            conn_src.close()


def import_conversation_row(db_path, input_path, target_id):
    """Import conversation_summaries, conversations_fts, and conversation_parents for target_id."""
    return merge_db_snapshot(db_path, input_path, target_id=target_id)
