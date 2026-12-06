const paths = {
  map: '<path d="m3 5 6-2 6 3 6-2v15l-6 2-6-3-6 2zM9 3v15m6-12v15"/>',
  stack: '<path d="m3 8 9-5 9 5-9 5zM3 12l9 5 9-5M3 16l9 5 9-5"/>',
  queue:
    '<rect x="4" y="5" width="16" height="15" rx="2"/><path d="M8 10h8m-8 5h6M9 3h6"/>',
  history: '<path d="M3 5v5h5m-4 0a8 8 0 1 1 1 7m7-10v5l3 2"/>',
  search: '<circle cx="10" cy="10" r="6"/><path d="m15 15 5 5"/>',
  pin: '<path d="M19 10c0 5-7 11-7 11S5 15 5 10a7 7 0 1 1 14 0Z"/><circle cx="12" cy="10" r="2"/>',
  nodes:
    '<path d="m6 6 12 2-2 11-12-4z"/><rect x="4" y="4" width="4" height="4" fill="white"/><rect x="16" y="6" width="4" height="4" fill="white"/><rect x="2" y="13" width="4" height="4" fill="white"/><rect x="14" y="17" width="4" height="4" fill="white"/>',
  polygon: '<path d="m4 10 7-6 7 2 3 9-8 5-9-4z"/><path d="m8 13 4-5 5 3"/>',
  pointer: '<path d="m5 3 14 10-7 1-3 7z"/>',
  hand: '<path d="M7 12V7a1.5 1.5 0 0 1 3 0v4-6a1.5 1.5 0 1 1 3 0v6-5a1.5 1.5 0 1 1 3 0v6-3a1.5 1.5 0 1 1 3 0v6c0 6-7 8-10 4l-5-6c-1-2 1-3 3-1l1 1"/>',
  eye: '<path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="2.7"/>',
  calendar:
    '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M7 3v4m10-4v4M4 10h16"/>',
  database:
    '<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v7c0 4 16 4 16 0V5M4 12v6c0 4 16 4 16 0v-6"/>',
  'arrow-right': '<path d="M4 12h15m-6-6 6 6-6 6"/>',
  back: '<path d="M20 12H5m6-6-6 6 6 6"/>',
  focus:
    '<path d="M3 9V4h5m8 0h5v5m0 7v5h-5m-8 0H3v-5"/><circle cx="12" cy="12" r="2"/>',
  close: '<path d="m5 5 14 14M19 5 5 19"/>',
  edit: '<path d="m4 16-1 5 5-1L20 8l-4-4zM13 7l4 4"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 10v6m0-10v1"/>',
  check: '<path d="m4 12 5 5L20 6"/>',
  compare: '<path d="M12 3v18M3 6h6v12H3zm12 0h6v12h-6z"/>',
};
export function icon(name) {
  return `<svg class="ico" aria-hidden="true" viewBox="0 0 24 24">${
    paths[name] || paths.polygon
  }</svg>`;
}
export function paintIcons(root = document) {
  root.querySelectorAll('i[data-icon]').forEach((el) => {
    el.outerHTML = icon(el.dataset.icon);
  });
}
