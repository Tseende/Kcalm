// Screen 1: "Сегодня"
import { api, cachedReport, readReport, watchReports } from '../api.js';
import { kcalRing } from '../charts.js';
import { weekGoalBlock } from './weekgoal.js';
import { mealIcon, mealPic } from '../pics.js';
import { t, tn } from '../i18n.js';
import {
  h, icon, tile, toast, haptic, nav, skeletonCards, holdHeight, errorState, sectionTitle,
  todayISO, fmtN, fmtKcal, fmtDur, mealType, macroLine, countUp, staggerIn, dateSwitch, reducedMotion, dataChanged,
} from '../ui.js';

let curDate = todayISO();
const waterUndo = new Map(); // date -> water entries added in this session
let waterQueue = Promise.resolve();
let waterPending = 0;
let waterNeedsRefresh = false;
let firstPaint = true; // animate the ring on the first opening only
let oftenCache = null; // last /frequent answer, painted instantly on re-render

const GROUPS = ['breakfast', 'lunch', 'dinner', 'snack'];
const openGroups = new Set();   // раскрытые группы приёмов: «дата:тип»

function diaryTitle(isToday) {
  if (!isToday) return t('today.summary');
  const user = api._me?.user;
  const name = user?.first_name?.trim();
  const now = new Date();
  let hour = now.getHours();
  if (user?.tz) {
    try {
      hour = Number(now.toLocaleString('en-GB', { timeZone: user.tz, hour: '2-digit', hourCycle: 'h23' }));
    } catch { /* Если часовой пояс неизвестен, используем время устройства. */ }
  }
  const key = hour < 5 || hour >= 23 ? 'night' : hour < 12 ? 'morning' : hour < 18 ? 'day' : 'evening';
  return t('today.greeting.' + key, { name: name ? ', ' + name : '' });
}

export default async function render(root, ctx) {
  const qd = ctx.query.date || history.state?.diaryDate;
  if (qd && /^\d{4}-\d{2}-\d{2}$/.test(qd) && qd <= todayISO()) {
    curDate = qd;
  } else if (!/^\/(meal\/|add\/(sleep|activity|weight)$)/.test(ctx.prev || '')) curDate = todayISO();
  function rememberDate() {
    const diaryDate = curDate === todayISO() ? null : curDate;
    history.replaceState({ ...history.state, diaryDate }, '', '#/today');
  }
  rememberDate();
  const addMeal = () => nav.go(curDate === todayISO() ? '/add/meal' : '/add/meal?date=' + curDate);
  const view = h('div', { class: 'screen today' });
  const body = h('div', { class: 'stack' });
  let dayTransition;
  let openMealActions = null;
  const deletingMeals = new Set();
  view.addEventListener('click', (e) => {
    if (openMealActions && !openMealActions.element.contains(e.target)) openMealActions.close();
  }, { capture: true });
  root.append(view);

  const sw = dateSwitch(curDate, (d, dir) => { curDate = d; rememberDate(); load({ dir }); });
  view.append(sw.el, body);
  // После настройки профиля кеш сброшен. Приветствие не должно задерживать загрузку дня.
  if (!api._me) api.me().then(() => {
    const title = body.querySelector('.diary-title');
    if (ctx.alive() && title) title.textContent = diaryTitle(curDate === todayISO());
  }).catch(() => {});

  async function load({ quiet = false, dir = 0 } = {}) {
    const date = curDate;
    const query = { date };
    sw.set(date);
    const cached = quiet ? null : cachedReport('/day', query);
    if (cached) draw(cached, { dir });
    let release = null;
    if (!quiet && !cached) {
      if (body.hasChildNodes()) release = holdHeight(body); else body.replaceChildren(skeletonCards(3, 120));
    }
    try {
      const day = await readReport('/day', query);
      if (!ctx.alive() || date !== curDate) return;
      if (day !== cached) draw(day, { dir: cached ? 0 : dir, fresh: !quiet && !cached });
    } catch (e) {
      if (ctx.alive() && date === curDate && (!cached || e.status === 401)) errorState(body, e, load);
    } finally {
      if (release) release();
    }
  }

  function targetCard(day) {
    const tgt = day.targets;
    const eaten = day.totals.kcal;
    const partial = day.totals.unresolved_items || 0;
    const remaining = day.remaining_kcal;
    const over = remaining < 0;

    // hero: one big calorie ring (green -> teal, soft orange past 100 %), macros below
    const P = day.totals.protein; const F = day.totals.fat; const C = day.totals.carbs;
    const animate = firstPaint && !reducedMotion();
    firstPaint = false;
    const num = h('div', { class: 'ring-num' + (over ? ' over' : '') });
    const displayKcal = partial ? eaten : Math.abs(remaining);
    if (animate) countUp(num, displayKcal, { ms: 460 });
    else num.textContent = fmtKcal(displayKcal);
    const ringBox = h('div', { class: 'ring-box' },
      kcalRing({ value: eaten, max: tgt.kcal, size: 168, stroke: 13, animate, label: t('today.eaten', { a: fmtKcal(eaten), b: fmtKcal(tgt.kcal) }) }),
      h('div', { class: 'ring-center' },
        h('div', { class: 'ring-cap' }, partial ? t('nutrition.counted') : over ? t('today.over_cap') : t('today.left_cap')),
        num,
        h('div', { class: 'ring-unit' }, t('unit.kcal'))));
    const kcalCard = h('section', { class: 'card kcal-card' + (over ? ' is-over' : ''), 'aria-label': t('today.kcal_card') });
    const panorama = h('div', { class: 'diary-panorama' },
      document.getElementById('diary-landscape').content.cloneNode(true),
      h('h1', { class: 'diary-title' }, diaryTitle(curDate === todayISO())), ringBox);
    kcalCard.append(h('div', { class: 'kcal-top' }, panorama,
      h('div', { class: 'kcal-sub' },
        h('div', null, partial ? t('nutrition.incomplete', { n: partial }) :
          t('today.eaten', { a: fmtKcal(eaten), b: fmtKcal(tgt.kcal) })))));

    // macros: numbers under the rings (what is left, or the excess)
    let macroIdx = 0;
    const macro = (name, val, target, cls) => {
      const left = target - val;
      const isOver = target > 0 && left < -0.05;
      const pct = target > 0 ? Math.min(100, (val / target) * 100) : 0;
      const fill = h('i', { style: { transform: `scaleX(${pct / 100})` } });
      const bar = h('div', { class: 'bar bar-m' + (animate ? ' bar-scale' : ''), role: 'progressbar', 'aria-label': name, 'aria-valuemin': 0, 'aria-valuemax': Math.round(target), 'aria-valuenow': Math.round(val) }, fill);
      fill.style.setProperty('--i', macroIdx++);
      return h('div', { class: 'macro ' + cls + (isOver ? ' is-over' : '') },
        h('div', { class: 'macro-name' }, h('i', { class: 'macro-dot' }), name),
        h('div', { class: 'macro-val' }, fmtN(val), h('small', null, ` / ${fmtN(target)}`)),
        bar,
        partial ? null : h('div', { class: 'macro-left' }, isOver ? t('today.macro_over', { v: fmtN(-left) }) : t('today.macro_left', { v: fmtN(left) })));
    };
    const macroRow = h('div', { class: 'macros', role: 'group', 'aria-label': t('today.macros_group') },
      macro(t('macro.carbs'), C, tgt.carbs, 'bar-c'),
      macro(t('macro.protein'), P, tgt.protein, 'bar-p'),
      macro(t('macro.fat'), F, tgt.fat, 'bar-f'));

    // soft one-line hint instead of a verdict (today only, once something is logged)
    const proteinLeft = Math.round(tgt.protein - day.totals.protein);
    let tipText = null;
    if (!partial && curDate === todayISO() && day.meals.length) {
      if (over && proteinLeft > 10) tipText = t('today.tip_over_protein', { n: proteinLeft });
      else if (over) tipText = t('today.tip_over');
      else if (proteinLeft > 15) tipText = t('today.tip_protein', { n: proteinLeft });
    }
    const tip = tipText ? h('div', { class: 'day-tip' }, icon('sparkles', 15), h('span', null, tipText)) : null;
    kcalCard.append(macroRow, ...(tip ? [tip] : []));
    return kcalCard;
  }

  function draw(day, { dir = 0, fresh = false } = {}) {
    const tgt = day.targets;
    const kcalCard = tgt.kcal ? targetCard(day) : h('section', { class: 'card stack-sm' },
      h('h1', { class: 'diary-title' }, diaryTitle(curDate === todayISO())),
      h('div', { class: 'muted small' }, t('nutrition.counted')),
      h('b', { class: 'target-kcal' }, fmtKcal(day.totals.kcal) + ' ' + t('unit.kcal')),
      h('div', null, macroLine(day.totals)),
      day.totals.unresolved_items ? h('div', { class: 'muted small' }, t('nutrition.incomplete', { n: day.totals.unresolved_items })) : null,
      h('button', { class: 'btn btn-secondary', type: 'button', onclick: () => nav.go('/menu/setup') }, t('onb.setup')));

    // water
    let waterMl = day.water_ml;
    const undoEntries = waterUndo.get(day.date) || [];
    const waterNum = h('div', { class: 'water-num' });
    const waterSub = h('div', { class: 'water-sub' });
    const waterBar = h('div', { class: 'bar bar-w', role: 'progressbar', 'aria-label': t('water.title'), 'aria-valuemax': tgt.water_ml }, h('i'));
    const undoBtn = h('button', { class: 'water-undo', type: 'button', 'aria-label': t('today.undo_water'), title: t('common.undo'), onclick: undoWater }, icon('undo', 20));
    function paintWater() {
      waterNum.replaceChildren(h('b', null, fmtKcal(waterMl)), h('span', { class: 'muted' }, ` / ${fmtKcal(tgt.water_ml)} ${t('unit.ml')}`));
      const left = tgt.water_ml - waterMl;
      waterSub.textContent = left > 0 ? t('today.water_left', { v: fmtKcal(left) }) : t('today.water_done');
      waterSub.classList.toggle('done', left <= 0);
      waterBar.firstChild.style.transform = `scaleX(${Math.min(1, waterMl / tgt.water_ml)})`;
      waterBar.setAttribute('aria-valuenow', waterMl);
      undoBtn.disabled = !undoEntries.length || curDate !== todayISO();
    }
    // Быстрые нажатия видны сразу. Записи и отмены выполняются по порядку, включая смену вкладки.
    function queueWater(write, rollback) {
      waterPending++;
      waterQueue = waterQueue.then(async () => {
        try {
          const result = await write();
          if (result && waterPending === 1) waterMl = result.water_ml;
        } catch (e) {
          rollback();
          toast(e, 'error');
        } finally {
          waterPending--;
          if (!waterCard.isConnected) waterNeedsRefresh = true;
          if (waterPending === 0 && waterNeedsRefresh) {
            waterNeedsRefresh = false;
            dataChanged();
          } else if (waterCard.isConnected) paintWater();
        }
      });
    }
    function addWater(ml) {
      if (day.date !== curDate || curDate !== todayISO()) { toast(t('today.water_only_today')); return; }
      const entry = { ml, id: null };
      waterMl += ml;
      undoEntries.push(entry);
      waterUndo.set(day.date, undoEntries);
      haptic('light');
      paintWater();
      queueWater(async () => {
        const result = await api.post('/water', { ml, date: day.date });
        entry.id = result.id;
        return result;
      }, () => {
        const i = undoEntries.indexOf(entry);
        if (i >= 0) { undoEntries.splice(i, 1); waterMl -= ml; }
      });
    }
    function undoWater() {
      if (day.date !== curDate || curDate !== todayISO()) return;
      const entry = undoEntries.pop();
      if (!entry) return;
      waterMl -= entry.ml;
      paintWater();
      queueWater(() => entry.id == null ? null : api.del('/water/' + entry.id), () => {
        waterMl += entry.ml;
        undoEntries.push(entry);
      });
    }
    const waterCard = h('section', { class: 'card stack-sm water-card', 'aria-label': t('water.title') },
      h('div', { class: 'row-between' }, h('div', { class: 'water-head' }, h('span', { class: 'water-ico', 'aria-hidden': 'true' }, icon('droplet', 20)), h('div', null, h('div', { class: 'water-title' }, t('water.title')), waterSub)), waterNum),
      waterBar,
      h('div', { class: 'quick' }, [200, 300, 500].map((ml) => h('button', { class: 'btn btn-tonal', type: 'button', onclick: () => addWater(ml) }, h('b', null, '+' + ml), h('small', null, t('unit.ml')))), undoBtn));
    paintWater();

    // health strip: one grouped card, line icons, empty states are actions
    const mini = (ic, title, value, sub, p, progress = null) => {
      const path = curDate === todayISO() ? p : `${p}?date=${curDate}`;
      const empty = value === null;
      return h('button', { class: 'mini', type: 'button', onclick: () => nav.go(path), 'aria-label': `${title}: ${empty ? t('today.mini_empty_aria') : value}` },
        h('span', { class: 'mini-ico', 'aria-hidden': 'true' }, icon(ic, 22)),
        h('div', { class: 'mini-val' + (empty ? ' is-empty' : '') }, empty ? t('today.mini_add') : value),
        h('div', { class: 'mini-sub' }, sub),
        progress === null ? null : h('span', { class: 'mini-bar' + (progress >= 1 ? ' done' : ''), 'aria-hidden': 'true' }, h('i', { style: { width: Math.round(Math.min(1, progress) * 100) + '%' } })));
    };
    const wl = day.weight_last || (day.weight != null ? { kg: day.weight, date: day.date } : null);
    const ago = (iso) => {
      const n = Math.round((new Date(day.date) - new Date(iso)) / 86400000);
      return n <= 0 ? t('today.w_today') : n === 1 ? t('today.w_yesterday') : tn('today.days_ago', n);
    };
    const sleepOk = !!day.sleep;
    const stepsOk = day.activity && day.activity.steps != null;
    const stepsGoal = day.steps_goal || 8000;
    const miniRow = h('div', { class: 'card mini-group' },
      mini('bed', t('add.sleep'), sleepOk ? fmtDur(day.sleep.duration_min) : null, sleepOk ? (day.sleep.score ? t('today.score', { n: day.sleep.score }) : t('today.sleep_sub')) : t('today.sleep_sub'), '/add/sleep'),
      mini('walk', t('today.steps'), stepsOk ? fmtKcal(day.activity.steps) : null,
        stepsOk ? (day.activity.steps >= stepsGoal ? t('today.steps_done') : t('today.steps_of', { n: fmtKcal(stepsGoal) })) : t('today.steps_sub'),
        '/add/activity', stepsOk ? day.activity.steps / stepsGoal : null),
      mini('scale', t('add.weight'), wl ? fmtN(wl.kg) + ' ' + t('unit.kg') : null, wl ? ago(wl.date) : t('today.weight_sub'), '/add/weight'),
      h('button', { class: 'mini-import', type: 'button', onclick: () => nav.go('/add/screen') },
        icon('device-mobile', 18), t('today.import_screenshot'), icon('next', 16)));

    // meals
    const mealsList = h('div', { class: 'stack meal-groups' }, mealGroups(day));

    const isToday = curDate === todayISO();
    const often = isToday ? oftenRow() : null;
    const kids = [kcalCard, waterCard, miniRow, ...(isToday ? [activityHint(day.activity_hint)].filter(Boolean) : []), ...(isToday && tgt.kcal ? [weekGoalBlock(ctx, { compact: true })] : []),
      sectionTitle(t('today.meals'), h('button', { class: 'btn-link section-add', type: 'button', onclick: addMeal }, icon('plus', 14), t('common.add'))), mealsList,
      ...(isToday ? [sectionTitle(t('today.repeat')), often, ...(often._ph ? [often._ph] : [])] : [])];
    openMealActions?.close();
    body.replaceChildren(...kids);
    const oh = body.querySelector('.often');
    if (oh && oh.hidden && !oh._ph && oh.previousElementSibling) oh.previousElementSibling.hidden = true;
    if (dir && !reducedMotion()) {
      dayTransition?.cancel();
      dayTransition = body.animate?.([
        { opacity: .35, transform: `translateX(${dir > 0 ? 12 : -12}px)` },
        { opacity: 1, transform: 'none' },
      ], { duration: 220, easing: 'cubic-bezier(.2, .8, .25, 1)' });
    } else if (fresh) staggerIn(body, kids);
  }

  // One-tap «как обычно»: dishes eaten at least twice in 60 days. Hidden (with its title) when there are none.
  function oftenRow() {
    const row = h('div', { class: 'often', role: 'group', 'aria-label': t('today.often') });
    const titleOf = (f) => {
      const m = /^(.*?)\s\+(\d+)$/.exec(f.title || '');
      return m ? t('today.and_more', { a: m[1], n: m[2] }) : (f.title || (f.names && f.names[0]) || '');
    };
    // Пока список не пришёл (первый заход за сессию), вместо него заглушка: заголовок не «выпрыгивает» позже.
    const pending = oftenCache === null;
    if (pending) row._ph = h('div', { class: 'often-ph', 'aria-hidden': 'true' }, h('i', { class: 'skel' }), h('i', { class: 'skel' }), h('i', { class: 'skel' }));
    const paint = (items) => {
      row.hidden = !items.length;
      const head = row.previousElementSibling;
      if (head && head.classList.contains('section-title')) head.hidden = !items.length && !row._ph;
      row.replaceChildren(...items.map((f) => {
        const names = f.names || [];
        const pic = mealIcon({ items: names.map((name) => ({ name, kcal: 0 })), type: 'snack' }, 32);
        const b = h('button', { class: 'often-chip', type: 'button', title: names.join(', '),
          'aria-label': t('today.log_aria', { names: names.join(', '), kcal: f.kcal }), onclick: () => repeat(f, b) },
        h('span', { class: 'often-pic' }, pic),
        h('span', { class: 'often-text' },
          h('span', { class: 'often-name' }, titleOf(f)),
          h('span', { class: 'often-kcal' }, `${fmtKcal(f.kcal)} ${t('unit.kcal')}`)),
        f.favorite_id ? h('span', { class: 'often-star' }, icon('star', 13)) : null);
        return b;
      }));
    };
    paint(oftenCache || []);                          // last known list first: no jump on reload
    const settle = () => { if (row._ph) { row._ph.remove(); row._ph = null; } };
    readReport('/frequent').then(({ items }) => {
      oftenCache = items;
      settle();
      if (ctx.alive() && row.isConnected) paint(items);
    }).catch(() => { settle(); if (row.isConnected) paint(oftenCache || []); }); // необязательная строка: оставляем что было
    return row;
  }

  async function repeat(f, btn) {
    btn.disabled = true;
    try {
      const r = await api.post(f.favorite_id ? `/favorites/${f.favorite_id}/repeat` : `/meals/${f.meal_id}/repeat`);
      haptic('success');
      toast(`+${fmtKcal(r.kcal)} ${t('unit.kcal')} · ${f.title}`, 'ok', { undo: () => api.del('/meals/' + r.id) });
      load({ quiet: true });
    } catch (e) {
      btn.disabled = false;
      toast(e.message, 'error');
    }
  }

  const onData = () => { if (ctx.alive()) load({ quiet: true }); else window.removeEventListener('app:data', onData); };
  window.addEventListener('app:data', onData);

  // Шаги норму калорий не меняют. Если средние шаги расходятся с уровнем активности в профиле,
  // предлагаем поправить профиль. «Не сейчас» прячет подсказку на 30 дней.
  function activityHint(hint) {
    if (!hint) return null;
    const KEY = 'kcalm:act-hint';
    try { if (Date.now() - Number(localStorage.getItem(KEY) || 0) < 30 * 86400000) return null; } catch (e) { /* хранилище недоступно */ }
    const lvl = (n) => t('prof.act' + n).toLowerCase();
    const card = h('div', { class: 'card act-hint' },
      h('div', { class: 'act-hint-head' }, tile('walk', 'green', 30),
        h('div', { class: 'grow' },
          h('div', { class: 'row-title' }, t(hint.suggested > hint.current ? 'today.hint_up' : 'today.hint_down')),
          h('div', { class: 'row-sub' }, t('today.hint_text', { n: fmtKcal(hint.avg_steps), d: hint.days, a: lvl(hint.current), b: lvl(hint.suggested) })))),
      h('div', { class: 'act-hint-actions' },
        h('button', { class: 'btn-link', type: 'button', onclick: () => { try { localStorage.setItem(KEY, String(Date.now())); } catch (e) { /* ignore */ } card.remove(); } }, t('today.hint_later')),
        h('button', { class: 'btn-link strong', type: 'button', onclick: () => nav.go('/menu/profile') }, t('today.hint_open'))));
    return card;
  }

  // Все четыре группы видны каждый день. Сохраняем только раскрытия, сделанные пользователем.
  function mealGroups(day) {
    const by = new Map(GROUPS.map((g) => [g, []]));
    day.meals.forEach((m) => by.get(GROUPS.includes(m.type) ? m.type : 'snack').push(m));
    return GROUPS.map((g) => {
      const key = day.date + ':' + g;
      const list = by.get(g);
      const mt = mealType(g);
      const sum = list.reduce((a, m) => ({ kcal: a.kcal + (m.kcal || 0), protein: a.protein + (m.protein || 0), fat: a.fat + (m.fat || 0), carbs: a.carbs + (m.carbs || 0) }), { kcal: 0, protein: 0, fat: 0, carbs: 0 });
      ['protein', 'fat', 'carbs'].forEach((k) => { sum[k] = Math.round(sum[k] * 10) / 10; });
      const times = list.map((m) => m.time).filter(Boolean).sort();
      const when = times.length > 1 && times[0] !== times[times.length - 1] ? `${times[0]}–${times[times.length - 1]}` : (times[0] || '');
      const bodyId = 'meal-group-' + g;
      const body = h('div', { class: 'meal-group-body', id: bodyId },
        list.map(mealRow),
        h('button', { class: 'row meal-add-row', type: 'button', onclick: () => { sessionStorage.setItem('meal-type', g); addMeal(); } },
          icon('plus', 18), h('span', null, t('today.add_to', { n: mt.label.toLowerCase() }))));
      const title = g === 'snack' ? t('meal.snacks') : mt.label;
      const summary = list.length ? `${fmtKcal(sum.kcal)} ${t('unit.kcal')}` : t('today.no_meals');
      const head = h('button', { class: 'row meal-group-head', type: 'button', 'aria-label': `${title}, ${summary}`, 'aria-controls': bodyId,
        onclick: () => { haptic('light'); setOpen(!openGroups.has(key)); } },
        h('div', { class: 'thumb' }, mealPic(g, 44) || tile(mt.icon, mt.color, 44)),
        h('span', { class: 'grow' },
          h('span', { class: 'row-title' }, title, when ? h('span', { class: 'meal-when' }, when) : null),
          h('span', { class: 'row-sub' }, list.length ? macroLine(sum) : t('today.no_meals'))),
        h('span', { class: 'meal-kcal' }, (list.some((m) => m.unresolved_items) ? t('nutrition.counted') + ' ' : '') +
          fmtKcal(sum.kcal), h('small', null, ' ' + t('unit.kcal'))),
        h('span', { class: 'meal-chev' }, icon('chevron-right', 18)));
      const card = h('div', { class: 'list meal-group' }, head, body);
      function setOpen(on) {
        if (on) openGroups.add(key); else openGroups.delete(key);
        card.classList.toggle('open', on);
        head.setAttribute('aria-expanded', String(on));
        body.hidden = !on;
      }
      setOpen(openGroups.has(key));
      return card;
    });
  }

  function mealRow(m) {
    const mt = mealType(m.type);
    const fallback = () => mealIcon(m, 40) || mealPic(m.type, 40) || tile(mt.icon, mt.color, 40);
    // В списке всегда иконка блюда; само фото открывается на экране приёма (здесь только счётчик).
    const n = (m.photos || []).length;
    const thumb = h('div', { class: 'thumb' }, fallback(),
      n ? h('span', { class: 'thumb-count' }, icon('photo', 10), String(n)) : null);
    const names = (m.items || []).map((i) => i.name).slice(0, 3).join(', ');
    const label = `${mt.label} ${m.time}, ${m.kcal} ${t('unit.kcal')}`;
    const remove = h('button', {
      class: 'meal-swipe-delete', type: 'button', tabindex: '-1', 'aria-hidden': 'true',
      'aria-label': `${t('meal.del_meal')}: ${names || label}`,
      onclick: async () => {
        if (openMealActions !== actions || deletingMeals.has(m.id)) return;
        deletingMeals.add(m.id);
        remove.disabled = true;
        try {
          await api.del('/meals/' + m.id);
          if (ctx.alive()) { haptic('success'); toast(t('meal.deleted')); }
          dataChanged();
        } catch (e) {
          if (ctx.alive()) toast(e, 'error');
        } finally {
          deletingMeals.delete(m.id);
          remove.disabled = false;
        }
      },
    }, h('span', { class: 'meal-swipe-label' }, icon('trash', 18), t('common.delete')));
    const row = h('button', {
      class: 'row meal-row', type: 'button', 'aria-label': label,
      onclick: () => {
        if (openMealActions === actions) setRevealed(false);
        else nav.go('/meal/' + m.id);
      },
    },
      thumb,
      h('span', { class: 'grow' },
        h('span', { class: 'row-title clamp1' }, names || t('today.no_items')),
        h('span', { class: 'row-sub' }, `${m.time} · ${macroLine(m)}`)),
      h('span', { class: 'meal-kcal' }, m.unresolved_items ? t('nutrition.counted') + ' ' + fmtKcal(m.kcal) : fmtKcal(m.kcal), h('small', null, ' ' + t('unit.kcal'))));
    const element = h('div', { class: 'meal-swipe' }, remove, row);
    const actions = { element, close: () => setRevealed(false) };

    function setRevealed(open) {
      if (open && openMealActions !== actions) openMealActions?.close();
      if (open) openMealActions = actions;
      else if (openMealActions === actions) openMealActions = null;
      element.classList.toggle('is-revealed', open);
      remove.tabIndex = open ? 0 : -1;
      if (open) remove.removeAttribute('aria-hidden');
      else remove.setAttribute('aria-hidden', 'true');
    }

    let gesture = null;
    let suppressSwipeClick = false;
    element.addEventListener('click', (e) => {
      if (suppressSwipeClick && e.detail > 0) {
        e.preventDefault();
        e.stopPropagation();
      }
    }, true);
    row.addEventListener('dragstart', (e) => e.preventDefault());
    element.addEventListener('pointerdown', (e) => {
      if (!e.isPrimary || e.button !== 0) return;
      suppressSwipeClick = false;
      gesture = { id: e.pointerId, x: e.clientX, y: e.clientY, open: openMealActions === actions, width: 0 };
    });
    element.addEventListener('pointermove', (e) => {
      if (gesture?.id !== e.pointerId || !e.buttons) return;
      const dx = e.clientX - gesture.x;
      const dy = e.clientY - gesture.y;
      if (!gesture.width) {
        const horizontal = Math.abs(dx);
        const vertical = Math.abs(dy);
        if (vertical >= 12 && vertical > horizontal * 1.35) {
          gesture = null;
          return;
        }
        if (horizontal < 8 || horizontal <= vertical * 1.35) return;
        if (dx > 0 && !gesture.open) { gesture = null; return; }
        // Start from the visible position if the previous animation is still settling.
        gesture.offset = element.getBoundingClientRect().right - row.getBoundingClientRect().right;
        gesture.width = remove.offsetWidth;
        suppressSwipeClick = true;
        element.setPointerCapture(e.pointerId);
        element.classList.add('is-dragging');
        if (!gesture.open) openMealActions?.close();
      }
      const distance = Math.max(0, Math.min(gesture.width, gesture.offset - dx));
      element.style.setProperty('--meal-swipe-distance', `${distance}px`);
    });

    function finishSwipe(e) {
      if (gesture?.id !== e.pointerId) return;
      const swipe = gesture;
      gesture = null;
      if (!swipe.width) return;
      if (e.type === 'pointerup') {
        const distance = swipe.offset + swipe.x - e.clientX;
        const threshold = swipe.width * (swipe.open ? .65 : .35);
        const reveal = distance >= threshold;
        setRevealed(reveal);
        if (reveal && !swipe.open) haptic('selection');
      }
      element.classList.remove('is-dragging');
      element.style.removeProperty('--meal-swipe-distance');
    }
    element.addEventListener('pointerup', finishSwipe);
    element.addEventListener('pointercancel', finishSwipe);
    element.addEventListener('lostpointercapture', (e) => {
      if (e.target === element) finishSwipe(e);
    });
    element.addEventListener('pointerleave', (e) => {
      if (gesture?.id === e.pointerId && !gesture.width) gesture = null;
    });
    element.addEventListener('keydown', (e) => {
      if (e.key === 'Delete' && e.target === row) {
        e.preventDefault();
        setRevealed(true);
        remove.focus();
      } else if (e.key === 'Escape' && openMealActions === actions) {
        setRevealed(false);
        row.focus();
      }
    });
    return element;
  }

  await load();
  if (!ctx.alive()) {
    window.removeEventListener('app:data', onData);
    return;
  }
  const stopReports = watchReports(() => { if (ctx.alive()) load({ quiet: true }); });
  return () => { window.removeEventListener('app:data', onData); stopReports(); };
}
