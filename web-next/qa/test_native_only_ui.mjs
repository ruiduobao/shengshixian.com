import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'

const read = (name) => readFile(new URL(name, import.meta.url), 'utf8')

const guide = await read('../src/views/Guide.vue')
const downloads = await read('../src/views/Downloads.vue')
const batch = await read('../src/components/BatchDownload.vue')

for (const [name, text] of [['Guide.vue', guide], ['Downloads.vue', downloads], ['BatchDownload.vue', batch]]) {
  assert.equal(/公开简化版|边界经过简化|旧版简化|public-simplified/.test(text), false, `${name} still exposes simplified copy or markers`)
}

assert.match(guide, /不提供简化版/)
assert.match(guide, /团队修订后的原始精度/)
assert.match(downloads, /if \(listingPrecision !== 'native'\) return \{ listingPrecision, entries: \[\] \}/)
assert.equal(/allPublicSimplified|simplifiedListing/.test(downloads + batch), false)

console.log('PASS native-only UI copy and listing gate')
