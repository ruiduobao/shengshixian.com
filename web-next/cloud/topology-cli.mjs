import { readFileSync } from 'node:fs'

try {
  const { replay } = await import('./topology-core.mjs')
  const input = readFileSync(0)
  if (input.length > 8 * 1024 * 1024) throw new Error('输入体积超限')
  const result = replay(JSON.parse(input.toString('utf8')))
  process.stdout.write(JSON.stringify(result) + '\n')
} catch (error) {
  const message = typeof error?.message === 'string' && /^[\u3400-\u9fff\s，。！？、：；（）0-9]+$/.test(error.message) ? error.message : '输入无效或拓扑操作失败'
  process.stderr.write(message + '\n')
  process.exitCode = 1
}
