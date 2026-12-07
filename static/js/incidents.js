// Incidents card on the dashboard (templates/dashboard.html).
// Count: incidents per segment, stacked per event. Raster (strip plot): one
// dot per incident, x = segment, y = its time within the segment; dots
// closer than a dot merge into one with the number beside it.
// Segments and times are worked out here, in the browser's time zone.
// ECharts is loaded on the first opening only.
(function () {
  const PAL = {light: ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2'],
               dark:  ['#338ced', '#e76624', '#00a888', '#d28e05', '#e24d8b', '#0aac23', '#9887ef']};
  const TOP = 7;               // colours; with no event chosen the rest is "Other"
  const SEARCH_FROM = 10;      // more events than this: the picker is a search field
  const DOT = 8, MERGED = 15, MERGED_BIG = 19;  // dot sizes (px); merged dots carry their count
  const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const DOW = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const p2 = n => String(n).padStart(2, '0');
  const esc = t => String(t).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
  const daysIn = d => new Date(d.getFullYear(), d.getMonth() + 1, 0).getDate();

  // start(d) moves d to the start of its segment; y(d) is the position within it
  const ZOOM = {
    hour:  {n: 48, start: d => d.setMinutes(0, 0, 0),
            label: d => `${p2(d.getDate())}.${p2(d.getMonth() + 1)} ${p2(d.getHours())}h`,
            y: d => d.getMinutes() + d.getSeconds() / 60, max: 60, step: 10, name: 'minute', fmt: v => ':' + p2(v)},
    day:   {n: 31, start: d => d.setHours(0, 0, 0, 0),
            label: d => `${p2(d.getDate())}.${p2(d.getMonth() + 1)}`,
            y: d => d.getHours() + d.getMinutes() / 60 + d.getSeconds() / 3600, max: 24, step: 3, name: 'time of day',
            fmt: v => p2(v) + ':00'},
    week:  {n: 26, start: d => { d.setHours(0, 0, 0, 0); d.setDate(d.getDate() - (d.getDay() + 6) % 7); },
            label: d => `${p2(d.getDate())}.${p2(d.getMonth() + 1)}`,
            y: d => (d.getDay() + 6) % 7 + (d.getHours() + d.getMinutes() / 60) / 24, max: 7, step: 1, name: 'weekday',
            fmt: v => DOW[v] || ''},
    month: {n: 12, start: d => { d.setHours(0, 0, 0, 0); d.setDate(1); },
            label: d => `${MON[d.getMonth()]} ${String(d.getFullYear()).slice(2)}`,
            y: d => d.getDate() + (d.getHours() + d.getMinutes() / 60) / 24, max: 32, step: 5, name: 'day of month',
            fmt: v => v && v < 32 ? String(v) : ''},
    year:  {n: 5, start: d => { d.setHours(0, 0, 0, 0); d.setMonth(0, 1); },
            label: d => String(d.getFullYear()),
            y: d => d.getMonth() + (d.getDate() - 1 + d.getHours() / 24) / daysIn(d), max: 12, step: 1, name: 'month',
            fmt: v => MON[v] || ''},
  };

  let chart = null, data = null, mode = 'count';
  let events = [];          // [{name, kind, n}], most incidents first
  let chosen = [];          // names of the chosen events; none = all
  let adding = false;       // an empty picker after [+]
  const $ = id => document.getElementById(id);

  function loadEcharts() {
    if (window.echarts) return Promise.resolve();
    return new Promise((ok, fail) => {
      const s = document.createElement('script');
      s.src = '/static/vendor/echarts@5.min.js'; s.onload = ok; s.onerror = fail;
      document.head.appendChild(s);
    });
  }

  // ── Event pickers ──────────────────────────────────────────────────────────
  function colourOf(name, i) {
    const pal = PAL[/dark/.test(document.documentElement.dataset.theme || '') ? 'dark' : 'light'];
    return name === 'Other' ? getComputedStyle(document.documentElement).getPropertyValue('--muted').trim()
                            : pal[i % pal.length];
  }
  function eventText(name) {
    const e = events.find(x => x.name === name);
    return e ? `${e.kind}: ${e.name}` : name;
  }
  function renderPicks() {
    const box = $('incPicks');
    const free = events.filter(e => !chosen.includes(e.name));
    let html = chosen.map((name, i) =>
      `<span class="inc-pick"><span class="inc-dot" style="background:${colourOf(name, i)}"></span>${esc(eventText(name))}` +
      `<button type="button" class="inc-x" data-i="${i}" title="Remove">×</button></span>`).join('');
    if (!chosen.length || adding) {
      const ph = chosen.length ? 'Choose event…' : 'All events';
      if (free.length > SEARCH_FROM) {
        html += `<span class="inc-dd"><input class="input input-sm inc-search" placeholder="${chosen.length ? 'Search event…' : 'All events · search…'}">` +
                `<div class="inc-dd-list" hidden></div></span>`;
      } else {
        html += `<select class="input input-sm inc-select"><option value="">${ph}</option>` +
                free.map(e => `<option value="${esc(e.name)}">${esc(e.kind)}: ${esc(e.name)} (${e.n})</option>`).join('') + '</select>';
      }
      if (adding) html += '<button type="button" class="inc-x inc-cancel" title="Cancel">×</button>';
    } else if (chosen.length < TOP && free.length) {
      html += '<button type="button" class="btn btn-sm inc-add" title="Show another event">+</button>';
    }
    if (!events.length) html = '<span class="text-muted text-xs">No incidents stored yet.</span>';
    box.innerHTML = html;
    const sel = box.querySelector('.inc-select');
    if (sel) sel.onchange = () => sel.value && choose(sel.value);
    const inp = box.querySelector('.inc-search');
    if (inp) searchField(inp, free);
    box.querySelectorAll('.inc-x[data-i]').forEach(b => b.onclick = () => { chosen.splice(+b.dataset.i, 1); renderPicks(); load(); });
    const cancel = box.querySelector('.inc-cancel');
    if (cancel) cancel.onclick = () => { adding = false; renderPicks(); };
    const add = box.querySelector('.inc-add');
    if (add) add.onclick = () => { adding = true; renderPicks(); const f = box.querySelector('.inc-search, .inc-select'); if (f) f.focus(); };
  }
  function choose(name) {
    chosen.push(name); adding = false; renderPicks(); load();
  }
  // Search as you type: matches in kind or name, arrows + Enter or a click
  function searchField(inp, free) {
    const list = inp.nextElementSibling;
    let hits = [], hl = 0;
    const show = () => {
      const q = inp.value.trim().toLowerCase();
      hits = free.filter(e => (e.kind + ': ' + e.name).toLowerCase().includes(q)).slice(0, 50);
      hl = 0;
      list.innerHTML = hits.length ? hits.map((e, i) =>
        `<div class="${i === hl ? 'hl' : ''}" data-i="${i}">${esc(e.kind)}: ${esc(e.name)} <small>(${e.n})</small></div>`).join('')
        : '<div class="text-muted">No match</div>';
      list.hidden = false;
    };
    const mark = () => list.querySelectorAll('[data-i]').forEach(d => d.classList.toggle('hl', +d.dataset.i === hl));
    inp.addEventListener('focus', show);
    inp.addEventListener('input', show);
    inp.addEventListener('blur', () => setTimeout(() => { list.hidden = true; }, 150));
    inp.addEventListener('keydown', e => {
      if (e.key === 'ArrowDown') { hl = Math.min(hl + 1, hits.length - 1); mark(); e.preventDefault(); }
      else if (e.key === 'ArrowUp') { hl = Math.max(hl - 1, 0); mark(); e.preventDefault(); }
      else if (e.key === 'Enter') { if (hits[hl]) choose(hits[hl].name); e.preventDefault(); }
      else if (e.key === 'Escape') { inp.blur(); }
    });
    list.addEventListener('mousedown', e => {
      const d = e.target.closest('[data-i]');
      if (d) { e.preventDefault(); choose(hits[+d.dataset.i].name); }
    });
  }

  // ── Data ───────────────────────────────────────────────────────────────────
  async function loadEvents() {
    events = await (await fetch('/dashboard/incident-subjects')).json();
    chosen = chosen.filter(n => events.some(e => e.name === n));
    renderPicks();
  }
  function segments(z) {
    const starts = [];
    const d = new Date(); z.start(d);
    starts.push(d);
    while (starts.length < z.n) {
      const prev = new Date(starts[0].getTime() - 1000); z.start(prev);
      starts.unshift(prev);
    }
    return starts;
  }
  function load() {
    const z = ZOOM[$('incZoom').value], starts = segments(z);
    const q = new URLSearchParams({since: Math.floor(starts[0].getTime() / 1000)});
    chosen.forEach(n => q.append('subject', n));
    fetch('/dashboard/incidents?' + q).then(r => r.json()).then(d => { data = {...d, z, starts}; draw(); });
  }

  // ── Chart ──────────────────────────────────────────────────────────────────
  const GRID = {top: 36, bottom: 28};
  function draw() {
    if (!data || !window.echarts) return;
    const {z, starts} = data, el = $('incChart'), pts = mode === 'raster';
    // series: the chosen events, or the most frequent ones and "Other"
    const top = chosen.length ? chosen : events.slice(0, TOP).map(e => e.name);
    const keyOf = name => top.includes(name) ? name : 'Other';
    const keys = top.filter(k => data.subjects.some(s => keyOf(s) === k));
    if (!chosen.length && data.subjects.some(s => keyOf(s) === 'Other')) keys.push('Other');
    const bounds = starts.map(d => d.getTime());
    const segOf = ms => { let lo = 0, hi = bounds.length - 1;
      while (lo < hi) { const m = (lo + hi + 1) >> 1; if (bounds[m] <= ms) lo = m; else hi = m - 1; } return lo; };
    const per = Object.fromEntries(keys.map(k => [k, {counts: new Array(starts.length).fill(0), raw: []}]));
    for (let i = 0; i < data.ts.length; i++) {
      const ms = data.ts[i] * 1000;
      if (ms < bounds[0]) continue;
      const name = data.subjects[data.s[i]], k = keyOf(name), seg = segOf(ms);
      per[k].counts[seg]++;
      per[k].raw.push([seg, z.y(new Date(ms)), ms, name]);
    }
    const total = keys.reduce((a, k) => a + per[k].raw.length, 0);
    $('incTotal').textContent = (total === 1 ? '1 incident' : total + ' incidents') + (data.truncated ? ' (newest 50 000)' : '');
    if (!chart) {
      chart = echarts.init(el);
      new ResizeObserver(() => { chart.resize(); if (mode === 'raster') draw(); }).observe(el);
    }
    // Raster: dots of one event in one segment closer than a dot merge
    const plotH = Math.max(50, el.clientHeight - GRID.top - GRID.bottom);
    const near = z.max * DOT / plotH;
    const merge = raw => {
      const out = [];
      raw.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
      for (const p of raw) {
        const c = out[out.length - 1];
        if (c && c.seg === p[0] && p[1] - c.y0 < near) {
          c.n++; c.ySum += p[1]; c.last = Math.max(c.last, p[2]); c.first = Math.min(c.first, p[2]);
        } else out.push({seg: p[0], y0: p[1], ySum: p[1], n: 1, first: p[2], last: p[2], name: p[3]});
      }
      return out.map(c => ({value: [c.seg, c.ySum / c.n, c.first, c.last, c.n, c.name],
                            symbolSize: c.n < 2 ? DOT : c.n < 10 ? MERGED : MERGED_BIG,
                            label: {show: c.n > 1}}));
    };
    // events side by side within a segment, so their dots and counts do not cover each other
    const plotW = Math.max(50, el.clientWidth - 58 - 16);
    const lane = Math.min(plotW / starts.length * 0.8 / Math.max(1, keys.length), MERGED_BIG + 2);
    const offset = i => (i - (keys.length - 1) / 2) * lane;
    const cs = getComputedStyle(document.documentElement), v = k => cs.getPropertyValue(k).trim();
    const fg = v('--fg'), muted = v('--muted'), grid = v('--grid'), frame = v('--frame'), surface = v('--panel-raised');
    const t = ms => { const d = new Date(ms);
      return `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())} ${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`; };
    const last = keys.length - 1;
    const totals = Object.fromEntries(keys.map(k => [k, per[k].raw.length]));
    chart.setOption({
      animation: false,
      grid: {left: pts ? 58 : 40, right: 16, top: GRID.top, bottom: GRID.bottom},
      legend: {type: 'scroll', top: 0, left: 0, right: 0, pageTextStyle: {color: muted}, icon: pts ? 'circle' : 'roundRect', itemWidth: 10, itemHeight: 10,
               textStyle: {color: fg}, formatter: k => `${k} (${totals[k]})`},
      tooltip: pts
        ? {trigger: 'item', backgroundColor: surface, borderColor: frame, textStyle: {color: fg},
           formatter: p => { const [, , first, lastMs, n, name] = p.value;
             return `${p.marker}${esc(name)}<br>` + (n > 1 ? `${n} incidents<br>${t(first)}<br>… ${t(lastMs)}` : t(first)); }}
        : {trigger: 'axis', axisPointer: {type: 'shadow'}, backgroundColor: surface, borderColor: frame, textStyle: {color: fg},
           formatter: ps => { const rows = ps.filter(p => p.value).map(p => `${p.marker}${esc(p.seriesName)}: <b>${p.value}</b>`);
             return `${ps[0].axisValue}<br>` + (rows.length ? rows.join('<br>') : 'no incidents'); }},
      xAxis: {type: 'category', data: starts.map(z.label), axisLine: {lineStyle: {color: frame}}, axisTick: {show: false},
              axisLabel: {color: muted}, splitLine: {show: pts, lineStyle: {color: grid}}},
      yAxis: pts
        ? {type: 'value', min: 0, max: z.max, interval: z.step, name: z.name, nameLocation: 'middle',
           nameGap: 44, nameTextStyle: {color: muted}, axisLabel: {color: muted, formatter: z.fmt},
           splitLine: {lineStyle: {color: grid}}}
        : {type: 'value', minInterval: 1, axisLabel: {color: muted}, splitLine: {lineStyle: {color: grid}}},
      series: keys.map((k, i) => pts
        ? {name: k, type: 'scatter', data: merge(per[k].raw),
           symbolOffset: [offset(i), 0],
           itemStyle: {color: colourOf(k, i), borderColor: surface, borderWidth: 1.5},
           label: {position: 'inside', color: '#fff', fontSize: 9, fontWeight: 600,
                   formatter: p => p.value[4] > 99 ? '99+' : p.value[4]}}
        : {name: k, type: 'bar', stack: 'n', data: per[k].counts, barMaxWidth: 28,
           itemStyle: {color: colourOf(k, i), borderColor: surface, borderWidth: 1,
                       borderRadius: i === last ? [4, 4, 0, 0] : 0}}),
    }, true);
  }

  // ── Wiring ─────────────────────────────────────────────────────────────────
  window.incToggle = d => { if (d.open) Promise.all([loadEcharts(), loadEvents()]).then(load); };
  document.querySelectorAll('#incMode .seg-btn').forEach(b => b.addEventListener('click', () => {
    document.querySelectorAll('#incMode .seg-btn').forEach(x => x.classList.toggle('active', x === b));
    mode = b.dataset.v; draw();
  }));
  $('incZoom').addEventListener('change', load);
  window.addEventListener('themechange', () => { renderPicks(); draw(); });
})();
