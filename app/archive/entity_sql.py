"""SQL for finding the evidence and aliases attached to a canonical label."""

# The outer query supplies l.id. UNION also bounds traversal for old cyclic data.
LABEL_FAMILY = """
    WITH RECURSIVE family(label_id) AS (
        SELECT l.id
        UNION
        SELECT child.id
        FROM archive_labels child
        JOIN family ON child.canonical_id = family.label_id
        WHERE child.status = 'merged'
    )
    SELECT label_id FROM family
"""

# The outer query supplies a.label_id. Follow only explicit editorial merges.
ASSIGNMENT_LABEL_ROOT = """
    WITH RECURSIVE lineage(id, canonical_id, status) AS (
        SELECT src.id, src.canonical_id, src.status FROM archive_labels src WHERE src.id = a.label_id
        UNION
        SELECT parent.id, parent.canonical_id, parent.status
        FROM archive_labels parent JOIN lineage ON parent.id = lineage.canonical_id
        WHERE lineage.status = 'merged'
    )
    SELECT id FROM lineage WHERE status <> 'merged'
"""
