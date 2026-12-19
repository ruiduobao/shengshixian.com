-- Published map catalog schema for the independent D1 binding MAP_CATALOG.
-- Stores only externally published layer links (existing Zenodo record
-- 22179207 source); native status remains in the native-meta data.
-- This file is standalone and safe to apply repeatedly.
-- A populated deployment must contain exactly one map_catalog_state row
-- (singleton = 1); an early year with no published rows is a valid empty hit.

CREATE TABLE IF NOT EXISTS map_published_layers (
  year INTEGER NOT NULL,
  level TEXT NOT NULL,
  format TEXT NOT NULL,
  filename TEXT NOT NULL,
  url TEXT NOT NULL,
  bytes INTEGER NOT NULL,
  record_md5 TEXT NOT NULL,
  PRIMARY KEY (year, level)
);

CREATE TABLE IF NOT EXISTS map_catalog_state (
  singleton INTEGER NOT NULL DEFAULT 1 PRIMARY KEY CHECK (singleton = 1),
  record_id INTEGER NOT NULL,
  source_sha256 TEXT NOT NULL
);
