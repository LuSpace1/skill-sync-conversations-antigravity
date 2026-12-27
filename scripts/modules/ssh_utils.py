"""SSH operations: connection, WSL detection, file transfer via tar."""

import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile

from modules.config import SSH_TIMEOUT, REMOTE_TMP, BASE_DIR, SUMMARIES_DB
from modules.db_sync import (
    export_conversation_row,
    export_db_snapshot,
    import_conversation_row,
    merge_db_snapshot,
)

# Active SSH binary ("ssh" by default, falls back to "ssh.exe" on WSL if needed)
_SSH_BIN = "ssh"


def _is_wsl_local():
    """Return True if running inside WSL."""
    if os.path.exists("/proc/sys/fs/interop"):
        return True
    try:
        with open("/proc/version", encoding="utf-8") as f:
            ver = f.read().lower()
            return "microsoft" in ver or "wsl" in ver
    except OSError:
        return False


def _select_ssh_bin(host):
    """Pick 'ssh' or (on WSL) fall back to 'ssh.exe' when mDNS/.local resolution fails."""
    global _SSH_BIN
    _SSH_BIN = "ssh"
    if not _is_wsl_local() or not shutil.which("ssh.exe"):
        return _SSH_BIN
    try:
        r = subprocess.run(
            ["ssh", "-o", f"ConnectTimeout={SSH_TIMEOUT}", "-o", "BatchMode=yes", host, "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=False,
        )
        if r.returncode == 0:
            return _SSH_BIN
        err = r.stderr.decode(errors="replace").lower()
        if "could not resolve hostname" in err or "name or service not known" in err:
            _SSH_BIN = "ssh.exe"
    except Exception:
        pass
    return _SSH_BIN


# Encode a Python snippet to run safely over SSH/WSL/PowerShell without single-quote issues
def _python_b64_cmd(python_code):
    encoded = base64.b64encode(python_code.encode("utf-8")).decode("ascii")
    return f'python3 -c "import base64,sys; exec(base64.b64decode(sys.argv[1]).decode())" {encoded}'


# Detect if remote host uses WSL by running wsl --status
def detect_wsl(host):
    """Detect if remote host uses WSL by running wsl --status."""
    ssh_bin = _select_ssh_bin(host)
    try:
        r = subprocess.run(
            [ssh_bin, "-o", f"ConnectTimeout={SSH_TIMEOUT}", "-o", "BatchMode=yes", host, "wsl --status"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        return r.returncode == 0
    except Exception:
        return False


# Check SSH connection with timeout and optional WSL prefix
def verify_ssh(host, use_wsl):
    """Check SSH connection with timeout and optional WSL prefix."""
    ssh_bin = _SSH_BIN
    try:
        print(f"Checking SSH connection to {host} (via {ssh_bin})...")
        if use_wsl:
            cmd = [ssh_bin, "-o", f"ConnectTimeout={SSH_TIMEOUT}", host, "wsl -e bash -c true"]
        else:
            cmd = [ssh_bin, "-o", f"ConnectTimeout={SSH_TIMEOUT}", host, "true"]
        subprocess.run(
            cmd,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )
        print("SSH connection successful.\n")
        return True
    except (subprocess.CalledProcessError, Exception):
        print(f"  Could not connect to '{host}'.")
        return False


# Build SSH argument list with optional WSL prefix
def build_ssh_cmd(host, use_wsl, remote_command):
    """Build SSH argument list with optional WSL prefix."""
    cmd = [_SSH_BIN, host]
    if use_wsl:
        cmd.append(f"wsl -e bash -c {shlex.quote(remote_command)}")
    else:
        cmd.append(remote_command)
    return cmd


# Remove temp file ignoring errors
def _cleanup_temp(path):
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


# Download remote history.jsonl to temp file and return list of entries
def download_remote_history(host, use_wsl):
    """Download remote history.jsonl to temp file and return list of entries."""
    cmd = build_ssh_cmd(host, use_wsl, "cat ~/.gemini/antigravity-cli/history.jsonl")
    try:
        with open(REMOTE_TMP, "w") as f:
            subprocess.run(cmd, stdout=f, stderr=subprocess.PIPE, check=True)
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode(errors="replace").strip()
        if "No such file or directory" in err:
            print(
                "Warning: Remote history not found. Starting with empty remote history."
            )
            _cleanup_temp(REMOTE_TMP)
            return []
        print(f"Error: Could not fetch remote history - {err}")
        _cleanup_temp(REMOTE_TMP)
        sys.exit(1)

    lines = []
    try:
        with open(REMOTE_TMP, encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if stripped:
                    data = json.loads(stripped)
                    if isinstance(data, dict) and "timestamp" in data:
                        lines.append(data)
    except FileNotFoundError:
        pass

    _cleanup_temp(REMOTE_TMP)
    return lines


# Scan remote conversations/, brain/, annotations/ and summaries DB, return set of UUIDs
def scan_remote_conversations(host, use_wsl):
    """Scan remote conversations/, brain/, annotations/ and summaries DB, return set of UUIDs."""
    script = """
import os, sqlite3
basedir = os.path.expanduser('~/.gemini/antigravity-cli')
found = set()
for root in ('conversations', 'brain', 'annotations'):
    p = os.path.join(basedir, root)
    if os.path.isdir(p):
        for f in os.listdir(p):
            name = f.split('.')[0]
            if len(name) == 36 and name.replace('-', '').isalnum():
                found.add(name)
db = os.path.join(basedir, 'conversation_summaries.db')
if os.path.exists(db):
    conn = None
    try:
        conn = sqlite3.connect(db, timeout=5)
        c = conn.cursor()
        c.execute('SELECT conversation_id FROM conversation_summaries')
        for r in c.fetchall():
            if r[0] and len(r[0]) == 36:
                found.add(r[0])
    except Exception:
        pass
    finally:
        if conn:
            conn.close()
for n in sorted(found):
    print(n)
"""
    cmd = build_ssh_cmd(host, use_wsl, _python_b64_cmd(script))
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        uuids = set()
        for line in r.stdout.splitlines():
            stripped = line.strip()
            if re.match(r"^[a-fA-F0-9-]{36}$", stripped):
                uuids.add(stripped)
        return uuids
    except Exception:
        return set()


# Shared remote SQLite merge snippet (Python 3.8+ compatible, no nested f-string quotes)
_REMOTE_MERGE_SNIPPET = """
def _table_exists(cur, name):
    cur.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (name,))
    return cur.fetchone() is not None

def _merge_summaries(dst_db, exp_db, target_id=None, skip_id=None):
    if not os.path.exists(exp_db):
        return
    if not os.path.exists(dst_db):
        c_src = sqlite3.connect(exp_db, timeout=10)
        c_dst = sqlite3.connect(dst_db)
        c_src.backup(c_dst)
        c_dst.commit()
        c_dst.close()
        c_src.close()
        return
    conn_dst = sqlite3.connect(dst_db, timeout=10)
    conn_src = sqlite3.connect(exp_db, timeout=10)
    try:
        c_dst = conn_dst.cursor()
        c_src = conn_src.cursor()
        if not _table_exists(c_src, 'conversation_summaries') or not _table_exists(c_dst, 'conversation_summaries'):
            return
        c_src.execute('PRAGMA table_info(conversation_summaries)')
        src_cols = [r[1] for r in c_src.fetchall()]
        c_dst.execute('PRAGMA table_info(conversation_summaries)')
        dst_cols = [r[1] for r in c_dst.fetchall()]
        common = [col for col in src_cols if col in dst_cols]
        if 'conversation_id' not in common:
            return
        cols_sql = ','.join(common)
        ph = ','.join(['?'] * len(common))
        cid_idx = common.index('conversation_id')
        if target_id:
            c_src.execute('SELECT ' + cols_sql + ' FROM conversation_summaries WHERE conversation_id=?', (target_id,))
        else:
            c_src.execute('SELECT ' + cols_sql + ' FROM conversation_summaries')
        merged = set()
        for row in c_src.fetchall():
            cid = row[cid_idx]
            if not cid or (skip_id and cid == skip_id):
                continue
            c_dst.execute('SELECT ' + cols_sql + ' FROM conversation_summaries WHERE conversation_id=?', (cid,))
            dst_row = c_dst.fetchone()
            row_l = list(row)
            if 'status' in common:
                idx_s = common.index('status')
                if not row_l[idx_s]:
                    row_l[idx_s] = 'CASCADE_RUN_STATUS_IDLE'
            if 'last_user_input_time' in common and 'last_modified_time' in common:
                idx_u = common.index('last_user_input_time')
                idx_m = common.index('last_modified_time')
                if not row_l[idx_u] or str(row_l[idx_u]).startswith('0001-01-01'):
                    row_l[idx_u] = row_l[idx_m]
            replace = dst_row is None
            if not replace and 'last_modified_time' in common:
                idx_t = common.index('last_modified_time')
                src_ts = str(row_l[idx_t] or '')
                dst_ts = str(dst_row[idx_t] or '')
                if src_ts > dst_ts:
                    replace = True
                elif src_ts == dst_ts and 'step_count' in common:
                    idx_sc = common.index('step_count')
                    replace = int(row_l[idx_sc] or 0) >= int(dst_row[idx_sc] or 0)
            if replace:
                c_dst.execute('INSERT OR REPLACE INTO conversation_summaries (' + cols_sql + ') VALUES (' + ph + ')', row_l)
                merged.add(cid)
        fts_src = 'fts_export' if _table_exists(c_src, 'fts_export') else 'conversations_fts'
        if _table_exists(c_src, fts_src) and _table_exists(c_dst, 'conversations_fts'):
            fts_cols = 'conversation_id,chunk_index,chunk_first_step,chunk_last_step,last_modified_time,step_count,last_step_created_at,archived,user_step_byte_offsets,agent_step_byte_offsets,title,workspace,project,user_body,agent_body'
            fts_ph = ','.join(['?'] * 15)
            for cid in merged:
                try:
                    c_src.execute('SELECT ' + fts_cols + ' FROM ' + fts_src + ' WHERE conversation_id=?', (cid,))
                    f_rows = c_src.fetchall()
                    if f_rows:
                        c_dst.execute('DELETE FROM conversations_fts WHERE conversation_id=?', (cid,))
                        c_dst.executemany('INSERT INTO conversations_fts VALUES (' + fts_ph + ')', f_rows)
                except Exception:
                    pass
        if _table_exists(c_src, 'conversation_parents') and _table_exists(c_dst, 'conversation_parents'):
            try:
                if target_id:
                    c_src.execute('SELECT conversation_id, parent_id FROM conversation_parents WHERE conversation_id=?', (target_id,))
                else:
                    c_src.execute('SELECT conversation_id, parent_id FROM conversation_parents')
                for cid, pid in c_src.fetchall():
                    if cid and (not skip_id or cid != skip_id):
                        c_dst.execute('INSERT OR REPLACE INTO conversation_parents (conversation_id, parent_id) VALUES (?,?)', (cid, pid))
            except Exception:
                pass
        conn_dst.commit()
    finally:
        conn_dst.close()
        conn_src.close()
"""


# Download files from remote via tar over SSH. If target_id, only that conversation. skip_id excludes active session.
def download_files_via_tar(host, use_wsl, target_id=None, skip_id=None):
    """Download files from remote via tar over SSH. If target_id, only that conversation. skip_id excludes active session."""
    if target_id:
        script = f"""
import sys, os, tarfile, glob, sqlite3
basedir = os.path.expanduser('~/.gemini/antigravity-cli')
os.chdir(basedir)
cid = {target_id!r}
db_path = os.path.join(basedir, 'conversation_summaries.db')
exp_db = 'summary_' + cid + '.sqlite'
if os.path.exists(db_path):
    conn_src = None
    conn_dst = None
    try:
        conn_src = sqlite3.connect(db_path, timeout=10)
        c_src = conn_src.cursor()
        c_src.execute('SELECT * FROM conversation_summaries WHERE conversation_id=?', (cid,))
        row = c_src.fetchone()
        if row:
            cols = [d[0] for d in c_src.description]
            cols_sql = ','.join(cols)
            ph = ','.join(['?'] * len(cols))
            if os.path.exists(exp_db):
                os.remove(exp_db)
            conn_dst = sqlite3.connect(exp_db)
            c_dst = conn_dst.cursor()
            c_dst.execute('CREATE TABLE conversation_summaries (' + cols_sql + ')')
            c_dst.execute('INSERT INTO conversation_summaries VALUES (' + ph + ')', row)
            try:
                fts_cols = 'conversation_id,chunk_index,chunk_first_step,chunk_last_step,last_modified_time,step_count,last_step_created_at,archived,user_step_byte_offsets,agent_step_byte_offsets,title,workspace,project,user_body,agent_body'
                fts_ph = ','.join(['?'] * 15)
                c_src.execute('SELECT ' + fts_cols + ' FROM conversations_fts WHERE conversation_id=?', (cid,))
                fts_rows = c_src.fetchall()
                if fts_rows:
                    c_dst.execute('CREATE TABLE fts_export (' + fts_cols + ')')
                    c_dst.executemany('INSERT INTO fts_export VALUES (' + fts_ph + ')', fts_rows)
            except Exception:
                pass
            try:
                c_src.execute('SELECT conversation_id, parent_id FROM conversation_parents WHERE conversation_id=?', (cid,))
                p_rows = c_src.fetchall()
                if p_rows:
                    c_dst.execute('CREATE TABLE conversation_parents (conversation_id, parent_id)')
                    c_dst.executemany('INSERT INTO conversation_parents VALUES (?,?)', p_rows)
            except Exception:
                pass
            conn_dst.commit()
    except Exception:
        pass
    finally:
        if conn_dst:
            conn_dst.close()
        if conn_src:
            conn_src.close()
tar = tarfile.open(fileobj=sys.stdout.buffer, mode='w:gz')
files = glob.glob('brain/' + cid) + glob.glob('conversations/' + cid + '*') + glob.glob('annotations/' + cid + '*')
if os.path.exists(exp_db):
    files.append(exp_db)
for f in files:
    tar.add(f)
tar.close()
if os.path.exists(exp_db):
    os.remove(exp_db)
"""
        export_filename = f"summary_{target_id}.sqlite"
    else:
        export_filename = "summaries_export.sqlite"
        script = f"""
import sys, os, tarfile, glob, sqlite3
basedir = os.path.expanduser('~/.gemini/antigravity-cli')
os.chdir(basedir)
db_path = os.path.join(basedir, 'conversation_summaries.db')
exp_db = {export_filename!r}
if os.path.exists(db_path):
    conn_src = None
    conn_dst = None
    try:
        if os.path.exists(exp_db):
            os.remove(exp_db)
        conn_src = sqlite3.connect(db_path, timeout=10)
        conn_dst = sqlite3.connect(exp_db)
        conn_src.backup(conn_dst)
        conn_dst.commit()
    except Exception:
        pass
    finally:
        if conn_dst:
            conn_dst.close()
        if conn_src:
            conn_src.close()
tar = tarfile.open(fileobj=sys.stdout.buffer, mode='w:gz')
files = (
    glob.glob('brain')
    + glob.glob('conversations')
    + glob.glob('annotations')
    + glob.glob('media_cas')
    + glob.glob('installation_id')
)
if os.path.exists(exp_db):
    files.append(exp_db)
for f in files:
    tar.add(f)
tar.close()
if os.path.exists(exp_db):
    os.remove(exp_db)
"""

    cmd = build_ssh_cmd(host, use_wsl, _python_b64_cmd(script))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    try:
        use_filter = sys.version_info >= (3, 12)
        summary_export_file = None
        with tarfile.open(fileobj=proc.stdout, mode="r|gz") as tar:
            for member in tar:
                if skip_id and (
                    member.name.startswith(f"conversations/{skip_id}")
                    or member.name.startswith(f"brain/{skip_id}")
                    or member.name.startswith(f"annotations/{skip_id}")
                ):
                    continue
                if member.name == export_filename:
                    summary_export_file = os.path.join(BASE_DIR, member.name)
                dest_path = os.path.join(BASE_DIR, member.name)
                os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                if use_filter:
                    tar.extract(member, path=BASE_DIR, filter="data")
                else:
                    tar.extract(member, path=BASE_DIR)
        proc.wait()
        if proc.returncode != 0:
            raise RuntimeError(f"Remote command failed with code {proc.returncode}")

        # Merge snapshot/row into local DB safely instead of overwriting WAL-active DB
        if summary_export_file and os.path.exists(summary_export_file):
            if target_id:
                import_conversation_row(SUMMARIES_DB, summary_export_file, target_id)
            else:
                merge_db_snapshot(SUMMARIES_DB, summary_export_file, skip_id=skip_id)
            _cleanup_temp(summary_export_file)

        print("Download complete.")
        return True
    except Exception as e:
        print(f"Error during download transfer: {e}")
        proc.kill()
        return False


# Upload local files to remote via tar over SSH
def upload_files_via_tar(host, use_wsl, paths, target_id=None, skip_id=None):
    """Upload local files to remote via tar over SSH."""
    summary_export_file = None
    export_name = None
    paths_to_send = list(paths)

    if os.path.exists(SUMMARIES_DB):
        if target_id:
            export_name = f"summary_{target_id}.sqlite"
            summary_export_file = os.path.join(BASE_DIR, export_name)
            if export_conversation_row(SUMMARIES_DB, target_id, summary_export_file):
                paths_to_send.append(export_name)
            else:
                export_name = None
        else:
            export_name = "summaries_export.sqlite"
            summary_export_file = os.path.join(BASE_DIR, export_name)
            if export_db_snapshot(SUMMARIES_DB, summary_export_file):
                paths_to_send.append(export_name)
            else:
                export_name = None

    script = f"""
import sys, os, tarfile, sqlite3
basedir = os.path.expanduser('~/.gemini/antigravity-cli')
os.makedirs(basedir, exist_ok=True)
os.chdir(basedir)
tar_remote = tarfile.open(fileobj=sys.stdin.buffer, mode='r|gz')
kwargs = {{'filter': 'data'}} if sys.version_info >= (3, 12) else {{}}
tar_remote.extractall(**kwargs)
tar_remote.close()
{_REMOTE_MERGE_SNIPPET}
exp_name = {export_name!r}
if exp_name:
    exp_db = os.path.join(basedir, exp_name)
    dst_db = os.path.join(basedir, 'conversation_summaries.db')
    if os.path.exists(exp_db):
        try:
            _merge_summaries(dst_db, exp_db, target_id={target_id!r}, skip_id={skip_id!r})
        finally:
            try:
                os.remove(exp_db)
            except OSError:
                pass
"""

    def _skip_filter(tarinfo):
        if skip_id and (
            tarinfo.name.startswith(f"conversations/{skip_id}")
            or tarinfo.name.startswith(f"brain/{skip_id}")
            or tarinfo.name.startswith(f"annotations/{skip_id}")
        ):
            return None
        return tarinfo

    cmd = build_ssh_cmd(host, use_wsl, _python_b64_cmd(script))
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)

    try:
        with tarfile.open(fileobj=proc.stdin, mode="w|gz") as tar:
            for path in paths_to_send:
                full_path = os.path.join(BASE_DIR, path)
                if os.path.exists(full_path):
                    tar.add(full_path, arcname=path, filter=_skip_filter)
        if proc.stdin:
            proc.stdin.close()
        proc.wait()
        if summary_export_file and os.path.exists(summary_export_file):
            _cleanup_temp(summary_export_file)
        if proc.returncode != 0:
            raise RuntimeError(f"Remote command failed with code {proc.returncode}")
        print("Upload complete.")
        return True
    except Exception as e:
        if summary_export_file and os.path.exists(summary_export_file):
            _cleanup_temp(summary_export_file)
        print(f"Error during upload transfer: {e}")
        proc.kill()
        return False


# Upload history entries to remote using temp file to avoid broken pipes
def upload_history_data(host, use_wsl, lines):
    """Upload history entries to remote using temp file to avoid broken pipes."""
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".jsonl") as f:
        for elem in lines:
            f.write(json.dumps(elem, separators=(",", ":")) + "\n")
        tmp_path = f.name

    try:
        cmd = build_ssh_cmd(
            host, use_wsl, "cat > ~/.gemini/antigravity-cli/history.jsonl"
        )
        print("Uploading updated conversation index to remote...")
        with open(tmp_path, "r") as f:
            subprocess.run(cmd, stdin=f, stderr=subprocess.PIPE, check=True)
    except subprocess.CalledProcessError as e:
        print(
            f"Error during history upload: {e.stderr.decode(errors='replace').strip()}"
        )
        sys.exit(1)
    finally:
        _cleanup_temp(tmp_path)
