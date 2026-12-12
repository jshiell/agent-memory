"""The four memory tools. Each takes an open connection and returns plain data."""

TITLE_PROMPT_CHARS = 120


def sessions_list(conn, project: str | None = None, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        """
        select f.project, f.session_id,
               count(e.id), min(e.timestamp), max(e.timestamp),
               max(case when f.is_sidechain = 0 then f.title end),
               (select e2.text from events e2 join files f2 on f2.id = e2.file_id
                 where f2.project = f.project and f2.session_id = f.session_id
                   and e2.role = 'user' and e2.is_meta = 0 and e2.is_tool_result = 0
                 order by e2.timestamp, e2.file_id, e2.offset limit 1)
        from files f left join events e on e.file_id = f.id
        where (:project is null or f.project = :project)
        group by f.project, f.session_id
        having count(e.id) > 0
        order by max(e.timestamp) desc, f.session_id
        limit :limit
        """,
        {"project": project, "limit": limit},
    ).fetchall()
    return [
        {
            "project": project_name,
            "session_id": session_id,
            "event_count": count,
            "first_timestamp": first,
            "last_timestamp": last,
            "title": title or (prompt or "")[:TITLE_PROMPT_CHARS],
        }
        for project_name, session_id, count, first, last, title, prompt in rows
    ]
