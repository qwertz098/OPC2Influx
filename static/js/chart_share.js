/* Copy or download the chart as PNG / SVG, and (History) share the view as a link.
 *
 * The page defines shareSpec() → {chart, caption, items: [{name, color}], file}
 * and, for links, shareLink(fixed) → Promise<string>.
 * The image is one SVG: caption on top, the chart (rendered once more by ECharts'
 * SVG renderer), the legend below (the page's legend is HTML, not in the chart).
 * PNG is that SVG drawn on a canvas at twice the size.
 * The clipboard needs HTTPS or localhost: elsewhere the image is downloaded.
 */

const SHARE_PAD = 16;
const SHARE_CAPTION_H = 30;
const SHARE_ROW_H = 20;

function _xml(text) {
  return String(text).replace(/[<>&"']/g, c => ({'<': '&lt;', '>': '&gt;', '&': '&amp;', '"': '&quot;', "'": '&apos;'}[c]));
}

/** Legend rows: [{x, y, name, color}], wrapped to the width; and the height they take. */
function _legendLayout(items, width) {
  const out = [];
  let x = SHARE_PAD, y = 0;
  for (const it of items) {
    const w = 22 + Math.min(60, String(it.name).length) * 6.6 + 18;   // swatch + text (≈ 12 px font) + gap
    if (x + w > width - SHARE_PAD && x > SHARE_PAD) { x = SHARE_PAD; y += SHARE_ROW_H; }
    out.push({x, y, name: String(it.name).slice(0, 60), color: it.color});
    x += w;
  }
  return {rows: out, height: items.length ? y + SHARE_ROW_H + 8 : 0};
}

/** The chart with caption and legend as one SVG document. */
function chartSnapshotSvg(spec) {
  const src = spec.chart;
  const w = src.getWidth(), h = src.getHeight();
  const host = src.getDom();
  const card = host.closest('.card') || host;
  const bg = getComputedStyle(card).backgroundColor || '#fff';
  const fg = getComputedStyle(document.body).color || '#000';
  const muted = (window.chartColors ? chartColors().muted : '') || fg;

  const tmp = echarts.init(null, null, {renderer: 'svg', ssr: true, width: w, height: h});
  const opt = src.getOption();
  opt.animation = false;
  delete opt.toolbox;
  // On the page the ends of the Y axes are input fields over the chart: in the picture, labels
  for (const ax of opt.yAxis || []) {
    if (ax.axisLabel && ax.axisLabel.showMinLabel === false) ax.axisLabel.showMinLabel = true;
    if (ax.axisLabel && ax.axisLabel.showMaxLabel === false) ax.axisLabel.showMaxLabel = true;
  }
  tmp.setOption(opt);
  let inner = tmp.renderToSVGString();
  tmp.dispose();
  inner = inner.replace(/^<svg\b/, `<svg x="0" y="${SHARE_CAPTION_H}"`);

  const legend = _legendLayout(spec.items || [], w);
  const H = SHARE_CAPTION_H + h + legend.height;
  const top = SHARE_CAPTION_H + h + 4;
  const font = 'system-ui,-apple-system,Segoe UI,sans-serif';
  const leg = legend.rows.map(r =>
    `<rect x="${r.x}" y="${top + r.y + 5}" width="14" height="4" rx="2" fill="${_xml(r.color || fg)}"/>` +
    `<text x="${r.x + 20}" y="${top + r.y + 11}" font-size="12" fill="${_xml(fg)}">${_xml(r.name)}</text>`).join('');
  return {
    width: w, height: H,
    svg: `<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" ` +
         `width="${w}" height="${H}" viewBox="0 0 ${w} ${H}" font-family="${font}">` +
         `<rect width="100%" height="100%" fill="${_xml(bg)}"/>` +
         `<text x="${SHARE_PAD}" y="20" font-size="13" font-weight="600" fill="${_xml(fg)}">${_xml(spec.caption || '')}</text>` +
         `<text x="${w - SHARE_PAD}" y="20" font-size="11" text-anchor="end" fill="${_xml(muted)}">${_xml(new Date().toLocaleString())}</text>` +
         inner + leg + `</svg>`,
  };
}

function _svgToPng(snap, scale = 2) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => {
      const c = document.createElement('canvas');
      c.width = snap.width * scale;
      c.height = snap.height * scale;
      const ctx = c.getContext('2d');
      ctx.scale(scale, scale);
      ctx.drawImage(img, 0, 0, snap.width, snap.height);
      c.toBlob(b => b ? resolve(b) : reject(new Error('PNG could not be made')), 'image/png');
    };
    img.onerror = () => reject(new Error('the chart image could not be drawn'));
    img.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(snap.svg);
  });
}

function _download(blob, name) {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}

function _shareFile(spec, ext) {
  const stamp = new Date().toISOString().slice(0, 16).replace(/[:T]/g, '-');
  return `${(spec.file || 'chart').replace(/[^\w.-]+/g, '_')}_${stamp}.${ext}`;
}

function _clipboardOk() {
  return window.isSecureContext && navigator.clipboard && window.ClipboardItem;
}

/** kind: 'png' | 'svg'; how: 'copy' | 'download' */
async function shareImage(kind, how) {
  closeShareMenus();
  const spec = window.shareSpec && shareSpec();
  if (!spec || !spec.chart) { showToast('Nothing to copy: select signals first', 'error'); return; }
  try {
    const snap = chartSnapshotSvg(spec);
    const svgBlob = new Blob([snap.svg], {type: 'image/svg+xml'});
    if (how === 'copy' && !_clipboardOk()) {
      how = 'download';
      showToast('The clipboard needs HTTPS or localhost: the image is downloaded instead', 'info');
    }
    if (how === 'download') {
      _download(kind === 'png' ? await _svgToPng(snap) : svgBlob, _shareFile(spec, kind));
      return;
    }
    if (kind === 'png') {
      // The promise keeps the user gesture for browsers that check it (Safari)
      await navigator.clipboard.write([new ClipboardItem({'image/png': _svgToPng(snap)})]);
    } else if (ClipboardItem.supports && ClipboardItem.supports('image/svg+xml')) {
      await navigator.clipboard.write([new ClipboardItem({
        'image/svg+xml': svgBlob, 'text/plain': new Blob([snap.svg], {type: 'text/plain'})})]);
    } else {
      await navigator.clipboard.writeText(snap.svg);       // as text: paste into Inkscape, Figma, an editor
    }
    showToast(kind === 'png' ? 'Chart copied as PNG' : 'Chart copied as SVG', 'ok');
  } catch (e) {
    showToast('Copy failed: ' + (e.message || e), 'error');
  }
}

/** History: the link of the current view, copied and shown in the menu to copy by hand. */
async function shareViewLink(btn) {
  const menu = btn.closest('.share-menu');
  const fixed = menu.querySelector('.share-fixed')?.checked;
  const out = menu.querySelector('.share-link');
  try {
    const url = await shareLink(!!fixed);
    out.value = url;
    out.hidden = false;
    out.select();
    if (_clipboardOk()) {
      await navigator.clipboard.writeText(url);
      showToast('Link copied', 'ok');
    } else {
      showToast('Copy the link from the field (the clipboard needs HTTPS or localhost)', 'info');
    }
  } catch (e) {
    showToast('Link failed: ' + (e.message || e), 'error');
  }
}

function closeShareMenus(except) {
  document.querySelectorAll('details.share-menu[open]').forEach(d => { if (d !== except) d.open = false; });
}
// The menu sits in a card that clips its content: place it fixed below the button
document.addEventListener('toggle', e => {
  const d = e.target;
  if (!(d instanceof HTMLDetailsElement) || !d.classList.contains('share-menu') || !d.open) return;
  const r = d.querySelector('summary').getBoundingClientRect();
  const pop = d.querySelector('.share-pop');
  pop.style.top = (r.bottom + 4) + 'px';
  pop.style.right = Math.max(8, document.documentElement.clientWidth - r.right) + 'px';
}, true);
window.addEventListener('scroll', () => closeShareMenus(), {passive: true});
window.addEventListener('resize', () => closeShareMenus());

document.addEventListener('click', e => {
  const inside = e.target.closest('details.share-menu');
  closeShareMenus(inside);
});

// ─── View ↔ link text (base64url of JSON, deflated where the browser can) ───────
function _b64url(bytes) {
  let s = '';
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}
function _unb64url(text) {
  const s = atob(text.replace(/-/g, '+').replace(/_/g, '/'));
  return Uint8Array.from(s, c => c.charCodeAt(0));
}
async function _pipe(bytes, stream) {
  return new Uint8Array(await new Response(new Blob([bytes]).stream().pipeThrough(stream)).arrayBuffer());
}

async function encodeView(obj) {
  const bytes = new TextEncoder().encode(JSON.stringify(obj));
  if (window.CompressionStream) return 'z' + _b64url(await _pipe(bytes, new CompressionStream('deflate-raw')));
  return 'j' + _b64url(bytes);
}

async function decodeView(text) {
  const kind = text[0], bytes = _unb64url(text.slice(1));
  if (kind === 'z') return JSON.parse(new TextDecoder().decode(await _pipe(bytes, new DecompressionStream('deflate-raw'))));
  if (kind === 'j') return JSON.parse(new TextDecoder().decode(bytes));
  throw new Error('unknown link format');
}

/** Legend entries of the selected signals, with their multiplier. */
function shareLegendItems(signals, multipliers) {
  return Array.from(signals.entries()).map(([key, s]) => {
    const mul = multipliers && multipliers.get(key);
    const name = sigLabel(s);
    return {name: mul && +mul !== 1 ? `${name} ×${mul}` : name, color: s.color};
  });
}
