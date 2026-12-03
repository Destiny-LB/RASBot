"""Identify one member of a baseline/candidate pair with a stable request identity."""
import uuid


def next_paired_task(run):
    index = len(run['trials'])
    role = ('baseline', 'candidate')[index % 2]
    slug = run['slugs'][index // 2]
    request_id = uuid.uuid5(uuid.NAMESPACE_URL, f"rasbot:{run['id']}:{index}:{slug}:{role}").hex
    return role, slug, request_id
