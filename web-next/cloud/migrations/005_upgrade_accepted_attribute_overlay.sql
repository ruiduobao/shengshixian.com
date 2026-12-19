-- Incremental upgrade for existing D1 databases initialized from schema.sql
-- (apply after 001, 002, 003 and optional 004 public_clues). Adds atomic
-- accepted attribute overlays for public name/code fields plus reproducible
-- review/data clocks. No existing table is dropped or altered and no existing
-- proposal row is rewritten.
--
-- Contract:
--   * Only independently reviewed name/code proposals accepted after this
--     migration (with a web_proposal_baselines row captured at submission) can
--     write a reviewed_attribute_patches row. Old accepted proposals without a
--     baseline stay history-only and are never backfilled.
--   * base_ref is the full original-precision selected feature digest;
--     base_identity_ref is the public identity/public attribute digest. Native
--     proposal baselines also bind base_source, base_precision,
--     base_root_version and base_active_version. Original precision is the
--     only forward source; old historical rows are never backfilled or migrated.
--   * Approval relookups the live published source before inserting the accept
--     event (see proposals.mjs), including the first accept with no existing
--     reviewed_attribute_patches row.
--   * note and geometry proposals stay history/review-list only; geometry is
--     still applied exclusively by the existing topology review triggers and
--     checkBase/base-lock rules.
--   * All overlay mutations happen inside the INSERT INTO web_review_events
--     trigger transaction, so approval + per-feature version + patch are atomic.
--   * Viewed overlay changes bump reviewed_overlay_clock.data_version; every
--     review event bumps review_version. Re-running is intended as a no-op.
--
-- Trigger order note: SQLite does not guarantee relative order among multiple
-- AFTER INSERT triggers. The clock trigger therefore derives the previous
-- status from the append-only web_review_events sequence and never depends on
-- rows written by web_attribute_accept/web_attribute_revert.

CREATE TABLE IF NOT EXISTS web_proposal_baselines (
  proposal_id INTEGER PRIMARY KEY REFERENCES web_proposals(id),
  base_ref TEXT NOT NULL CHECK(length(base_ref) > 0),
  base_identity_ref TEXT NOT NULL CHECK(length(base_identity_ref) > 0),
  base_source TEXT NOT NULL DEFAULT 'direct' CHECK(base_source IN ('native','packages','direct')),
  base_precision TEXT NOT NULL DEFAULT 'unknown' CHECK(base_precision IN ('native','simplified','unknown')),
  base_root_version TEXT,
  base_active_version TEXT,
  base_geo_version INTEGER NOT NULL CHECK(base_geo_version >= 0),
  base_attr_version INTEGER NOT NULL CHECK(base_attr_version >= 0),
  created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS web_proposal_baselines_no_update BEFORE UPDATE ON web_proposal_baselines BEGIN SELECT RAISE(ABORT,'immutable proposal baseline'); END;
CREATE TRIGGER IF NOT EXISTS web_proposal_baselines_no_delete BEFORE DELETE ON web_proposal_baselines BEGIN SELECT RAISE(ABORT,'immutable proposal baseline'); END;

-- Current compact per-feature public attribute patch. Keys are limited to
-- name/code; an empty {} row after a revert is kept as a monotonic version
-- tombstone so stale proposals cannot reuse an old version.
CREATE TABLE IF NOT EXISTS reviewed_attribute_patches (
  year INTEGER NOT NULL, level TEXT NOT NULL, province TEXT NOT NULL, feature_id TEXT NOT NULL,
  patch TEXT NOT NULL CHECK(json_valid(patch)),
  version INTEGER NOT NULL CHECK(version > 0),
  base_ref TEXT NOT NULL CHECK(length(base_ref) > 0),
  base_identity_ref TEXT NOT NULL CHECK(length(base_identity_ref) > 0),
  base_source TEXT NOT NULL DEFAULT 'direct' CHECK(base_source IN ('native','packages','direct')),
  base_precision TEXT NOT NULL DEFAULT 'unknown' CHECK(base_precision IN ('native','simplified','unknown')),
  base_root_version TEXT,
  base_active_version TEXT,
  last_event_id INTEGER NOT NULL,
  last_proposal_id INTEGER,
  reviewed_at TEXT NOT NULL,
  PRIMARY KEY(year,level,province,feature_id)
);

-- Per accepted name/code proposal: enough to enforce latest-version revert and
-- restore the exact previous patch without touching R2 or whole layers.
CREATE TABLE IF NOT EXISTS reviewed_attribute_applied (
  proposal_id INTEGER PRIMARY KEY REFERENCES web_proposals(id),
  year INTEGER NOT NULL, level TEXT NOT NULL, province TEXT NOT NULL, feature_id TEXT NOT NULL,
  field TEXT NOT NULL CHECK(field IN ('name','code')),
  base_ref TEXT NOT NULL CHECK(length(base_ref) > 0),
  base_identity_ref TEXT NOT NULL CHECK(length(base_identity_ref) > 0),
  before_patch TEXT NOT NULL CHECK(json_valid(before_patch)),
  after_patch TEXT NOT NULL CHECK(json_valid(after_patch)),
  applied_version INTEGER NOT NULL CHECK(applied_version > 0),
  accept_event_id INTEGER NOT NULL,
  active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
  reverted_event_id INTEGER
);

-- Reproducible monotonic pair: data_version changes only when public overlay
-- data changes; review_version changes on every review event for the scope.
CREATE TABLE IF NOT EXISTS reviewed_overlay_clock (
  year INTEGER NOT NULL, level TEXT NOT NULL, province TEXT NOT NULL,
  data_version INTEGER NOT NULL DEFAULT 0 CHECK(data_version >= 0),
  review_version INTEGER NOT NULL DEFAULT 0 CHECK(review_version >= 0),
  PRIMARY KEY(year,level,province)
);

CREATE TRIGGER IF NOT EXISTS web_attribute_accept AFTER INSERT ON web_review_events
WHEN NEW.action='accept' AND NEW.previous_status='pending' AND NEW.new_status='accepted'
BEGIN
  SELECT CASE WHEN EXISTS (
    SELECT 1 FROM web_proposals p
    WHERE p.id=NEW.proposal_id AND p.field IN ('name','code')
      AND NOT EXISTS (SELECT 1 FROM web_proposal_baselines b WHERE b.proposal_id=p.id)
  ) THEN RAISE(ABORT,'baseline conflict') END;

  SELECT CASE WHEN EXISTS (
    SELECT 1 FROM web_proposals p
    JOIN web_proposal_baselines b ON b.proposal_id=p.id
    LEFT JOIN topology_features tf ON tf.year=p.year AND tf.level=p.level
      AND tf.province=(CASE WHEN p.level='province' THEN 'all' ELSE p.province END)
      AND tf.feature_id=p.feature_id
    LEFT JOIN reviewed_attribute_patches rp ON rp.year=p.year AND rp.level=p.level
      AND rp.province=p.province AND rp.feature_id=p.feature_id
    WHERE p.id=NEW.proposal_id AND p.field IN ('name','code')
      AND (
        COALESCE(tf.version,0) <> b.base_geo_version
        OR COALESCE(rp.version,0) <> b.base_attr_version
        OR (rp.feature_id IS NOT NULL AND rp.base_ref <> b.base_ref)
        OR (rp.feature_id IS NOT NULL AND rp.base_identity_ref <> b.base_identity_ref)
        OR (rp.feature_id IS NOT NULL AND rp.base_source <> b.base_source)
        OR (rp.feature_id IS NOT NULL AND rp.base_precision <> b.base_precision)
        OR (rp.feature_id IS NOT NULL AND COALESCE(rp.base_root_version,'') <> COALESCE(b.base_root_version,''))
        OR (rp.feature_id IS NOT NULL AND COALESCE(rp.base_active_version,'') <> COALESCE(b.base_active_version,''))
        OR (rp.feature_id IS NOT NULL
            AND json_type(rp.patch, '$.' || p.field) IS NOT NULL
            AND json_extract(rp.patch, '$.' || p.field) IS NOT p.old_value)
      )
  ) THEN RAISE(ABORT,'version conflict') END;

  INSERT INTO reviewed_attribute_applied(
    proposal_id,year,level,province,feature_id,field,base_ref,base_identity_ref,before_patch,after_patch,
    applied_version,accept_event_id,active
  )
  SELECT p.id,p.year,p.level,p.province,p.feature_id,p.field,
    COALESCE(rp.base_ref,b.base_ref),COALESCE(rp.base_identity_ref,b.base_identity_ref),COALESCE(rp.patch,'{}'),
    json_set(COALESCE(rp.patch,'{}'), '$.' || p.field, p.new_value),
    COALESCE(rp.version,0)+1,NEW.id,1
  FROM web_proposals p
  JOIN web_proposal_baselines b ON b.proposal_id=p.id
  LEFT JOIN reviewed_attribute_patches rp ON rp.year=p.year AND rp.level=p.level
    AND rp.province=p.province AND rp.feature_id=p.feature_id
  WHERE p.id=NEW.proposal_id AND p.field IN ('name','code');

  UPDATE reviewed_attribute_patches
  SET patch = json_set(
        patch,
        '$.' || (SELECT p.field FROM web_proposals p WHERE p.id=NEW.proposal_id),
        (SELECT p.new_value FROM web_proposals p WHERE p.id=NEW.proposal_id)
      ),
      version = version + 1,
      last_event_id = NEW.id,
      last_proposal_id = NEW.proposal_id,
      reviewed_at = NEW.created_at
  WHERE EXISTS (
    SELECT 1 FROM web_proposals p
    WHERE p.id=NEW.proposal_id AND p.field IN ('name','code')
      AND p.year=reviewed_attribute_patches.year AND p.level=reviewed_attribute_patches.level
      AND p.province=reviewed_attribute_patches.province AND p.feature_id=reviewed_attribute_patches.feature_id
  );

  INSERT INTO reviewed_attribute_patches(
    year,level,province,feature_id,patch,version,base_ref,base_identity_ref,
    base_source,base_precision,base_root_version,base_active_version,
    last_event_id,last_proposal_id,reviewed_at
  )
  SELECT p.year,p.level,p.province,p.feature_id,
    json_set('{}', '$.' || p.field, p.new_value),1,b.base_ref,b.base_identity_ref,
    b.base_source,b.base_precision,b.base_root_version,b.base_active_version,
    NEW.id,p.id,NEW.created_at
  FROM web_proposals p
  JOIN web_proposal_baselines b ON b.proposal_id=p.id
  WHERE p.id=NEW.proposal_id AND p.field IN ('name','code')
    AND NOT EXISTS (
      SELECT 1 FROM reviewed_attribute_patches rp
      WHERE rp.year=p.year AND rp.level=p.level AND rp.province=p.province AND rp.feature_id=p.feature_id
    );
END;

CREATE TRIGGER IF NOT EXISTS web_attribute_revert AFTER INSERT ON web_review_events
WHEN NEW.action='revert' AND NEW.new_status='pending'
BEGIN
  SELECT CASE WHEN EXISTS (
    SELECT 1 FROM reviewed_attribute_applied a
    LEFT JOIN reviewed_attribute_patches rp ON rp.year=a.year AND rp.level=a.level
      AND rp.province=a.province AND rp.feature_id=a.feature_id
    WHERE a.proposal_id=NEW.proposal_id AND a.active=1
      AND (SELECT e.action FROM web_review_events e
           WHERE e.proposal_id=NEW.proposal_id AND e.id<NEW.id ORDER BY e.id DESC LIMIT 1)='accept'
      AND (
        rp.feature_id IS NULL
        OR rp.patch <> a.after_patch
        OR EXISTS (SELECT 1 FROM reviewed_attribute_applied later
          WHERE later.year=a.year AND later.level=a.level AND later.province=a.province
            AND later.feature_id=a.feature_id AND later.active=1 AND later.accept_event_id > a.accept_event_id)
      )
  ) THEN RAISE(ABORT,'version conflict') END;

  UPDATE reviewed_attribute_patches
  SET patch = (SELECT a.before_patch FROM reviewed_attribute_applied a
               WHERE a.proposal_id=NEW.proposal_id AND a.active=1),
      version = version + 1,
      last_event_id = NEW.id,
      last_proposal_id = NEW.proposal_id,
      reviewed_at = NEW.created_at
  WHERE EXISTS (
    SELECT 1 FROM reviewed_attribute_applied a
    WHERE a.proposal_id=NEW.proposal_id AND a.active=1
      AND a.year=reviewed_attribute_patches.year AND a.level=reviewed_attribute_patches.level
      AND a.province=reviewed_attribute_patches.province AND a.feature_id=reviewed_attribute_patches.feature_id
      AND (SELECT e.action FROM web_review_events e
           WHERE e.proposal_id=NEW.proposal_id AND e.id<NEW.id ORDER BY e.id DESC LIMIT 1)='accept'
      AND NOT EXISTS (SELECT 1 FROM reviewed_attribute_applied later
        WHERE later.year=reviewed_attribute_patches.year AND later.level=reviewed_attribute_patches.level
          AND later.province=reviewed_attribute_patches.province AND later.feature_id=reviewed_attribute_patches.feature_id
          AND later.active=1 AND later.accept_event_id > a.accept_event_id)
  );

  UPDATE reviewed_attribute_applied
  SET active=0, reverted_event_id=NEW.id
  WHERE proposal_id=NEW.proposal_id AND active=1
    AND (SELECT e.action FROM web_review_events e
         WHERE e.proposal_id=NEW.proposal_id AND e.id<NEW.id ORDER BY e.id DESC LIMIT 1)='accept'
    AND NOT EXISTS (SELECT 1 FROM reviewed_attribute_applied later
      WHERE later.year=reviewed_attribute_applied.year AND later.level=reviewed_attribute_applied.level
        AND later.province=reviewed_attribute_applied.province AND later.feature_id=reviewed_attribute_applied.feature_id
        AND later.active=1 AND later.accept_event_id > reviewed_attribute_applied.accept_event_id);
END;

CREATE TRIGGER IF NOT EXISTS topology_overlay_clock AFTER INSERT ON topology_review_events
BEGIN
  UPDATE reviewed_overlay_clock
  SET data_version = data_version + CASE
        WHEN NEW.action='accept' THEN 1
        WHEN NEW.action='revert' AND (
          SELECT e.action FROM topology_review_events e
          WHERE e.proposal_id=NEW.proposal_id AND e.id<NEW.id ORDER BY e.id DESC LIMIT 1
        )='accept' THEN 1
        ELSE 0 END,
      review_version = review_version + 1
  WHERE EXISTS (
    SELECT 1 FROM topology_proposals p WHERE p.id=NEW.proposal_id
      AND p.year=reviewed_overlay_clock.year AND p.level=reviewed_overlay_clock.level
      AND p.province=reviewed_overlay_clock.province
  );
  INSERT INTO reviewed_overlay_clock(year,level,province,data_version,review_version)
  SELECT p.year,p.level,p.province,
    CASE WHEN NEW.action='accept' THEN 1
         WHEN NEW.action='revert' AND (
           SELECT e.action FROM topology_review_events e
           WHERE e.proposal_id=NEW.proposal_id AND e.id<NEW.id ORDER BY e.id DESC LIMIT 1
         )='accept' THEN 1
         ELSE 0 END,
    1
  FROM topology_proposals p WHERE p.id=NEW.proposal_id
    AND NOT EXISTS (
      SELECT 1 FROM reviewed_overlay_clock c
      WHERE c.year=p.year AND c.level=p.level AND c.province=p.province
    );
END;

CREATE TRIGGER IF NOT EXISTS web_attribute_clock AFTER INSERT ON web_review_events
BEGIN
  UPDATE reviewed_overlay_clock
  SET data_version = data_version + CASE
        WHEN (SELECT p.field FROM web_proposals p WHERE p.id=NEW.proposal_id) IN ('name','code')
         AND (NEW.action='accept' OR (NEW.action='revert' AND (
              SELECT e.action FROM web_review_events e
              WHERE e.proposal_id=NEW.proposal_id AND e.id<NEW.id ORDER BY e.id DESC LIMIT 1
            )='accept'))
        THEN 1 ELSE 0 END,
      review_version = review_version + 1
  WHERE EXISTS (
    SELECT 1 FROM web_proposals p WHERE p.id=NEW.proposal_id
      AND p.year=reviewed_overlay_clock.year AND p.level=reviewed_overlay_clock.level
      AND p.province=reviewed_overlay_clock.province
  );
  INSERT INTO reviewed_overlay_clock(year,level,province,data_version,review_version)
  SELECT p.year,p.level,p.province,
    CASE WHEN p.field IN ('name','code')
         AND (NEW.action='accept' OR (NEW.action='revert' AND (
              SELECT e.action FROM web_review_events e
              WHERE e.proposal_id=NEW.proposal_id AND e.id<NEW.id ORDER BY e.id DESC LIMIT 1
            )='accept'))
        THEN 1 ELSE 0 END,
    1
  FROM web_proposals p WHERE p.id=NEW.proposal_id
    AND NOT EXISTS (
      SELECT 1 FROM reviewed_overlay_clock c
      WHERE c.year=p.year AND c.level=p.level AND c.province=p.province
    );
END;
