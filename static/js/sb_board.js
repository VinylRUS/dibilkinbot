/* v3.20.9: «Морской бой» — общий рендер досок для режима бота (/games/sb?mode=bot)
   и PVP-комнат (/games/sb/<код>). Спека morskoy_boy_design_spec.md:
   - свои корабли видны ЦЕЛЬНЫМИ плашками (соседние клетки одного корабля
     визуально объединены, внешние углы скруглены);
   - поле соперника — только пустые клетки + известные результаты выстрелов
     (никаких силуэтов чужих кораблей, пока не потоплены правилами);
   - попадание и промах различаются ФОРМОЙ маркера, не только цветом
     (крест vs кольцо);
   - легенда соответствует фактическому флоту (4/3/2/1) и реальным
     состояниям, включая награду режима;
   - адаптив: на узком экране — вертикальная компоновка, доска не режется,
     при нехватке ширины — прокрутка только самой сетки, координаты видны.

   Публичный API (window.SB):
     SB.cellClass       — словарь классов клеток (для отладки/тестов)
     SB.buildBoard(el, opts)          — построить сетку 10×10 + координаты
     SB.applyShots(el, shots, cls)    — нанести выстрелы списком [r,c]
     SB.drawFleet(el, ships, opts)     — цельные свои корабли (+ранен/потоплен)
     SB.shipsLeft(ships, shots)        — сколько кораблей не потоплено
   Используется из templates/games_sb.html и templates/games_sb_room.html. */
'use strict';

window.SB = (function () {
  const N = 10;

  // классы клеток — единый контракт CSS (доски бота и PVP выглядят одинаково)
  const cellClass = {
    water: 'sb-water',       // пустая (доступная для выстрела, если ход)
    ship: 'sb-ship',         // своя целая клетка корабля
    shipHit: 'sb-ship-hit',  // своя клетка, в которую попал соперник
    sunk: 'sb-sunk',         // потопленный корабль (свой или раскрытый враг)
    hit: 'sb-hit',           // попадание по сопернику (крест)
    miss: 'sb-miss',         // промах (кольцо)
  };

  function qs(el, r, c) {
    return el.querySelector('[data-r="' + r + '"][data-c="' + c + '"]');
  }

  /* Построить сетку: строка-«шапка» с координатами столбцов, затем 10 строк
     с координатой строки слева. Координаты лежат в .sb-viewport, чтобы при
     горизонтальной прокрутке на мобильном оставаться на месте (sticky). */
  function buildBoard(el, opts) {
    opts = opts || {};
    const clickable = !!opts.clickable;
    let html = '<div class="sb-viewport"><div class="sb-grid">';
    html += '<div class="sb-corner"></div>';
    for (let c = 1; c <= N; c++) html += '<div class="sb-coord">' + c + '</div>';
    for (let r = 1; r <= N; r++) {
      html += '<div class="sb-coord">' + r + '</div>';
      for (let c = 1; c <= N; c++) {
        html += '<div class="sb-cell ' + cellClass.water + (clickable ? ' sb-clickable' : '') +
          '" data-r="' + (r - 1) + '" data-c="' + (c - 1) + '" role="button" tabindex="-1"></div>';
      }
    }
    html += '</div></div>';
    el.innerHTML = html;
    el.classList.toggle('sb-board-clickable', clickable);
    return el;
  }

  function mark(el, r, c, addCls, removeWater) {
    const cell = qs(el, r, c);
    if (!cell) return;
    if (removeWater !== false) cell.classList.remove(cellClass.water, 'sb-clickable');
    cell.classList.add(addCls);
    return cell;
  }

  /* Выстрелы списком [r,c] классом cls (miss/hit) — хеш не нужен, объём мал. */
  function applyShots(el, shots, cls) {
    for (const s of (shots || [])) mark(el, s[0], s[1], cls);
  }

  /* Свои корабли: каждая клетка получает sb-ship + биты формы (first/last/
     vertical) для скругления внешних углов цельной плашки; раненые клетки —
     маркер поверх корпуса (shipHit), потоплен целиком — sunk (полная плашка). */
  function drawFleet(el, ships, opts) {
    opts = opts || {};
    const shots = opts.shots || [];               // выстрелы соперника по мне
    const shotSet = new Set(shots.map(s => s[0] + ':' + s[1]));
    for (const ship of (ships || [])) {
      // ship: [{r,c},...] (бот) или [[r,c],...] (PVP) — нормализуем
      const cells = (ship[0] && typeof ship[0] === 'object')
        ? ship.map(c => [c.r, c.c]) : ship;
      const sunk = cells.every(([r, c]) => shotSet.has(r + ':' + c));
      const vertical = cells.length > 1 && cells[0][0] !== cells[1][0];
      cells.forEach(([r, c], i) => {
        const cell = qs(el, r, c);
        if (!cell) return;
        cell.classList.remove(cellClass.water, 'sb-clickable');
        cell.classList.add(sunk ? cellClass.sunk : cellClass.ship);
        // биты формы: крайние клетки корабля для скругления цели
        if (i === 0) cell.classList.add(vertical ? 'sb-top' : 'sb-left');
        if (i === cells.length - 1) cell.classList.add(vertical ? 'sb-bottom' : 'sb-right');
        if (sunk) return;
        if (shotSet.has(r + ':' + c)) cell.classList.add(cellClass.shipHit);
      });
    }
  }

  /* Сколько кораблей из ships (любого формата) не потоплено выстрелами shots. */
  function shipsLeft(ships, shots) {
    const shotSet = new Set((shots || []).map(s => s[0] + ':' + s[1]));
    let left = 0;
    for (const ship of (ships || [])) {
      const cells = (ship[0] && typeof ship[0] === 'object')
        ? ship.map(c => [c.r, c.c]) : ship;
      if (!cells.every(([r, c]) => shotSet.has(r + ':' + c))) left++;
    }
    return left;
  }

  return { N, cellClass, buildBoard, mark, applyShots, drawFleet, shipsLeft };
})();
