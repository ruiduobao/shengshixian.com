<script>
import NavLink from '@theme/components/NavLink.vue'

export default {
  functional: true,
  props: ['item'],
  render(h, { data, parent, props }) {
    const download = h(NavLink, { ...data, props })
    const editorUrl = parent.$themeConfig.editorUrl
    if (!editorUrl) return download

    return h('span', { class: 'ctamap-home-actions' }, [
      download,
      h('a', {
        class: 'ctamap-home-editor',
        attrs: { href: editorUrl, target: '_blank', rel: 'noopener noreferrer' },
      }, [
        parent.$lang === 'en-US' ? 'Online Map Editor' : '在线地图编辑',
        h('OutboundLink'),
      ]),
    ])
  },
}
</script>
