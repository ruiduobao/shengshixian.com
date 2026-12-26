// Refuse implicit serving/copying of unreviewed public parent-relation shards.
//
// The reviewed relation data is external (--relations-root /
// CTAMAP_RELATIONS_ROOT).  A non-empty public/relations directory is an
// unreviewed implicit input: Vite must fail closed instead of mounting it in
// dev or copying it into dist.  This guard only reads directory metadata and
// NEVER removes or modifies the original tree.
import fs from 'node:fs';
import path from 'node:path';

export function assertNoImplicitPublicRelations(publicDir) {
  if (!publicDir) return;
  const target = path.join(publicDir, 'relations');
  let info;
  try {
    info = fs.lstatSync(target);
  } catch (error) {
    if (error && error.code === 'ENOENT') return;
    throw error;
  }
  if (info.isSymbolicLink()) {
    throw new Error(
      'public/relations is a symbolic link; refusing implicit relation access. ' +
      'Use the explicit external relations root (--relations-root / CTAMAP_RELATIONS_ROOT).'
    );
  }
  if (!info.isDirectory()) {
    throw new Error(
      'public/relations is not a regular directory; refusing implicit relation access. ' +
      'Use the explicit external relations root (--relations-root / CTAMAP_RELATIONS_ROOT).'
    );
  }
  if (fs.readdirSync(target).length > 0) {
    throw new Error(
      'public/relations contains unreviewed relation files; refusing implicit dev/build access. ' +
      'Keep shards in the explicit external relations root (--relations-root / CTAMAP_RELATIONS_ROOT); ' +
      'this guard never deletes the original tree.'
    );
  }
}

export function relationsPublicGuardPlugin() {
  let publicDir = '';
  return {
    name: 'ctamap-relations-public-guard',
    configResolved(config) {
      publicDir = config && config.publicDir ? String(config.publicDir) : '';
      assertNoImplicitPublicRelations(publicDir);
    },
    buildStart() {
      assertNoImplicitPublicRelations(publicDir);
    },
  };
}
