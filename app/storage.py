"""SQLite database storage layer.

Replaces JSON file storage with SQLite for:
- Data consistency (ACID transactions)
- Concurrent access safety (built-in locking)
- Query performance (indexed lookups)
- Single file database (easy backup/transfer)

Migration: automatically imports existing JSON data on first run.
"""
import glob
import json
import re
import logging
import os
import sqlite3
import threading
import time
import atexit
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

DB_PATH = "data/data.db"

_local = threading.local()
# thread_id -> conn: 便于回收已消亡线程(如录音线程)遗留的连接
_connection_registry: dict = {}
_registry_lock = threading.Lock()
_last_reap = 0.0  # 死线程连接回收节流 (每次取连接都全表扫线程太贵)


def _get_conn() -> sqlite3.Connection:
    """Thread-local database connection with registry tracking.
    Dead-thread connections are reaped here so WAL handles don't leak."""
    # 回收已消亡线程的连接（录音线程反复启停时避免句柄泄漏）; 30s 节流,
    # 避免每次取连接都在全局锁里 threading.enumerate()
    global _last_reap
    me = threading.get_ident()
    now = time.monotonic()
    if now - _last_reap > 30.0:
        _last_reap = now
        with _registry_lock:
            dead = [tid for tid in _connection_registry if tid != me and not _is_thread_alive(tid)]
            for tid in dead:
                conn = _connection_registry.pop(tid)
                try:
                    conn.close()
                except Exception as e:
                    logger.debug(f"Dead-thread connection close error: {e}")
    with _registry_lock:
        registered = _connection_registry.get(me)
    old_conn = getattr(_local, 'conn', None)
    if old_conn is None or registered is not old_conn:
        if old_conn is not None:
            try:
                old_conn.close()
            except Exception as e:
                logger.debug(f"Stale connection close error: {e}")
        # Reads/writes remain owner-thread-only via threading.local(). Disable the
        # SQLite thread check solely for dead-thread reaping and process cleanup.
        conn = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        # WAL 下 FULL 每次提交都 fsync; NORMAL 配合 WAL 依旧崩溃安全且高频小写
        # (set_setting 等)不再逐笔刷盘; WAL 大小设上限防长期运行膨胀
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA wal_autocheckpoint=512")
        _local.conn = conn
        with _registry_lock:
            _connection_registry[me] = conn
    return _local.conn


def _is_thread_alive(tid: int) -> bool:
    for t in threading.enumerate():
        if t.ident == tid:
            return True
    return False


def _close_connection():
    """Close thread-local connection."""
    if hasattr(_local, 'conn') and _local.conn is not None:
        try:
            _local.conn.close()
        except Exception as e:
            logger.debug(f"Connection close error: {e}")
        finally:
            with _registry_lock:
                _connection_registry.pop(threading.get_ident(), None)
            _local.conn = None


def close_all_connections():
    """Close all registered database connections."""
    with _registry_lock:
        connections = list(_connection_registry.values())
        _connection_registry.clear()
    for conn in connections:
        try:
            conn.close()
        except Exception as e:
            logger.debug(f"Connection close error: {e}")
    _local.conn = None


# Register cleanup on exit
atexit.register(close_all_connections)


def init_db():
    """Create tables if they don't exist."""
    conn = _get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            voiceprint_meta TEXT  -- JSON blob
        );

        CREATE TABLE IF NOT EXISTS prompts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            prompt TEXT NOT NULL,
            UNIQUE(username, prompt),
            FOREIGN KEY (username) REFERENCES users(username) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS ir_codes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            prompt TEXT NOT NULL,
            ir_code TEXT NOT NULL,
            UNIQUE(username, prompt),
            FOREIGN KEY (username) REFERENCES users(username) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS ppt_bindings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            prompt TEXT NOT NULL,
            page_number INTEGER NOT NULL,
            UNIQUE(username, prompt),
            FOREIGN KEY (username) REFERENCES users(username) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS speaker_video_bindings (
            username TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (username) REFERENCES users(username) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS audio_tracks (
            track_id TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            adapter TEXT NOT NULL DEFAULT 'sounddevice',
            device_name TEXT NOT NULL DEFAULT '',
            device_index INTEGER,
            hostapi TEXT NOT NULL DEFAULT '',
            channel_mode TEXT NOT NULL DEFAULT 'mono',
            gain REAL NOT NULL DEFAULT 1.0,
            candidate_users TEXT NOT NULL DEFAULT '[]',
            verify_voiceprint INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        -- 演示模式脚本分段 (顺序锚点 -> PPT 页码+动画步数)
        CREATE TABLE IF NOT EXISTS presentation_segments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            position INTEGER NOT NULL,
            anchor TEXT NOT NULL,
            page INTEGER NOT NULL,
            click INTEGER NOT NULL DEFAULT 0
        );
    """)
    # 存量库迁移: ppt_bindings 增加动画步数列 (0=到页即止)
    try:
        conn.execute("ALTER TABLE ppt_bindings ADD COLUMN click INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # 列已存在
    # 演示脚本段增加独立匹配阈值列 + 归属用户列
    try:
        conn.execute("ALTER TABLE presentation_segments ADD COLUMN threshold REAL NOT NULL DEFAULT 0.65")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    # 漏字阈值: 按顺序覆盖锚点字数的比例下限 (NULL=用全局默认), 与错字相似度阈值独立
    try:
        conn.execute("ALTER TABLE presentation_segments ADD COLUMN omit_threshold REAL")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE presentation_segments ADD COLUMN username TEXT NOT NULL DEFAULT ''")
        # 存量脚本归到首个用户(单用户系统常规), 避免合并后"消失"
        first_user = conn.execute("SELECT username FROM users ORDER BY username LIMIT 1").fetchone()
        if first_user:
            conn.execute("UPDATE presentation_segments SET username = ? WHERE username = ''",
                         (first_user["username"],))
        conn.commit()
    except sqlite3.OperationalError:
        pass
    # Preserve legacy PPT bindings by materializing their prompts.
    conn.execute("""
        INSERT OR IGNORE INTO prompts (username, prompt)
        SELECT username, prompt FROM ppt_bindings
    """)
    # 演示脚本段按 (username, position) 查询 (状态轮询/逐段匹配), 建索引免全表扫
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pres_user "
                     "ON presentation_segments(username, position)")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # 索引已存在或列迁移未完成
    # 清理孤儿演示脚本: username 不在 users 表中的残留行 (历史测试/误存),
    # 留着会让导播台/首页多出无效讲者的进度条
    conn.execute("DELETE FROM presentation_segments "
                 "WHERE username NOT IN (SELECT username FROM users)")
    conn.commit()
    logger.info("Database initialized")


# --- Migration from JSON ---

def migrate_from_json():
    """Import existing JSON data into SQLite (one-time migration)."""
    conn = _get_conn()
    # Check if already migrated
    count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if count > 0:
        return  # Already has data

    logger.info("Migrating JSON data to SQLite...")

    # Import users
    if os.path.exists('users.json'):
        with open('users.json', 'r', encoding='utf-8') as f:
            data = json.load(f)
        for username, info in data.get('users', {}).items():
            vp_meta = info.get('voiceprints')
            conn.execute(
                "INSERT OR IGNORE INTO users (username, created_at, voiceprint_meta) VALUES (?, ?, ?)",
                (username, datetime.now(timezone.utc).isoformat(),
                 json.dumps(vp_meta, ensure_ascii=False) if vp_meta else None)
            )
            # Import prompts
            for prompt in info.get('prompts', []):
                conn.execute(
                    "INSERT OR IGNORE INTO prompts (username, prompt) VALUES (?, ?)",
                    (username, prompt)
                )
            # Import IR codes
            for prompt, code in info.get('ir_codes', {}).items():
                conn.execute(
                    "INSERT OR IGNORE INTO ir_codes (username, prompt, ir_code) VALUES (?, ?, ?)",
                    (username, prompt, code)
                )

    # Import per-user prompt files
    prompts_dir = 'prompts'
    if os.path.isdir(prompts_dir):
        for fname in os.listdir(prompts_dir):
            if not fname.endswith('.json'):
                continue
            username = fname[:-5]
            filepath = os.path.join(prompts_dir, fname)
            with open(filepath, 'r', encoding='utf-8') as f:
                prompts = json.load(f)
            # Ensure user exists
            conn.execute("INSERT OR IGNORE INTO users (username, created_at) VALUES (?, ?)",
                         (username, datetime.now(timezone.utc).isoformat()))
            for p in prompts:
                conn.execute("INSERT OR IGNORE INTO prompts (username, prompt) VALUES (?, ?)",
                             (username, p))

    # Import per-user IR code files
    ir_dir = 'ir_codes'
    if os.path.isdir(ir_dir):
        for fname in os.listdir(ir_dir):
            if not fname.endswith('.json'):
                continue
            username = fname[:-5]
            filepath = os.path.join(ir_dir, fname)
            with open(filepath, 'r', encoding='utf-8') as f:
                codes = json.load(f)
            conn.execute("INSERT OR IGNORE INTO users (username, created_at) VALUES (?, ?)",
                         (username, datetime.now(timezone.utc).isoformat()))
            for prompt, code in codes.items():
                conn.execute("INSERT OR IGNORE INTO ir_codes (username, prompt, ir_code) VALUES (?, ?, ?)",
                             (username, prompt, code))

    # Import PPT bindings
    if os.path.exists('ppt_bindings.json'):
        with open('ppt_bindings.json', 'r', encoding='utf-8') as f:
            ppt_data = json.load(f)
        for username, bindings in ppt_data.get('users', {}).items():
            conn.execute("INSERT OR IGNORE INTO users (username, created_at) VALUES (?, ?)",
                         (username, datetime.now(timezone.utc).isoformat()))
            for b in bindings:
                conn.execute(
                    "INSERT OR IGNORE INTO ppt_bindings (username, prompt, page_number) VALUES (?, ?, ?)",
                    (username, b['prompt'], b['page'])
                )

    conn.commit()
    logger.info("JSON migration complete")


# --- User operations ---

def get_users() -> list[str]:
    conn = _get_conn()
    rows = conn.execute("SELECT username FROM users ORDER BY username").fetchall()
    return [r['username'] for r in rows]


def get_user_details(username: str) -> dict | None:
    conn = _get_conn()
    row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if not row:
        return None
    prompts = [r['prompt'] for r in
               conn.execute("SELECT prompt FROM prompts WHERE username = ?", (username,)).fetchall()]
    ir_rows = conn.execute("SELECT prompt, ir_code FROM ir_codes WHERE username = ?", (username,)).fetchall()
    ir_codes = {r['prompt']: r['ir_code'] for r in ir_rows}
    vp_meta = json.loads(row['voiceprint_meta']) if row['voiceprint_meta'] else None
    return {"prompts": prompts, "ir_codes": ir_codes, "voiceprints": vp_meta}


def add_user(username: str) -> tuple[bool, str]:
    conn = _get_conn()
    try:
        conn.execute("INSERT INTO users (username, created_at) VALUES (?, ?)",
                     (username, datetime.now(timezone.utc).isoformat()))
        conn.commit()
        return True, "User added"
    except sqlite3.IntegrityError:
        conn.rollback()  # 失败的 INSERT 已隐式开启事务，不回滚会长期持有 WAL 写锁
        return False, "User already exists"


def rename_user(old_username: str, new_username: str) -> tuple[bool, str]:
    """Rename a user across all tables + voiceprint files + train sample dirs.

    DB updates run in one transaction; filesystem renames happen only after
    the transaction commits (a failed file rename is logged but non-fatal —
    the voiceprint can be re-registered under the new name).
    """
    for u in (old_username, new_username):
        if not u or '..' in u or '/' in u or '\\' in u:
            return False, "Invalid username"
    if old_username == new_username:
        return True, "Username unchanged"
    conn = _get_conn()
    # 目标名已存在(或旧名不存在)时直接失败, 避免先动文件再回滚
    if conn.execute("SELECT 1 FROM users WHERE username = ?", (new_username,)).fetchone():
        return False, f"用户「{new_username}」已存在"
    if not conn.execute("SELECT 1 FROM users WHERE username = ?", (old_username,)).fetchone():
        return False, "User not found"

    tables = ("users", "prompts", "ir_codes", "ppt_bindings", "presentation_segments", "speaker_video_bindings")
    try:
        conn.execute("BEGIN IMMEDIATE")
        # 子表 FK 指向 users.username 且即时强制, 先改父行必违反约束;
        # defer_foreign_keys 把检查推迟到 COMMIT, 届时父子行已全部指向新名
        conn.execute("PRAGMA defer_foreign_keys = ON")
        for t in tables:
            conn.execute(f"UPDATE {t} SET username = ? WHERE username = ?",
                         (new_username, old_username))
        # Synchronize JSON candidate_users inside audio_tracks atomically.
        now_iso = datetime.now(timezone.utc).isoformat()
        for row in conn.execute("SELECT track_id, candidate_users FROM audio_tracks").fetchall():
            try:
                cands = json.loads(row['candidate_users'])
            except Exception:
                continue
            if isinstance(cands, list) and old_username in cands:
                updated = []
                for u in cands:
                    mapped = new_username if u == old_username else u
                    if mapped not in updated:
                        updated.append(mapped)
                conn.execute(
                    "UPDATE audio_tracks SET candidate_users = ?, updated_at = ? WHERE track_id = ?",
                    (json.dumps(updated), now_iso, row['track_id']),
                )
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        return False, f"Rename failed: {e}"

    # 声纹文件: <old>__<family>.pt -> <new>__<family>.pt (双下划线前缀, 无前缀碰撞)
    renamed_vp = 0
    for vp_path in glob.glob(os.path.join('data/voiceprints', f'{old_username}__*.pt')):
        new_path = os.path.join(
            'data/voiceprints',
            os.path.basename(vp_path).replace(
                f'{old_username}__', f'{new_username}__', 1))
        try:
            os.replace(vp_path, new_path)
            renamed_vp += 1
        except OSError as e:
            logger.warning(f"Voiceprint rename failed {vp_path}: {e}")
    # 训练样本目录: <old>_YYYYMMDD_HHMMSS (严格正则, 防 "Data" 误匹配 "DataX_..." 前缀)
    ts_pattern = re.compile(rf'^{re.escape(old_username)}_(\d{{8}}_\d{{6}})$')
    if os.path.isdir('data/train_samples'):
        for d in os.listdir('data/train_samples'):
            m = ts_pattern.match(d)
            if m:
                try:
                    os.rename(os.path.join('data/train_samples', d),
                              os.path.join('data/train_samples',
                                           f'{new_username}_{m.group(1)}'))
                except OSError as e:
                    logger.warning(f"Train sample dir rename failed {d}: {e}")
    # 元数据里的 file_path 指向旧文件名, 一并修正
    row = conn.execute("SELECT voiceprint_meta FROM users WHERE username = ?",
                       (new_username,)).fetchone()
    if row and row['voiceprint_meta']:
        try:
            meta = json.loads(row['voiceprint_meta'])
            if isinstance(meta, dict) and old_username in str(meta.get('file_path', '')):
                meta['file_path'] = str(meta.get('file_path', '')).replace(
                    old_username, new_username)
                conn.execute("UPDATE users SET voiceprint_meta = ? WHERE username = ?",
                             (json.dumps(meta, ensure_ascii=False), new_username))
                conn.commit()
        except (ValueError, TypeError) as e:
            logger.warning(f"Voiceprint meta fixup failed for {new_username}: {e}")
    return True, f"已改名 {old_username} → {new_username}" + \
        (f"（迁移 {renamed_vp} 份声纹文件）" if renamed_vp else "")


def delete_user(username: str) -> tuple[bool, str]:
    # Safety check at storage layer — defense in depth
    if not username or '..' in username or '/' in username or '\\' in username:
        return False, "Invalid username"
    conn = _get_conn()
    # Delete file first — if DB delete succeeds but file removal fails we'd
    # otherwise leave a dangling voiceprint that re-applies on next registration.
    # Per-model files use <username>__<family>.pt naming (see VoiceprintManager).
    vp_removed = True
    for pattern in (f'{username}.pt', f'{username}__*.pt'):
        for vp_path in glob.glob(os.path.join('data/voiceprints', pattern)):
            try:
                os.remove(vp_path)
            except OSError as e:
                logger.warning(f"Failed to remove voiceprint file {vp_path}: {e}")
                vp_removed = False
    # 演示台词段无外键级联, 显式清理: 否则已删用户的台词仍参与锚点匹配,
    # 多角色演示模式会出现"幽灵角色"跳页
    try:
        conn.execute("DELETE FROM presentation_segments WHERE username = ?", (username,))
        # Clean deleted user out of audio_tracks.candidate_users safely (fail-closed):
        # - 1-user pinned track losing its sole user is disabled (never silently turns global)
        # - >=2-user scoped track shrinking to 1 user enables verify_voiceprint (never silently turns unverified direct)
        now_iso = datetime.now(timezone.utc).isoformat()
        for row in conn.execute(
            "SELECT track_id, candidate_users, verify_voiceprint, enabled FROM audio_tracks"
        ).fetchall():
            try:
                cands = json.loads(row['candidate_users'])
            except Exception:
                continue
            if isinstance(cands, list) and username in cands:
                remaining = [u for u in cands if u != username]
                new_enabled = 0 if len(remaining) == 0 else int(row['enabled'])
                new_verify = 1 if (len(cands) >= 2 and len(remaining) == 1) else int(row['verify_voiceprint'])
                conn.execute(
                    "UPDATE audio_tracks SET candidate_users = ?, verify_voiceprint = ?, enabled = ?, updated_at = ? WHERE track_id = ?",
                    (json.dumps(remaining), new_verify, new_enabled, now_iso, row['track_id']),
                )
        cursor = conn.execute("DELETE FROM users WHERE username = ?", (username,))
        conn.commit()
    except Exception as e:
        # 回滚防半开事务持有 WAL 写锁 (to_thread 线程复用, 污染会传染后续写者)
        try:
            conn.rollback()
        except Exception:
            pass
        logger.error(f"delete_user failed: {e}", exc_info=True)
        return False, "删除用户失败，请查看服务器日志"
    if cursor.rowcount == 0:
        return False, "User not found"
    if not vp_removed:
        return True, f"User deleted (voiceprint file removal failed: {vp_path})"
    return True, "User deleted"


# --- Prompt operations ---

def get_prompts(username: str) -> list[str]:
    conn = _get_conn()
    rows = conn.execute("SELECT prompt FROM prompts WHERE username = ? ORDER BY id", (username,)).fetchall()
    return [r['prompt'] for r in rows]


def add_prompt(username: str, prompt: str) -> tuple[bool, str]:
    conn = _get_conn()
    try:
        conn.execute("INSERT INTO prompts (username, prompt) VALUES (?, ?)", (username, prompt))
        conn.commit()
        return True, "Prompt added"
    except sqlite3.IntegrityError as e:
        conn.rollback()
        err = str(e)
        if 'FOREIGN KEY' in err:
            return False, "User not found"
        return False, "Prompt already exists"


def delete_prompt(username: str, prompt: str) -> tuple[bool, str]:
    conn = _get_conn()
    # Atomic transaction — delete prompt + cascade bindings together.
    # Python sqlite3 auto-opens a transaction on the first DELETE here
    # (isolation_level="" legacy mode); explicit BEGIN would error with
    # "cannot start a transaction within a transaction".
    try:
        cursor = conn.execute(
            "DELETE FROM prompts WHERE username = ? AND prompt = ?",
            (username, prompt))
        if cursor.rowcount == 0:
            conn.rollback()
            return False, "Prompt not found"
        conn.execute("DELETE FROM ir_codes WHERE username = ? AND prompt = ?",
                     (username, prompt))
        conn.execute("DELETE FROM ppt_bindings WHERE username = ? AND prompt = ?",
                     (username, prompt))
        conn.commit()
        return True, "Prompt deleted"
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.error(f"delete_prompt failed: {e}")
        return False, "删除失败，请查看服务器日志"


# --- IR code operations ---

def get_ir_codes(username: str) -> dict:
    conn = _get_conn()
    rows = conn.execute("SELECT prompt, ir_code FROM ir_codes WHERE username = ?", (username,)).fetchall()
    return {r['prompt']: r['ir_code'] for r in rows}


def bind_ir_code(username: str, prompt: str, ir_code: str) -> tuple[bool, str]:
    conn = _get_conn()
    # Verify the prompt exists for this user
    row = conn.execute("SELECT 1 FROM prompts WHERE username = ? AND prompt = ?",
                       (username, prompt)).fetchone()
    if not row:
        return False, "Prompt not found for this user"
    try:
        conn.execute(
            "INSERT INTO ir_codes (username, prompt, ir_code) VALUES (?, ?, ?) "
            "ON CONFLICT(username, prompt) DO UPDATE SET ir_code = excluded.ir_code",
            (username, prompt, ir_code)
        )
        conn.commit()
        return True, "IR code bound"
    except sqlite3.IntegrityError:
        conn.rollback()
        return False, "User not found"


# --- Settings (key-value, e.g. persisted model choices) ---

def get_setting(key: str, default=None):
    conn = _get_conn()
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row['value'] if row else default


def set_setting(key: str, value: str):
    conn = _get_conn()
    try:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value)
        )
        conn.commit()
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.error(f"set_setting({key}) failed: {e}")


# --- Voiceprint operations ---

def get_voiceprint_meta(username: str) -> dict | None:
    conn = _get_conn()
    row = conn.execute("SELECT voiceprint_meta FROM users WHERE username = ?", (username,)).fetchone()
    if row and row['voiceprint_meta']:
        return json.loads(row['voiceprint_meta'])
    return None


def update_voiceprint_meta(username: str, metadata: dict | None):
    conn = _get_conn()
    meta_json = json.dumps(metadata, ensure_ascii=False) if metadata else None
    try:
        conn.execute("UPDATE users SET voiceprint_meta = ? WHERE username = ?",
                     (meta_json, username))
        conn.commit()
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.error(f"update_voiceprint_meta({username}) failed: {e}")


# --- PPT binding operations ---

def get_ppt_bindings(username: str) -> list[dict]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT prompt, page_number, click FROM ppt_bindings WHERE username = ? ORDER BY page_number",
        (username,)
    ).fetchall()
    return [{"prompt": r['prompt'], "page": r['page_number'],
             "click": r['click'] or 0} for r in rows]


def get_all_ppt_bindings() -> list[dict]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT username, prompt, page_number, click FROM ppt_bindings ORDER BY username, page_number"
    ).fetchall()
    return [{"username": r['username'], "prompt": r['prompt'], "page": r['page_number'],
             "click": r['click'] or 0} for r in rows]


def add_ppt_binding(username: str, prompt: str, page_number: int, click: int = 0) -> tuple[bool, str]:
    conn = _get_conn()
    if page_number < 1:
        return False, "Page number must be >= 1"
    if click < 0:
        return False, "Click must be >= 0"
    try:
        conn.execute("INSERT OR IGNORE INTO prompts (username, prompt) VALUES (?, ?)",
                     (username, prompt))
        conn.execute(
            "INSERT INTO ppt_bindings (username, prompt, page_number, click) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(username, prompt) DO UPDATE SET page_number = excluded.page_number, "
            "click = excluded.click",
            (username, prompt, page_number, click)
        )
        conn.commit()
        return True, "PPT binding added"
    except sqlite3.IntegrityError:
        conn.rollback()
        return False, "User not found"


def delete_ppt_binding(username: str, prompt: str) -> tuple[bool, str]:
    conn = _get_conn()
    try:
        cursor = conn.execute(
            "DELETE FROM ppt_bindings WHERE username = ? AND prompt = ?",
            (username, prompt)
        )
        conn.commit()
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.error(f"delete_ppt_binding failed: {e}")
        return False, "删除绑定失败，请查看服务器日志"
    return cursor.rowcount > 0, "Binding deleted" if cursor.rowcount > 0 else "Not found"


# --- Presentation mode script ---

def get_presentation_segments(username: str = None) -> list[dict]:
    """Script segments (optionally filtered by user):
    [{position, anchor, page, click, threshold, omit_threshold, username}]."""
    conn = _get_conn()
    if username:
        rows = conn.execute(
            "SELECT position, anchor, page, click, threshold, omit_threshold, username "
            "FROM presentation_segments WHERE username = ? ORDER BY position",
            (username,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT position, anchor, page, click, threshold, omit_threshold, username "
            "FROM presentation_segments ORDER BY username, position").fetchall()
    return [{"position": r["position"], "anchor": r["anchor"],
             "page": r["page"], "click": r["click"],
             "threshold": r["threshold"], "omit_threshold": r["omit_threshold"],
             "username": r["username"]} for r in rows]


def _normalize_and_sort_segments(segments: list, require_username: bool = False):
    """保存前的统一规整: 校验字段 → 按页码稳定排序 (同页保持原有相对顺序)。
    返回 (排好序的 list, 错误信息或 None)。演示脚本以 PPT 页序为准绳,
    添加/导入的内容自动按页码归位, 不再依赖手工排行。"""
    checked = []
    for i, seg in enumerate(segments):
        anchor = str(seg.get("anchor", "")).strip()
        if require_username and not str(seg.get("username", "")).strip():
            return None, f"第 {i + 1} 段缺少归属用户（角色）"
        if len(anchor) > 300:
            return None, f"第 {i + 1} 段锚点过长（{len(anchor)} 字，请截取 6~12 字独有片段）"
        try:
            page = int(seg.get("page", 1))
            click = int(seg.get("click", 0))
            threshold = float(seg.get("threshold", 0.65))
        except (TypeError, ValueError):
            return None, f"第 {i + 1} 段页码/步数/阈值无效"
        if not anchor:
            return None, f"第 {i + 1} 段锚点台词为空"
        if page < 1:
            return None, f"第 {i + 1} 段页码无效（须 ≥1）"
        if click < 0:
            return None, f"第 {i + 1} 段动画步数无效（须 ≥0）"
        if not (0.3 <= threshold <= 1.0):
            return None, f"第 {i + 1} 段阈值须在 0.3~1.0 之间"
        # 阈值统一控制错误预算 (可错字数 = 可漏字数 = floor(字数×(1-阈值)));
        # omit_threshold 列已废弃, 恒写 NULL (旧 payload 里带了也忽略)
        checked.append({"anchor": anchor, "page": page, "click": click,
                        "threshold": threshold, "omit_threshold": None,
                        "username": str(seg.get("username", "")).strip()})
    checked.sort(key=lambda s: s["page"])  # 稳定排序: 同页保持原有顺序
    return checked, None


def save_presentation_segments(segments: list, username: str = '') -> tuple[bool, str]:
    """Atomically rewrite one user's script (delete + insert in one txn)."""
    conn = _get_conn()
    checked, err = _normalize_and_sort_segments(segments)
    if err:
        return False, err
    try:
        conn.execute("DELETE FROM presentation_segments WHERE username = ?", (username,))
        for i, seg in enumerate(checked):
            conn.execute(
                "INSERT INTO presentation_segments (position, anchor, page, click, threshold, omit_threshold, username) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (i, seg["anchor"], seg["page"], seg["click"], seg["threshold"],
                 seg["omit_threshold"], username))
        conn.commit()
        return True, f"已保存 {len(checked)} 段台词脚本（按页码排序）"
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.error(f"save_presentation_segments failed: {e}")
        return False, "脚本保存失败，请查看服务器日志"


def save_presentation_segments_bulk(segments: list) -> tuple[bool, str]:
    """整体保存多个讲者的脚本 (全部视图用): 每行带 username, 按用户分组、
    组内按页码稳定排序后, 只原子重写 payload 中出现的用户。"""
    conn = _get_conn()
    checked, err = _normalize_and_sort_segments(segments, require_username=True)
    if err:
        return False, err
    users = sorted({s["username"] for s in checked})
    try:
        for u in users:
            rows = [s for s in checked if s["username"] == u]
            conn.execute("DELETE FROM presentation_segments WHERE username = ?", (u,))
            for i, seg in enumerate(rows):
                conn.execute(
                    "INSERT INTO presentation_segments (position, anchor, page, click, threshold, omit_threshold, username) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (i, seg["anchor"], seg["page"], seg["click"], seg["threshold"],
                     seg["omit_threshold"], u))
        conn.commit()
        return True, f"已保存 {len(checked)} 段（{len(users)} 位讲者，按页码排序）"
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.error(f"save_presentation_segments_bulk failed: {e}")
        return False, "批量保存失败，请查看服务器日志"


# --- Binding relations (for overview page) ---

def get_binding_relations() -> list[dict]:
    conn = _get_conn()
    rows = conn.execute("""
        SELECT u.username, u.voiceprint_meta,
               p.prompt, i.ir_code
        FROM users u
        LEFT JOIN prompts p ON u.username = p.username
        LEFT JOIN ir_codes i ON u.username = i.username AND p.prompt = i.prompt
        ORDER BY u.username, p.prompt
    """).fetchall()

    relations = []
    for r in rows:
        vp = json.loads(r['voiceprint_meta']) if r['voiceprint_meta'] else None
        score = vp.get('quality_score', 0) if vp else 0
        has_prompt = r['prompt'] is not None
        has_ir = r['ir_code'] is not None
        relations.append({
            "username": r['username'],
            "prompt": r['prompt'] if has_prompt else "-",
            "ir_code": r['ir_code'] if has_ir else ("未绑定" if has_prompt else "-"),
            "voiceprint_status": "已注册" if vp else "未注册",
            "quality_score": score
        })

    return relations


# Recognition-side speaker/video configuration.
def get_speaker_video_bindings() -> list[dict]:
    return [dict(row, enabled=bool(row['enabled'])) for row in
            _get_conn().execute("SELECT * FROM speaker_video_bindings ORDER BY username")]


def get_speaker_video_binding(username: str) -> dict | None:
    row = _get_conn().execute("SELECT * FROM speaker_video_bindings WHERE username = ?", (username,)).fetchone()
    return dict(row, enabled=bool(row['enabled'])) if row else None


def upsert_speaker_video_binding(username: str, source_id: str, enabled: bool = True) -> dict:
    import unicodedata
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(username) or get_user_details(username) is None:
        raise ValueError("Unknown or invalid username")
    if (not isinstance(source_id, str) or not source_id.strip()
            or any(unicodedata.category(c).startswith('C') for c in source_id)):
        raise ValueError("Invalid source_id")
    conn = _get_conn()
    with conn:
        conn.execute("""INSERT INTO speaker_video_bindings VALUES (?, ?, ?, ?)
            ON CONFLICT(username) DO UPDATE SET source_id=excluded.source_id,
            enabled=excluded.enabled, updated_at=excluded.updated_at""",
            (username, source_id, int(enabled), datetime.now(timezone.utc).isoformat()))
    return get_speaker_video_binding(username)


def delete_speaker_video_binding(username: str) -> bool:
    conn = _get_conn()
    with conn:
        return conn.execute("DELETE FROM speaker_video_bindings WHERE username = ?", (username,)).rowcount > 0


def get_auto_video_mode() -> str:
    mode = get_setting('auto_video_mode', 'off')
    return mode if mode in ('off', 'shadow', 'live') else 'off'


def set_auto_video_mode(mode: str) -> str:
    if mode not in ('off', 'shadow', 'live'):
        raise ValueError("Invalid auto_video_mode")
    conn = _get_conn()
    with conn:
        conn.execute("INSERT INTO settings VALUES ('auto_video_mode', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (mode,))
    return mode


def get_tv3_speaker_gate() -> bool:
    val = get_setting('tv3_speaker_gate', '0')
    return str(val).strip().lower() in ('1', 'true', 'yes', 'on')


def set_tv3_speaker_gate(enabled: bool) -> bool:
    if type(enabled) is not bool:
        raise ValueError("Invalid tv3_speaker_gate")
    conn = _get_conn()
    with conn:
        conn.execute("INSERT INTO settings VALUES ('tv3_speaker_gate', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", ('1' if enabled else '0',))
    return enabled

# Multi-track input configuration is independent of device/model availability.
def is_valid_track_id(track_id: str) -> bool:
    return isinstance(track_id, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', track_id) is not None


def is_valid_channel_mode(mode: str) -> bool:
    return isinstance(mode, str) and (mode in ('mono', 'left', 'right') or
        re.fullmatch(r'ch:(?:[0-9]|[12][0-9]|3[01])', mode) is not None)


def _bounded_float(value, lower: float, upper: float) -> float:
    import math
    if isinstance(value, (bool, str, bytes)):
        raise ValueError('expected a finite number')
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('expected a finite number') from exc
    if not math.isfinite(result) or not lower <= result <= upper:
        raise ValueError('number outside allowed range')
    return result


def _audio_track_dict(row) -> dict:
    result = dict(row)
    result['candidate_users'] = json.loads(result['candidate_users'])
    result['verify_voiceprint'] = bool(result['verify_voiceprint'])
    result['enabled'] = bool(result['enabled'])
    return result


def list_audio_tracks() -> list[dict]:
    return [_audio_track_dict(row) for row in _get_conn().execute(
        'SELECT * FROM audio_tracks ORDER BY track_id')]


def get_audio_track(track_id: str) -> 'Optional[dict]':
    if not is_valid_track_id(track_id):
        raise ValueError('invalid track_id')
    row = _get_conn().execute('SELECT * FROM audio_tracks WHERE track_id=?', (track_id,)).fetchone()
    return _audio_track_dict(row) if row else None


def upsert_audio_track(track_id: str, *, label: str, adapter: str = 'sounddevice',
                       device_name: str = '', device_index: 'Optional[int]' = None,
                       hostapi: str = '', channel_mode: str = 'mono', gain: float = 1.0,
                       candidate_users: 'list[str] | tuple[str, ...]' = (),
                       verify_voiceprint: bool = False, enabled: bool = True) -> dict:
    from app.managers.user_manager import is_safe_username
    if not is_valid_track_id(track_id):
        raise ValueError('invalid track_id')
    if not isinstance(label, str) or not label.strip():
        raise ValueError('label must be non-empty')
    if not isinstance(adapter, str) or re.fullmatch(r'[a-zA-Z0-9_-]{1,32}', adapter) is None:
        raise ValueError('invalid adapter')
    if not isinstance(device_name, str) or not isinstance(hostapi, str):
        raise ValueError('device_name and hostapi must be strings')
    if not is_valid_channel_mode(channel_mode):
        raise ValueError('invalid channel_mode')
    gain = _bounded_float(gain, 0.05, 8.0)
    if not isinstance(candidate_users, (list, tuple)) or any(
            not isinstance(u, str) or not is_safe_username(u) for u in candidate_users):
        raise ValueError('invalid candidate_users')
    if len(set(candidate_users)) != len(candidate_users):
        raise ValueError('candidate_users must be unique')
    if type(verify_voiceprint) is not bool or type(enabled) is not bool:
        raise ValueError('expected boolean flags')
    if device_index is not None and (type(device_index) is not int or device_index < 0):
        raise ValueError('invalid device_index')
    values = (track_id, label.strip(), adapter, device_name, device_index, hostapi,
              channel_mode, gain, json.dumps(list(candidate_users)), int(verify_voiceprint),
              int(enabled), datetime.now(timezone.utc).isoformat())
    columns = ('track_id', 'label', 'adapter', 'device_name', 'device_index', 'hostapi',
               'channel_mode', 'gain', 'candidate_users', 'verify_voiceprint', 'enabled', 'updated_at')
    conn = _get_conn()
    with conn:
        conn.execute(f"INSERT INTO audio_tracks ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)}) "
                     'ON CONFLICT(track_id) DO UPDATE SET ' +
                     ','.join(f'{c}=excluded.{c}' for c in columns[1:]), values)
    return get_audio_track(track_id)


def delete_audio_track(track_id: str) -> bool:
    if not is_valid_track_id(track_id):
        raise ValueError('invalid track_id')
    conn = _get_conn()
    with conn:
        return conn.execute('DELETE FROM audio_tracks WHERE track_id=?', (track_id,)).rowcount > 0


def get_multi_track_bleed_config() -> dict:
    raw = get_setting('multi_track_bleed_config')
    if not raw:
        return {'enabled': True, 'window_ms': 200, 'snr_margin_db': 6.0}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {
                'enabled': bool(parsed.get('enabled', True)),
                'window_ms': int(parsed.get('window_ms', 200)),
                'snr_margin_db': float(parsed.get('snr_margin_db', 6.0)),
            }
    except Exception:
        pass
    return {'enabled': True, 'window_ms': 200, 'snr_margin_db': 6.0}


def set_multi_track_bleed_config(*, enabled: bool, window_ms: int, snr_margin_db: float) -> dict:
    if type(enabled) is not bool:
        raise ValueError('enabled must be boolean')
    if type(window_ms) is not int or not 0 <= window_ms <= 2000:
        raise ValueError('invalid window_ms')
    result = dict(enabled=enabled, window_ms=window_ms,
                  snr_margin_db=_bounded_float(snr_margin_db, 0.0, 30.0))
    set_setting('multi_track_bleed_config', json.dumps(result))
    return result
