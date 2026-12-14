/* v3.20.2 honey.js — мёд на всех страницах панели.
 *
 * 1. Плашка баланса в сайдбаре (все страницы со сайдбаром, кроме /wheel:
 *    там остаток живёт в зоне ставок — плашку сайдбара прячем).
 * 2. Анимация зачисления/списания: honeyUpdate(balance, delta) —
 *    вспышка плашки + всплывающий тост «+N 🍯» / «−N 🍯».
 * 3. honeyRefresh() — перечитать баланс через /api/honey/balance.
 *
 * Использование из игр: после победы/поражения вызвать
 *   honeyUpdate(newBalance, delta) — и мёд «прилетает» с анимацией.
 */
(function () {
  'use strict';

  var knownBalance = null;   // что уже показано (для вычисления дельты)
  var refreshTimer = null;

  function isWheelPage() {
    return /\/wheel\/?$/.test(location.pathname);
  }

  function fmt(n) {
    n = Math.abs(parseInt(n, 10) || 0);
    return n.toLocaleString('ru-RU');
  }

  function renderBalance(balance, animateDelta) {
    var el = document.getElementById('sb-honey');
    var bal = document.getElementById('sb-honey-balance');
    var delta = document.getElementById('sb-honey-delta');
    if (!el || !bal) return;
    if (isWheelPage()) {
      // v3.20.2 (требование №3): на странице колеса мёд — в зоне ставок
      el.style.display = 'none';
      var zone = document.getElementById('bets-balance');
      if (zone) zone.textContent = fmt(balance) + ' 🍯';
      return;
    }
    el.style.display = '';
    bal.textContent = fmt(balance) + ' 🍯';
    // v3.20.3: свёрнутый сайдбар — бейдж-остаток на иконке + tooltip
    el.setAttribute('data-balance', balance > 999 ? '999+' : String(balance));
    el.setAttribute('data-tooltip', 'Мёд: ' + fmt(balance));
    if (animateDelta) {
      if (delta) {
        delta.hidden = false;
        delta.textContent = (animateDelta > 0 ? '+' : '−') + fmt(animateDelta);
        delta.className = 'sb-honey-delta ' + (animateDelta > 0 ? 'plus' : 'minus');
        setTimeout(function () { delta.hidden = true; }, 3200);
      }
      el.classList.remove('flash-up', 'flash-down');
      void el.offsetWidth;  // рестарт анимации
      el.classList.add(animateDelta > 0 ? 'flash-up' : 'flash-down');
      showToast(animateDelta);
    }
    knownBalance = balance;
  }

  function showToast(delta) {
    var t = document.createElement('div');
    t.className = 'honey-toast ' + (delta > 0 ? 'plus' : 'minus');
    t.textContent = (delta > 0 ? '+' : '−') + fmt(delta) + ' 🍯 ' +
                    (delta > 0 ? 'зачислено' : 'списано');
    document.body.appendChild(t);
    setTimeout(function () { t.remove(); }, 2700);
  }

  /* Публичный API: обновить баланс с анимацией дельты.
   * honeyUpdate(150, +150) — победа в PVP: вспышка + тост.
   * honeyUpdate(90, -10)  — списание (подарок/лотерея). */
  window.honeyUpdate = function (balance, delta) {
    renderBalance(balance, delta || 0);
  };

  /* Перечитать баланс с сервера. animate — подсветить дельту, если баланс
   * изменился с последнего известного значения. */
  window.honeyRefresh = function (animate) {
    fetch('/api/honey/balance', { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d || d.ok === undefined) return;
        var delta = 0;
        if (knownBalance !== null && animate) delta = d.balance - knownBalance;
        renderBalance(d.balance, delta);
      })
      .catch(function () {});
  };

  /* Мягкий автопослерефреш: раз в 60с — чужие начисления (пчела, подарки,
   * модерация) тоже подсвечиваются, дельта анимируется только если
   * страница видна (document.hidden — не дёргаем фоном). */
  function startAutoRefresh() {
    if (refreshTimer) clearInterval(refreshTimer);
    refreshTimer = setInterval(function () {
      if (!document.hidden) window.honeyRefresh(true);
    }, 60000);
  }

  function boot() {
    window.honeyRefresh(false);
    startAutoRefresh();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
