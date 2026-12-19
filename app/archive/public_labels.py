"""Publication predicates for canonical archive subjects and legacy citations."""

# Public legacy mentions must cite the canonical phrase. Old alias matches remain
# available for maintenance, but generic aliases must not inflate public counts.
# Escape every regex metacharacter in the stored label before matching.
PUBLIC_LEGACY_MENTION = r"""
    m.start_ms >= 0 AND m.end_ms > m.start_ms
    AND m.snippet ~* (
        '(?<![[:alnum:]_])' || regexp_replace(btrim(t.label), '([^[:alnum:]_[:space:]])', '\\\1', 'g') || '(?![[:alnum:]_])'
    )
"""

PUBLIC_LABEL = """
    l.status = 'published' AND (
        l.source IN ('admin', 'seed', 'hybrid') OR EXISTS (
            SELECT 1 FROM archive_label_feedback f
            WHERE f.label_id = l.id
              AND f.action IN ('approve', 'publish')
              AND (f.user_id IS NOT NULL OR f.new_value->>'review_origin' = 'editorial')
              AND (
                  f.new_value->>'editorial_change_id' IS NULL OR NOT EXISTS (
                      SELECT 1 FROM archive_label_feedback undo
                      WHERE undo.label_id = f.label_id AND undo.action = 'editorial_undo'
                        AND undo.new_value->>'undo_id' = f.new_value->>'editorial_change_id'
                  )
              )
        )
    )
"""

# Matches in the pre-show music are lyrics, not subjects of the broadcast.
#
# Earlier alias extraction published some windows on a bare name before the
# alias was marked ambiguous. A human can still approve an individual window.
PUBLIC_ASSIGNMENT = """
    a.status IN ('auto_published', 'admin_approved') AND a.publish_tier IN ('gold', 'silver')
    AND NOT EXISTS (
        SELECT 1 FROM videos pre WHERE pre.id = a.video_id
          AND CASE WHEN a.unit_type = 'chapter' THEN a.end_ms <= pre.content_start_ms
                   ELSE a.start_ms < pre.content_start_ms END
    )
    AND (
        a.unit_type <> 'chapter' OR EXISTS (
            SELECT 1 FROM archive_video_chapters c
            WHERE c.id = a.chapter_id AND c.video_id = a.video_id AND c.status = 'published'
        )
    )
    AND (
        a.status = 'admin_approved' OR a.source <> 'alias' OR
        (a.label_id, coalesce(lower(a.evidence->0->>'matched_alias'), '')) NOT IN (
            SELECT label_id, normalized_alias FROM archive_label_aliases WHERE is_ambiguous OR status <> 'active'
            UNION ALL SELECT label_id, lower(alias) FROM archive_label_aliases WHERE is_ambiguous OR status <> 'active'
        )
    )
"""
