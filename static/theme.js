// 深色模式（2026-11-30，跟發文牆同一套）：沒選過就跟系統；按頂列 Dark 鈕固定，記在這台裝置。
// 放在 <head> 不加 defer，畫面出來前就套上，不會先閃一下淺色。
(function () {
  var root = document.documentElement;
  try { var t = localStorage.getItem('jao-theme'); if (t === 'dark' || t === 'light') root.dataset.theme = t; } catch (e) {}
  var mq = window.matchMedia('(prefers-color-scheme: dark)');
  function dark() { return root.dataset.theme ? root.dataset.theme === 'dark' : mq.matches; }
  function show() { document.querySelectorAll('.n-theme').forEach(function (b) { b.setAttribute('aria-pressed', dark()); }); }
  document.addEventListener('click', function (e) {
    if (!e.target.closest('.n-theme')) return;
    var t = dark() ? 'light' : 'dark';
    root.dataset.theme = t;
    try { localStorage.setItem('jao-theme', t); } catch (err) {}
    show();
  });
  document.addEventListener('DOMContentLoaded', show);
  if (mq.addEventListener) mq.addEventListener('change', show);
})();
