export async function loadLayer(year, level, province, signal) {
  const params = new URLSearchParams({ year: String(year ?? ''), level: String(level ?? ''), province: level === 'province' ? 'all' : String(province ?? '') })
  const response = await fetch(`/api/topology?${params}`, {
    headers: { Accept: 'application/json' }, credentials: 'same-origin', signal
  })
  if (!response.ok) throw new Error('地图数据暂时未能加载，请重试。')
  const data = await response.json()
  if (!data || data.type !== 'FeatureCollection' || !Array.isArray(data.features)) {
    throw new Error('地图数据格式不正确，请重试。')
  }
  return data.features
}
