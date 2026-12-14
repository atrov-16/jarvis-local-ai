"""Storage repositories for Phase 0 tables."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import aiosqlite

# Words too common to help find a memory. Dropped from search queries unless the query
# consists of nothing else.
_FTS_STOPWORDS = frozenset(
    "a an and are as at be but by can do does for from has have how i in is it its me my "
    "of on or so that the their there this to was we what when where which who why will "
    "with you your".split()
)
_FTS_TERM = re.compile(r"\w+\*?")
_FTS_MAX_TERMS = 32


def build_fts_query(query: str) -> str | None:
    """Turn free text into an FTS5 query that matches any of its words.

    Each word becomes a quoted FTS5 string (so operators and punctuation in the input are
    inert) and the words are OR-ed together, so BM25 ranking puts memories matching more
    and rarer words first. A trailing ``*`` on a word keeps prefix matching. Returns
    ``None`` when the query has no searchable words.
    """
    seen: set[str] = set()
    terms: list[str] = []
    for match in _FTS_TERM.findall(query):
        prefix = match.endswith("*")
        word = (match[:-1] if prefix else match).lower()
        key = word + ("*" if prefix else "")
        if not word or key in seen:
            continue
        seen.add(key)
        terms.append(key)

    meaningful = [t for t in terms if t.rstrip("*") not in _FTS_STOPWORDS]
    chosen = (meaningful or terms)[:_FTS_MAX_TERMS]
    if not chosen:
        return None
    return " OR ".join(
        f'"{t[:-1]}"*' if t.endswith("*") else f'"{t}"' for t in chosen
    )


class AppStateRepository:
    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection

    async def get(self, key: str) -> dict[str, object] | None:
        cursor = await self._connection.execute(
            "SELECT value_json FROM app_state WHERE key = ?",
            (key,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        value = json.loads(str(row["value_json"]))
        if not isinstance(value, dict):
            raise ValueError("Stored app_state value must be a JSON object.")
        return value

    async def set(self, key: str, value: dict[str, object]) -> None:
        await self._connection.execute(
            """
            INSERT INTO app_state (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (key, json.dumps(value, sort_keys=True), _now()),
        )


class AuditRepository:
    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection

    async def insert(
        self,
        *,
        actor: str,
        action_type: str,
        summary: str,
        target: str | None = None,
        details: dict[str, object] | None = None,
        task_id: str | None = None,
        approval_request_id: str | None = None,
    ) -> str:
        audit_id = str(uuid4())
        await self._connection.execute(
            """
            INSERT INTO audit_log (
                id, actor, action_type, target, summary, details_json, 
                task_id, approval_request_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                audit_id,
                actor,
                action_type,
                target,
                summary,
                json.dumps(details or {}, sort_keys=True),
                task_id,
                approval_request_id,
                _now(),
            ),
        )
        return audit_id


class WorkspaceRepository:
    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection

    async def insert(
        self,
        *,
        id: str | None = None,
        name: str,
        path: str,
        enabled: bool = True,
        read_policy: str = "auto_inside_workspace",
        write_policy: str = "approval_required",
    ) -> str:
        workspace_id = id or str(uuid4())
        now = _now()
        await self._connection.execute(
            """
            INSERT INTO workspaces (
                id, name, path, enabled, read_policy, write_policy, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                workspace_id,
                name,
                path,
                1 if enabled else 0,
                read_policy,
                write_policy,
                now,
                now,
            ),
        )
        return workspace_id

    async def get(self, workspace_id: str) -> dict[str, object] | None:
        cursor = await self._connection.execute(
            "SELECT * FROM workspaces WHERE id = ?", (workspace_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list(self) -> list[dict[str, object]]:
        cursor = await self._connection.execute("SELECT * FROM workspaces")
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def get_by_path(self, path: str) -> dict[str, object] | None:
        cursor = await self._connection.execute(
            "SELECT * FROM workspaces WHERE path = ? COLLATE NOCASE", (path,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def update(self, workspace_id: str, **kwargs: object) -> bool:
        if not kwargs:
            return False
        
        allowed_keys = {"name", "enabled", "read_policy", "write_policy"}
        filtered_kwargs = {k: v for k, v in kwargs.items() if k in allowed_keys}
        if not filtered_kwargs:
            return False

        if "enabled" in filtered_kwargs:
            filtered_kwargs["enabled"] = 1 if filtered_kwargs["enabled"] else 0

        set_clause = ", ".join([f"{k} = ?" for k in filtered_kwargs.keys()])
        values = list(filtered_kwargs.values())
        values.append(_now())
        values.append(workspace_id)

        cursor = await self._connection.execute(
            f"UPDATE workspaces SET {set_clause}, updated_at = ? WHERE id = ?",
            tuple(values),
        )
        return cursor.rowcount > 0

    async def delete(self, workspace_id: str) -> bool:
        cursor = await self._connection.execute(
            "DELETE FROM workspaces WHERE id = ?", (workspace_id,)
        )
        return cursor.rowcount > 0


class ProjectRepository:
    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection

    async def insert(
        self,
        *,
        id: str | None = None,
        name: str,
        description: str | None = None,
        status: str = "active",
    ) -> str:
        project_id = id or str(uuid4())
        now = _now()
        await self._connection.execute(
            """
            INSERT INTO projects (id, name, description, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (project_id, name, description, status, now, now),
        )
        return project_id

    async def get(self, project_id: str) -> dict[str, object] | None:
        cursor = await self._connection.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_by_name(self, name: str) -> dict[str, object] | None:
        cursor = await self._connection.execute(
            "SELECT * FROM projects WHERE name = ?", (name,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list(self) -> list[dict[str, object]]:
        cursor = await self._connection.execute("SELECT * FROM projects")
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def update(self, project_id: str, **kwargs: object) -> bool:
        if not kwargs:
            return False
        
        allowed_keys = {"name", "description", "status"}
        filtered_kwargs = {k: v for k, v in kwargs.items() if k in allowed_keys}
        if not filtered_kwargs:
            return False

        set_clause = ", ".join([f"{k} = ?" for k in filtered_kwargs.keys()])
        values = list(filtered_kwargs.values())
        values.append(_now())
        values.append(project_id)

        cursor = await self._connection.execute(
            f"UPDATE projects SET {set_clause}, updated_at = ? WHERE id = ?",
            tuple(values),
        )
        return cursor.rowcount > 0

    async def delete(self, project_id: str) -> bool:
        cursor = await self._connection.execute(
            "DELETE FROM projects WHERE id = ?", (project_id,)
        )
        return cursor.rowcount > 0

    async def link_workspace(self, project_id: str, workspace_id: str) -> None:
        await self._connection.execute(
            "INSERT INTO project_workspaces (project_id, workspace_id, created_at) VALUES (?, ?, ?)",
            (project_id, workspace_id, _now()),
        )

    async def unlink_workspace(self, project_id: str, workspace_id: str) -> bool:
        cursor = await self._connection.execute(
            "DELETE FROM project_workspaces WHERE project_id = ? AND workspace_id = ?",
            (project_id, workspace_id),
        )
        return cursor.rowcount > 0

    async def list_workspaces(self, project_id: str) -> list[dict[str, object]]:
        cursor = await self._connection.execute(
            """
            SELECT w.* FROM workspaces w
            JOIN project_workspaces pw ON w.id = pw.workspace_id
            WHERE pw.project_id = ?
            """,
            (project_id,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def insert_note(self, project_id: str, body: str, title: str | None = None) -> str:
        note_id = str(uuid4())
        now = _now()
        await self._connection.execute(
            """
            INSERT INTO project_notes (id, project_id, title, body, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (note_id, project_id, title, body, now, now),
        )
        return note_id

    async def list_notes(self, project_id: str) -> list[dict[str, object]]:
        cursor = await self._connection.execute(
            "SELECT * FROM project_notes WHERE project_id = ?", (project_id,)
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def insert_goal(self, project_id: str, title: str, description: str | None = None) -> str:
        goal_id = str(uuid4())
        now = _now()
        await self._connection.execute(
            """
            INSERT INTO project_goals (id, project_id, title, description, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (goal_id, project_id, title, description, now, now),
        )
        return goal_id

    async def list_goals(self, project_id: str) -> list[dict[str, object]]:
        cursor = await self._connection.execute(
            "SELECT * FROM project_goals WHERE project_id = ?", (project_id,)
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


class MemoryRepository:
    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection

    async def insert_short_term(
        self,
        *,
        id: str | None = None,
        project_id: str | None = None,
        task_id: str | None = None,
        source: str,
        role: str | None = None,
        content: str,
        tags: list[str] | None = None,
        importance: int = 0,
        expires_at: str | None = None,
    ) -> str:
        memory_id = id or str(uuid4())
        await self._connection.execute(
            """
            INSERT INTO short_term_context (
                id, project_id, task_id, source, role, content, tags_json, 
                importance, expires_at, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                memory_id,
                project_id,
                task_id,
                source,
                role,
                content,
                json.dumps(tags or []),
                importance,
                expires_at,
                _now(),
            ),
        )
        return memory_id

    async def propose_long_term(
        self,
        *,
        id: str | None = None,
        project_id: str | None = None,
        task_id: str | None = None,
        memory_type: str,
        proposed_content: str,
        proposed_tags: list[str] | None = None,
        reason: str,
        importance: float = 0.5,
        confidence_score: float = 1.0,
        source_ids: list[str] | None = None,
        metadata: dict[str, object] | None = None,
    ) -> str:
        proposal_id = id or str(uuid4())
        await self._connection.execute(
            """
            INSERT INTO memory_proposals (
                id, project_id, task_id, memory_type, proposed_content, 
                proposed_tags_json, reason, status, importance, confidence_score, 
                source_ids_json, metadata_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)
            """,
            (
                proposal_id,
                project_id,
                task_id,
                memory_type,
                proposed_content,
                json.dumps(proposed_tags or []),
                reason,
                importance,
                confidence_score,
                json.dumps(source_ids or []),
                json.dumps(metadata or {}),
                _now(),
            ),
        )
        return proposal_id

    async def get_proposal(self, proposal_id: str) -> dict[str, object] | None:
        cursor = await self._connection.execute(
            "SELECT * FROM memory_proposals WHERE id = ?", (proposal_id,)
        )
        row = await cursor.fetchone()
        if row:
            data = dict(row)
            data["proposed_tags"] = json.loads(data.pop("proposed_tags_json") or "[]")
            data["source_ids"] = json.loads(data.pop("source_ids_json") or "[]")
            data["metadata"] = json.loads(data.pop("metadata_json") or "{}")
            return data
        return None

    async def update_proposal_status(
        self, proposal_id: str, status: str, decided_at: str | None = None
    ) -> bool:
        cursor = await self._connection.execute(
            "UPDATE memory_proposals SET status = ?, decided_at = ? WHERE id = ?",
            (status, decided_at or _now(), proposal_id),
        )
        return cursor.rowcount > 0

    async def insert_long_term(
        self,
        *,
        id: str | None = None,
        project_id: str | None = None,
        task_id: str | None = None,
        memory_type: str,
        title: str | None = None,
        content: str,
        tags: list[str] | None = None,
        source: str,
        status: str = "active",
        importance: float = 0.5,
        confidence_score: float = 1.0,
        source_ids: list[str] | None = None,
        metadata: dict[str, object] | None = None,
    ) -> str:
        memory_id = id or str(uuid4())
        now = _now()
        await self._connection.execute(
            """
            INSERT INTO long_term_memory (
                id, project_id, task_id, memory_type, title, content, 
                tags_json, source, status, importance, confidence_score, 
                source_ids_json, metadata_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                memory_id,
                project_id,
                task_id,
                memory_type,
                title,
                content,
                json.dumps(tags or []),
                source,
                status,
                importance,
                confidence_score,
                json.dumps(source_ids or []),
                json.dumps(metadata or {}),
                now,
                now,
            ),
        )
        return memory_id

    async def get_long_term(self, memory_id: str) -> dict[str, object] | None:
        cursor = await self._connection.execute(
            "SELECT * FROM long_term_memory WHERE id = ?", (memory_id,)
        )
        row = await cursor.fetchone()
        if row:
            data = dict(row)
            data["tags"] = json.loads(data.pop("tags_json") or "[]")
            data["source_ids"] = json.loads(data.pop("source_ids_json") or "[]")
            data["metadata"] = json.loads(data.pop("metadata_json") or "{}")
            return data
        return None

    async def search_long_term(
        self,
        query: str,
        *,
        project_id: str | None = None,
        memory_type: str | None = None,
        status: str | None = "active",
        limit: int = 50,
        offset: int = 0
    ) -> list[dict[str, object]]:
        sql = """
            SELECT m.*, rank
            FROM long_term_memory m
            JOIN long_term_memory_idx idx ON m.id = idx.id
            WHERE long_term_memory_idx MATCH ?
        """
        
        fts_query = build_fts_query(query)
        if fts_query is None:
            return []

        params: list[object] = [fts_query]

        if project_id:
            sql += " AND (m.project_id = ? OR m.project_id IS NULL)"
            params.append(project_id)
        
        if memory_type:
            sql += " AND m.memory_type = ?"
            params.append(memory_type)
            
        if status:
            sql += " AND m.status = ?"
            params.append(status)

        sql += " ORDER BY rank LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        try:
            cursor = await self._connection.execute(sql, tuple(params))
            rows = await cursor.fetchall()
        except aiosqlite.OperationalError:
            # Catch FTS5 syntax errors
            return []
            
        results = []
        for row in rows:
            data = dict(row)
            data["tags"] = json.loads(data.pop("tags_json") or "[]")
            data["source_ids"] = json.loads(data.pop("source_ids_json") or "[]")
            data["metadata"] = json.loads(data.pop("metadata_json") or "{}")
            results.append(data)
        return results

    async def update_long_term(self, memory_id: str, **kwargs: object) -> bool:
        if not kwargs:
            return False
        
        allowed_keys = {"status", "title", "content", "importance", "confidence_score", "metadata_json", "archived_at"}
        filtered_kwargs = {k: v for k, v in kwargs.items() if k in allowed_keys}
        if not filtered_kwargs:
            return False

        set_clause = ", ".join([f"{k} = ?" for k in filtered_kwargs.keys()])
        values = list(filtered_kwargs.values())
        values.append(_now())
        values.append(memory_id)

        cursor = await self._connection.execute(
            f"UPDATE long_term_memory SET {set_clause}, updated_at = ? WHERE id = ?",
            tuple(values),
        )
        return cursor.rowcount > 0

    async def list_long_term(
        self, 
        *, 
        project_id: str | None = None, 
        status: str | None = "active",
        memory_type: str | None = None,
        limit: int = 100,
        offset: int = 0
    ) -> list[dict[str, object]]:
        sql = "SELECT * FROM long_term_memory WHERE 1=1"
        params: list[object] = []
        
        if project_id:
            sql += " AND project_id = ?"
            params.append(project_id)
            
        if status:
            sql += " AND status = ?"
            params.append(status)

        if memory_type:
            sql += " AND memory_type = ?"
            params.append(memory_type)
            
        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        
        cursor = await self._connection.execute(sql, tuple(params))
        rows = await cursor.fetchall()
        results = []
        for row in rows:
            data = dict(row)
            data["tags"] = json.loads(data.pop("tags_json") or "[]")
            data["source_ids"] = json.loads(data.pop("source_ids_json") or "[]")
            data["metadata"] = json.loads(data.pop("metadata_json") or "{}")
            results.append(data)
        return results

    async def list_proposals(
        self, 
        *, 
        project_id: str | None = None, 
        status: str | None = "pending",
        limit: int = 50,
        offset: int = 0
    ) -> list[dict[str, object]]:
        sql = "SELECT * FROM memory_proposals WHERE 1=1"
        params: list[object] = []
        
        if project_id:
            sql += " AND project_id = ?"
            params.append(project_id)
            
        if status:
            sql += " AND status = ?"
            params.append(status)
            
        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        
        cursor = await self._connection.execute(sql, tuple(params))
        rows = await cursor.fetchall()
        results = []
        for row in rows:
            data = dict(row)
            data["proposed_tags"] = json.loads(data.pop("proposed_tags_json") or "[]")
            data["source_ids"] = json.loads(data.pop("source_ids_json") or "[]")
            data["metadata"] = json.loads(data.pop("metadata_json") or "{}")
            results.append(data)
        return results

    async def delete_long_term(self, memory_id: str) -> bool:
        cursor = await self._connection.execute(
            "DELETE FROM long_term_memory WHERE id = ?", (memory_id,)
        )
        return cursor.rowcount > 0

    async def update_memory_access(self, memory_ids: list[str]) -> None:
        if not memory_ids:
            return
            
        now = _now()
        placeholders = ",".join(["?"] * len(memory_ids))
        
        # Increment access_count and update last_retrieved_at
        await self._connection.execute(
            f"""
            UPDATE long_term_memory 
            SET access_count = access_count + 1,
                last_retrieved_at = ?
            WHERE id IN ({placeholders})
            """,
            (now, *memory_ids)
        )

    async def update_long_term_status(self, memory_id: str, status: str) -> bool:
        """Update the status of a long term memory."""
        cursor = await self._connection.execute(
            "UPDATE long_term_memory SET status = ? WHERE id = ?",
            (status, memory_id)
        )
        return cursor.rowcount > 0


class TaskRepository:
    def __init__(
        self,
        connection: aiosqlite.Connection,
        event_log: list[dict[str, object]] | None = None,
    ) -> None:
        self._connection = connection
        # Every event inserted through this repository is also appended here, so the unit of
        # work can hand them on once (and only if) the transaction commits.
        self._event_log = event_log

    async def insert(
        self,
        *,
        id: str | None = None,
        parent_task_id: str | None = None,
        project_id: str | None = None,
        title: str,
        user_request: str,
        status: str = "queued",
        priority: int = 100,
        metadata: dict[str, object] | None = None,
        claimed_at: str | None = None,
    ) -> str:
        task_id = id or str(uuid4())
        now = _now()
        await self._connection.execute(
            """
            INSERT INTO tasks (
                id, parent_task_id, project_id, title, user_request, 
                status, priority, metadata_json, created_at, updated_at, claimed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                parent_task_id,
                project_id,
                title,
                user_request,
                status,
                priority,
                json.dumps(metadata or {}),
                now,
                now,
                claimed_at,
            ),
        )
        return task_id

    async def get(self, task_id: str) -> dict[str, object] | None:
        cursor = await self._connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
        row = await cursor.fetchone()
        if row:
            data = dict(row)
            data["metadata"] = json.loads(data.pop("metadata_json") or "{}")
            return data
        return None

    async def update(self, task_id: str, **kwargs: object) -> bool:
        if not kwargs:
            return False
        
        allowed_keys = {
            "status", "title", "priority", "metadata_json", "started_at", "completed_at",
            "claimed_at", "final_answer",
        }
        filtered_kwargs = {k: v for k, v in kwargs.items() if k in allowed_keys}
        if not filtered_kwargs:
            return False

        set_clause = ", ".join([f"{k} = ?" for k in filtered_kwargs.keys()])
        values = list(filtered_kwargs.values())
        values.append(_now())
        values.append(task_id)

        cursor = await self._connection.execute(
            f"UPDATE tasks SET {set_clause}, updated_at = ? WHERE id = ?",
            tuple(values),
        )
        return cursor.rowcount > 0

    async def transition(
        self, task_id: str, to_status: str, *, from_statuses: tuple[str, ...], **kwargs: object
    ) -> bool:
        """Atomically move a task to `to_status` only if it is currently in `from_statuses`.

        Returns False (and changes nothing) when the task is missing or in another state,
        so concurrent transitions (e.g. a user cancel) are never overwritten.
        """
        allowed_keys = {
            "title", "priority", "metadata_json", "started_at", "completed_at", "claimed_at",
            "final_answer",
        }
        fields = {k: v for k, v in kwargs.items() if k in allowed_keys}
        set_clause = "".join(f", {k} = ?" for k in fields)
        placeholders = ",".join("?" * len(from_statuses))
        cursor = await self._connection.execute(
            f"UPDATE tasks SET status = ?{set_clause}, updated_at = ? "
            f"WHERE id = ? AND status IN ({placeholders})",
            (to_status, *fields.values(), _now(), task_id, *from_statuses),
        )
        return cursor.rowcount > 0

    async def insert_step(
        self,
        *,
        id: str | None = None,
        task_id: str,
        step_index: int,
        title: str,
        description: str | None = None,
        tool_name: str | None = None,
        input_json: str | None = None,
        status: str = "pending",
        requires_approval: bool = False,
        tool_call_id: str | None = None,
    ) -> str:
        step_id = id or str(uuid4())
        now = _now()
        columns = [
            "id", "task_id", "step_index", "title", "description", "tool_name",
            "input_json", "status", "requires_approval", "created_at", "updated_at",
        ]
        values: list[object] = [
            step_id, task_id, step_index, title, description, tool_name,
            input_json, status, 1 if requires_approval else 0, now, now,
        ]
        if tool_call_id is not None:
            # Named only when given, so this still works on a database from before
            # migration 0016 (the migration tests seed such databases with this method).
            columns.append("tool_call_id")
            values.append(tool_call_id)
        await self._connection.execute(
            f"INSERT INTO task_steps ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' * len(columns))})",
            tuple(values),
        )
        return step_id

    async def get_step_by_tool_call_id(
        self, task_id: str, tool_call_id: str
    ) -> dict[str, object] | None:
        cursor = await self._connection.execute(
            "SELECT * FROM task_steps WHERE task_id = ? AND tool_call_id = ?",
            (task_id, tool_call_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_step(self, step_id: str) -> dict[str, object] | None:
        cursor = await self._connection.execute("SELECT * FROM task_steps WHERE id = ?", (step_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_steps(self, task_id: str) -> list[dict[str, object]]:
        cursor = await self._connection.execute(
            "SELECT * FROM task_steps WHERE task_id = ? ORDER BY step_index ASC", (task_id,)
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def update_step(self, step_id: str, **kwargs: object) -> bool:
        if not kwargs:
            return False
        
        allowed_keys = {"status", "output_json", "error", "attempt_count"}
        filtered_kwargs = {k: v for k, v in kwargs.items() if k in allowed_keys}
        if not filtered_kwargs:
            return False

        set_clause = ", ".join([f"{k} = ?" for k in filtered_kwargs.keys()])
        values = list(filtered_kwargs.values())
        values.append(_now())
        values.append(step_id)

        cursor = await self._connection.execute(
            f"UPDATE task_steps SET {set_clause}, updated_at = ? WHERE id = ?",
            tuple(values),
        )
        return cursor.rowcount > 0

    async def transition_step(
        self, step_id: str, to_status: str, *, from_statuses: tuple[str, ...], **kwargs: object
    ) -> bool:
        """Atomically move a step to `to_status` only if it is currently in `from_statuses`."""
        allowed_keys = {"output_json", "error", "attempt_count"}
        fields = {k: v for k, v in kwargs.items() if k in allowed_keys}
        set_clause = "".join(f", {k} = ?" for k in fields)
        placeholders = ",".join("?" * len(from_statuses))
        cursor = await self._connection.execute(
            f"UPDATE task_steps SET status = ?{set_clause}, updated_at = ? "
            f"WHERE id = ? AND status IN ({placeholders})",
            (to_status, *fields.values(), _now(), step_id, *from_statuses),
        )
        return cursor.rowcount > 0

    async def fail_running_steps(self, task_id: str, error: str) -> int:
        """Mark every step of the task still in 'running' as failed. Returns the count."""
        cursor = await self._connection.execute(
            "UPDATE task_steps SET status = 'failed', error = ?, updated_at = ? "
            "WHERE task_id = ? AND status = 'running'",
            (error, _now(), task_id),
        )
        return cursor.rowcount

    async def insert_event(
        self,
        *,
        id: str | None = None,
        task_id: str,
        step_id: str | None = None,
        event_type: str,
        message: str | None = None,
        payload: dict[str, object] | None = None,
        severity: str = "info",
        correlation_id: str | None = None,
    ) -> str:
        event_id = id or str(uuid4())
        cursor = await self._connection.execute(
            """
            INSERT INTO task_events (
                id, task_id, step_id, event_type, message,
                payload_json, severity, correlation_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                task_id,
                step_id,
                event_type,
                message,
                json.dumps(payload or {}),
                severity,
                correlation_id,
                _now(),
            ),
        )
        if self._event_log is not None:
            self._event_log.append(
                {
                    "seq": cursor.lastrowid,
                    "id": event_id,
                    "task_id": task_id,
                    "step_id": step_id,
                    "event_type": event_type,
                    "message": message,
                    "payload": dict(payload or {}),
                    "severity": severity,
                    "correlation_id": correlation_id,
                }
            )
        return event_id

    async def list_events(self, task_id: str) -> list[dict[str, object]]:
        """All events of the task in the order they were written, each with its `seq`."""
        return await self.list_events_since(task_id, since=0, limit=None)

    async def list_events_since(
        self, task_id: str, *, since: int = 0, limit: int | None = None
    ) -> list[dict[str, object]]:
        """Events written after `since` (a `seq` the caller already has), oldest first.

        `seq` is the table's rowid: it only grows, so it is a stable cursor even when two
        events share a `created_at`.
        """
        sql = (
            "SELECT rowid AS seq, * FROM task_events WHERE task_id = ? AND rowid > ? "
            "ORDER BY rowid ASC"
        )
        params: list[object] = [task_id, since]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        cursor = await self._connection.execute(sql, tuple(params))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def append_message(
        self,
        task_id: str,
        *,
        role: str,
        content: str = "",
        tool_calls: list[dict[str, object]] | None = None,
        tool_call_id: str | None = None,
    ) -> int:
        """Add the next message of the task's conversation with the model; returns its `seq`.

        `seq` counts up from 0 per task. It is taken inside the INSERT, so two writers in one
        transaction cannot pick the same number (the primary key would reject a duplicate).
        """
        if role == "tool" and not tool_call_id:
            raise ValueError("A tool message must name the call it answers (tool_call_id).")
        if role != "tool" and tool_call_id:
            raise ValueError("Only a tool message carries a tool_call_id.")
        if tool_calls and role != "assistant":
            raise ValueError("Only an assistant message carries tool_calls.")
        cursor = await self._connection.execute(
            """
            INSERT INTO task_messages
                (task_id, seq, role, content, tool_calls_json, tool_call_id, created_at)
            SELECT ?, COALESCE(MAX(seq) + 1, 0), ?, ?, ?, ?, ?
            FROM task_messages WHERE task_id = ?
            RETURNING seq
            """,
            (
                task_id,
                role,
                content,
                json.dumps(tool_calls) if tool_calls else None,
                tool_call_id,
                _now(),
                task_id,
            ),
        )
        rows = list(await cursor.fetchall())  # drain the RETURNING cursor: the INSERT is done
        return int(rows[0][0])

    async def list_messages(self, task_id: str) -> list[dict[str, object]]:
        """The task's conversation in order. `tool_calls` is the decoded list (or None)."""
        cursor = await self._connection.execute(
            "SELECT * FROM task_messages WHERE task_id = ? ORDER BY seq ASC", (task_id,)
        )
        messages: list[dict[str, object]] = []
        for row in await cursor.fetchall():
            data = dict(row)
            raw_calls = data.pop("tool_calls_json")
            data["tool_calls"] = json.loads(raw_calls) if raw_calls else None
            messages.append(data)
        return messages


class ApprovalRepository:
    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection

    async def insert(
        self,
        *,
        id: str | None = None,
        task_id: str | None = None,
        step_id: str | None = None,
        action_type: str,
        risk_level: str,
        summary: str,
        action_json: str,
        action_hash: str,
        context_id: str | None = None,
        status: str = "pending",
        expires_at: str | None = None,
    ) -> str:
        approval_id = id or str(uuid4())
        await self._connection.execute(
            """
            INSERT INTO approval_requests (
                id, task_id, step_id, action_type, risk_level, summary, 
                action_json, action_hash, context_id, status, created_at, expires_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                approval_id,
                task_id,
                step_id,
                action_type,
                risk_level,
                summary,
                action_json,
                action_hash,
                context_id,
                status,
                _now(),
                expires_at,
            ),
        )
        return approval_id

    async def get(self, approval_id: str) -> dict[str, Any] | None:
        cursor = await self._connection.execute(
            "SELECT * FROM approval_requests WHERE id = ?", (approval_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_all(
        self, 
        *, 
        status: str | None = None, 
        action_type: str | None = None,
        limit: int = 100,
        offset: int = 0
    ) -> list[dict[str, object]]:
        sql = "SELECT * FROM approval_requests WHERE 1=1"
        params: list[object] = []

        if status:
            sql += " AND status = ?"
            params.append(status)

        if action_type:
            sql += " AND action_type = ?"
            params.append(action_type)

        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        cursor = await self._connection.execute(sql, tuple(params))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def get_stats(self) -> dict[str, object]:
        cursor = await self._connection.execute(
            """
            SELECT 
                COUNT(*) as total,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) as pending,
                SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END) as approved,
                SUM(CASE WHEN status = 'denied' THEN 1 ELSE 0 END) as denied,
                AVG(CASE WHEN status != 'pending' THEN (julianday(decided_at) - julianday(created_at)) * 86400 ELSE NULL END) as avg_time
            FROM approval_requests
            """
        )
        row = await cursor.fetchone()
        return dict(row) if row else {}


    async def update_status(
        self,
        approval_id: str,
        status: str,
        decided_by: str | None = None,
        reason: str | None = None,
        expected_status: str | None = None,
    ) -> bool:
        """Record a decision; with `expected_status`, only if the request is still in it."""
        sql = """
            UPDATE approval_requests
            SET status = ?, decided_at = ?, decided_by = ?, decision_reason = ?
            WHERE id = ?
            """
        params: list[object] = [status, _now(), decided_by, reason, approval_id]
        if expected_status is not None:
            sql += " AND status = ?"
            params.append(expected_status)
        cursor = await self._connection.execute(sql, tuple(params))
        return cursor.rowcount > 0

    async def get_latest_for_step(
        self, task_id: str, step_id: str, action_type: str = "tool"
    ) -> dict[str, Any] | None:
        """Most recent approval request bound to this exact task and step."""
        cursor = await self._connection.execute(
            """
            SELECT * FROM approval_requests
            WHERE task_id = ? AND step_id = ? AND action_type = ?
            ORDER BY created_at DESC, rowid DESC LIMIT 1
            """,
            (task_id, step_id, action_type),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def risk_levels_by_step(self, task_id: str) -> dict[str, str]:
        """Risk level of the latest tool approval request of each step of the task.

        A step that never needed an approval request has no entry."""
        cursor = await self._connection.execute(
            """
            SELECT step_id, risk_level FROM approval_requests
            WHERE task_id = ? AND step_id IS NOT NULL AND action_type = 'tool'
            ORDER BY created_at ASC, rowid ASC
            """,
            (task_id,),
        )
        # Ascending, so the latest request of a step overwrites the earlier ones.
        return {str(row["step_id"]): str(row["risk_level"]) for row in await cursor.fetchall()}

    async def get_latest_for_task(self, task_id: str, action_type: str) -> dict[str, Any] | None:
        """Most recent approval request of `action_type` for the task (e.g. its plan)."""
        cursor = await self._connection.execute(
            """
            SELECT * FROM approval_requests
            WHERE task_id = ? AND action_type = ?
            ORDER BY created_at DESC, rowid DESC LIMIT 1
            """,
            (task_id, action_type),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def is_consumed(self, approval_id: str) -> bool:
        """An approval is consumed once a step execution has started under it.

        The task queue records that start as a 'step_started' event correlated with the
        approval id, written in the same transaction that marks the step running.
        """
        cursor = await self._connection.execute(
            "SELECT 1 FROM task_events "
            "WHERE event_type = 'step_started' AND correlation_id = ? LIMIT 1",
            (approval_id,),
        )
        return await cursor.fetchone() is not None

    async def is_batchable(self, approval_id: str) -> bool:
        """Whether the request was asked as part of a batch.

        The tier is in the payload of the `approval_requested` events correlated with the
        request. No such event, or any tier other than `batch`, means it was not.
        """
        cursor = await self._connection.execute(
            "SELECT payload_json FROM task_events "
            "WHERE event_type = 'approval_requested' AND correlation_id = ?",
            (approval_id,),
        )
        tiers = []
        for row in await cursor.fetchall():
            try:
                payload = json.loads(row["payload_json"] or "null")
            except ValueError:
                return False
            tiers.append(payload.get("tier") if isinstance(payload, dict) else None)
        return bool(tiers) and all(tier == "batch" for tier in tiers)

    async def _first_requested_payload(self, approval_id: str) -> dict[str, Any]:
        """The payload of the request's first `approval_requested` event ({} if none)."""
        cursor = await self._connection.execute(
            "SELECT payload_json FROM task_events "
            "WHERE event_type = 'approval_requested' AND correlation_id = ? "
            "ORDER BY rowid ASC LIMIT 1",
            (approval_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return {}
        try:
            payload = json.loads(row["payload_json"] or "null")
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    async def preview_for(self, approval_id: str) -> dict[str, Any] | None:
        """The preview snapshotted when the request was created (Phase 18, decision 6).

        It is in the payload of the request's first `approval_requested` event; later events
        for the same request repeat it. None if the request has no snapshot."""
        preview = (await self._first_requested_payload(approval_id)).get("preview")
        return preview if isinstance(preview, dict) else None

    async def asked_as(self, approval_id: str) -> dict[str, Any]:
        """The `tier` the request was asked in and its `preview` snapshot (either may be None)."""
        payload = await self._first_requested_payload(approval_id)
        tier = payload.get("tier")
        preview = payload.get("preview")
        return {
            "tier": tier if isinstance(tier, str) else None,
            "preview": preview if isinstance(preview, dict) else None,
        }

    async def asked_by_step(self, task_id: str) -> dict[str, dict[str, Any]]:
        """For each step of the task that was asked about: the `tier` it was asked in and its
        `preview` snapshot (either may be None), from its latest tool approval request."""
        cursor = await self._connection.execute(
            """
            SELECT step_id, id FROM approval_requests
            WHERE task_id = ? AND step_id IS NOT NULL AND action_type = 'tool'
            ORDER BY created_at ASC, rowid ASC
            """,
            (task_id,),
        )
        # Ascending, so the latest request of a step overwrites the earlier ones.
        latest = {str(row["step_id"]): str(row["id"]) for row in await cursor.fetchall()}
        return {
            step_id: await self.asked_as(approval_id) for step_id, approval_id in latest.items()
        }

    async def cancel_pending_for_task(self, task_id: str, reason: str | None = None) -> int:
        cursor = await self._connection.execute(
            """
            UPDATE approval_requests
            SET status = 'cancelled', decided_at = ?, decided_by = 'system', decision_reason = ?
            WHERE task_id = ? AND status = 'pending'
            """,
            (_now(), reason, task_id),
        )
        return cursor.rowcount


class ProcessRegistryRepository:
    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection

    async def register(
        self, id: str, pid: int, task_id: str, command_display: str, status: str, creation_time: float | None = None
    ) -> None:
        await self._connection.execute(
            """
            INSERT INTO process_registry (id, pid, task_id, command_display, status, started_at, creation_time)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (id, pid, task_id, command_display, status, _now(), creation_time),
        )

    async def unregister(self, id: str) -> bool:
        cursor = await self._connection.execute(
            "DELETE FROM process_registry WHERE id = ?", (id,)
        )
        return cursor.rowcount > 0

    async def update_status(self, id: str, status: str) -> bool:
        cursor = await self._connection.execute(
            "UPDATE process_registry SET status = ? WHERE id = ?", (status, id)
        )
        return cursor.rowcount > 0

    async def list_all(self) -> list[dict]:
        cursor = await self._connection.execute("SELECT * FROM process_registry")
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


class StorageRepositories:
    def __init__(
        self,
        connection: aiosqlite.Connection,
        task_event_log: list[dict[str, object]] | None = None,
    ) -> None:
        self.app_state = AppStateRepository(connection)
        self.audit = AuditRepository(connection)
        self.workspaces = WorkspaceRepository(connection)
        self.projects = ProjectRepository(connection)
        self.memory = MemoryRepository(connection)
        self.tasks = TaskRepository(connection, task_event_log)
        self.approvals = ApprovalRepository(connection)
        self.processes = ProcessRegistryRepository(connection)


def _now() -> str:
    return datetime.now(UTC).isoformat()

