"""Evolution states and queries over persisted rounds."""

TERMINAL = ('succeeded', 'not_qualified', 'failed', 'cancelled', 'inconclusive')


def active_runs(db, agent_id=None):
    placeholders = ', '.join('?' for _ in TERMINAL)
    query = f"""SELECT id, json_extract(body, '$.agent_id') AS agent_id
                FROM evolution_runs WHERE json_extract(body, '$.state') NOT IN ({placeholders})"""
    if agent_id is None:
        return db.execute(query, TERMINAL)
    return db.execute(query + " AND json_extract(body, '$.agent_id') = ?", (*TERMINAL, agent_id))
