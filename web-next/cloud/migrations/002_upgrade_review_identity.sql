-- Incremental upgrade for existing D1 databases initialized from schema.sql.
--
-- Adds the append-only review_identity_keys mapping (github:<sha256> ->
-- verified email identity key email:<sha256>) and upgrades the review triggers
-- so independent-review checks reject original-ID equality, unresolved github:
-- identities, and any shared identity key in both directions. The same guard
-- is added to clues.sql for the standalone clue schema.
--
-- No table is dropped, no row is rewritten and existing proposals, review
-- events, topology overrides, rate limits, editor accounts, account_* tables
-- and clue tables are preserved. Re-running is a no-op.
CREATE TABLE IF NOT EXISTS review_identity_keys (
  account_id TEXT NOT NULL, identity_key TEXT NOT NULL,
  PRIMARY KEY(account_id, identity_key)
);
CREATE TRIGGER IF NOT EXISTS review_identity_keys_no_update BEFORE UPDATE ON review_identity_keys BEGIN SELECT RAISE(ABORT,'immutable identity key'); END;
CREATE TRIGGER IF NOT EXISTS review_identity_keys_no_delete BEFORE DELETE ON review_identity_keys BEGIN SELECT RAISE(ABORT,'immutable identity key'); END;
DROP TRIGGER IF EXISTS web_review_check;
CREATE TRIGGER IF NOT EXISTS web_review_check BEFORE INSERT ON web_review_events BEGIN
  SELECT CASE WHEN EXISTS (
    SELECT 1 FROM web_proposals p WHERE p.id=NEW.proposal_id AND (
      p.owner=NEW.actor
      OR (p.owner LIKE 'github:%' AND NOT EXISTS (SELECT 1 FROM review_identity_keys k WHERE k.account_id=p.owner))
      OR (NEW.actor LIKE 'github:%' AND NOT EXISTS (SELECT 1 FROM review_identity_keys k WHERE k.account_id=NEW.actor))
      OR EXISTS (SELECT 1 FROM review_identity_keys a JOIN review_identity_keys b ON b.identity_key=a.identity_key
                 WHERE a.account_id=p.owner AND b.account_id=NEW.actor)
      OR (p.owner LIKE 'email:%' AND EXISTS (SELECT 1 FROM review_identity_keys b WHERE b.account_id=NEW.actor AND b.identity_key=p.owner))
      OR (NEW.actor LIKE 'email:%' AND EXISTS (SELECT 1 FROM review_identity_keys a WHERE a.account_id=p.owner AND a.identity_key=NEW.actor))
    )
  ) THEN RAISE(ABORT,'review conflict') END;
  SELECT CASE WHEN NOT EXISTS (
    SELECT 1 FROM web_proposals WHERE id=NEW.proposal_id AND owner<>NEW.actor AND version=NEW.expected_version
      AND status=NEW.previous_status AND
      ((NEW.action='accept' AND status='pending' AND NEW.new_status='accepted') OR
       (NEW.action='reject' AND status='pending' AND NEW.new_status='rejected') OR
       (NEW.action='revert' AND status IN ('accepted','rejected') AND NEW.new_status='pending'))
  ) THEN RAISE(ABORT,'review conflict') END;
END;
DROP TRIGGER IF EXISTS topology_review_check;
CREATE TRIGGER IF NOT EXISTS topology_review_check BEFORE INSERT ON topology_review_events BEGIN
  SELECT CASE WHEN EXISTS (
    SELECT 1 FROM topology_proposals p WHERE p.id=NEW.proposal_id AND (
      p.owner=NEW.actor
      OR (p.owner LIKE 'github:%' AND NOT EXISTS (SELECT 1 FROM review_identity_keys k WHERE k.account_id=p.owner))
      OR (NEW.actor LIKE 'github:%' AND NOT EXISTS (SELECT 1 FROM review_identity_keys k WHERE k.account_id=NEW.actor))
      OR EXISTS (SELECT 1 FROM review_identity_keys a JOIN review_identity_keys b ON b.identity_key=a.identity_key
                 WHERE a.account_id=p.owner AND b.account_id=NEW.actor)
      OR (p.owner LIKE 'email:%' AND EXISTS (SELECT 1 FROM review_identity_keys b WHERE b.account_id=NEW.actor AND b.identity_key=p.owner))
      OR (NEW.actor LIKE 'email:%' AND EXISTS (SELECT 1 FROM review_identity_keys a WHERE a.account_id=p.owner AND a.identity_key=NEW.actor))
    )
  ) THEN RAISE(ABORT,'review conflict') END;
  SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM topology_proposals p WHERE p.id=NEW.proposal_id
    AND p.owner<>NEW.actor AND p.version=NEW.expected_version AND
    ((NEW.action IN ('accept','reject') AND p.status='pending') OR
     (NEW.action='revert' AND p.status IN ('accepted','rejected'))))
    THEN RAISE(ABORT,'review conflict') END;
  SELECT CASE WHEN EXISTS (
    SELECT 1 FROM topology_proposals p, json_each(p.changes) c
    LEFT JOIN topology_features f ON f.year=p.year AND f.level=p.level AND f.province=p.province
      AND f.feature_id=json_extract(c.value,'$.id')
    WHERE p.id=NEW.proposal_id AND (NEW.action='accept' OR (NEW.action='revert' AND p.status='accepted'))
      AND coalesce(f.version,0) <> json_extract(c.value,'$.version') + CASE WHEN NEW.action='revert' THEN 1 ELSE 0 END
  ) THEN RAISE(ABORT,'version conflict') END;
END;
DROP TRIGGER IF EXISTS topology_review_apply;
CREATE TRIGGER IF NOT EXISTS topology_review_apply AFTER INSERT ON topology_review_events BEGIN
  DELETE FROM topology_features
    WHERE NEW.action='revert' AND EXISTS (
      SELECT 1 FROM topology_proposals p, json_each(p.changes) c
      WHERE p.id=NEW.proposal_id AND p.status='accepted'
        AND topology_features.year=p.year AND topology_features.level=p.level
        AND topology_features.province=p.province AND topology_features.feature_id=json_extract(c.value,'$.id')
        AND json_extract(c.value,'$.version')=0
    );
  INSERT INTO topology_features(year,level,province,feature_id,feature,version)
    SELECT p.year,p.level,p.province,json_extract(c.value,'$.id'),
      json_extract(c.value,CASE WHEN NEW.action='accept' THEN '$.after' ELSE '$.before' END),
      json_extract(c.value,'$.version') + CASE WHEN NEW.action='accept' THEN 1 ELSE 0 END
    FROM topology_proposals p, json_each(p.changes) c WHERE p.id=NEW.proposal_id
      AND (NEW.action='accept' OR (NEW.action='revert' AND p.status='accepted' AND json_extract(c.value,'$.version')>0))
    ON CONFLICT(year,level,province,feature_id) DO UPDATE SET feature=excluded.feature,version=excluded.version;
  DELETE FROM topology_neighbors WHERE (year,level,province) IN
    (SELECT year,level,province FROM topology_proposals WHERE id=NEW.proposal_id AND
      (NEW.action='accept' OR (NEW.action='revert' AND status='accepted')))
    AND feature_id IN (SELECT n.key FROM topology_proposals p, json_each(p.neighbors) n WHERE p.id=NEW.proposal_id);
  INSERT INTO topology_neighbors(year,level,province,feature_id,neighbor_id)
    SELECT p.year,p.level,p.province,n.key,v.value FROM topology_proposals p,
      json_each(CASE WHEN NEW.action='accept' THEN p.neighbors ELSE p.old_neighbors END) n, json_each(n.value) v
    WHERE p.id=NEW.proposal_id AND (NEW.action='accept' OR (NEW.action='revert' AND p.status='accepted'));
  UPDATE topology_proposals SET status=CASE NEW.action WHEN 'accept' THEN 'accepted' WHEN 'reject' THEN 'rejected' ELSE 'pending' END,
    version=version+1 WHERE id=NEW.proposal_id;
END;
