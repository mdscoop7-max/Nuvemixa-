/* NUVEMIXA retourformulier: productmenu vullen na controle van e-mail + bestelnummer, foto's slepen, dubbel verzenden voorkomen.
   Werkt ook zonder JavaScript (dan controleert de server bij de eerste keer verzenden en toont de producten). */
(function () {
  var form = document.querySelector('.nvr-form[data-products-url]');
  if (!form) return;
  var email = form.querySelector('[name=email]'), order = form.querySelector('[name=order_number]');
  var product = form.querySelector('[name=product]'), qtyWrap = form.querySelector('[data-qty]'), qty = form.querySelector('[name=qty]');
  var orderMsg = document.getElementById('nvr-order-e'), lastKey = '';
  function setQty() {
    var opt = product.options[product.selectedIndex], max = opt ? parseInt(opt.getAttribute('data-max') || '1', 10) : 1;
    var preview = form.querySelector('[data-product-preview]');
    if (preview) {
      var image = preview.querySelector('[data-product-image]'), sku = preview.querySelector('[data-product-sku]');
      var src = opt ? opt.getAttribute('data-image') || '' : '';
      image.hidden = !src; if (src) image.src = src; else image.removeAttribute('src');
      sku.textContent = opt && opt.value ? 'SKU: ' + (opt.getAttribute('data-sku') || 'Niet beschikbaar') : '';
      preview.hidden = !(opt && opt.value);
    }
    qtyWrap.hidden = !(max > 1);
    var current = parseInt(qty.value || '1', 10);
    qty.innerHTML = '';
    for (var i = 1; i <= Math.max(1, Math.min(max, 99)); i++) { var o = document.createElement('option'); o.textContent = i; if (i === Math.min(current, max)) o.selected = true; qty.appendChild(o); }
  }
  function load() {
    var e = email.value.trim(), n = order.value.trim(), key = e.toLowerCase() + '|' + n.toUpperCase();
    if (!e || !n || e.indexOf('@') < 1 || key === lastKey) return;
    lastKey = key;
    orderMsg.textContent = 'Bestelling controleren…';
    var data = new FormData();
    data.append('_csrf_token', form.querySelector('[name=_csrf_token]').value);
    data.append('email', e); data.append('order_number', n);
    fetch(form.getAttribute('data-products-url'), { method: 'POST', body: data, credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        var keep = product.value;
        product.length = 1;
        if (!res.ok) { orderMsg.textContent = res.error || 'Bestelling niet gevonden.'; order.setAttribute('aria-invalid', 'true'); lastKey = ''; setQty(); return; }
        order.removeAttribute('aria-invalid');
        orderMsg.textContent = '';
        res.lines.forEach(function (l) { var o = document.createElement('option'); o.value = l.id; o.textContent = l.name; o.setAttribute('data-max', l.available); o.setAttribute('data-sku', l.sku || ''); o.setAttribute('data-image', l.image || ''); if (String(l.id) === keep) o.selected = true; product.appendChild(o); });
        if (res.lines.length === 1) product.selectedIndex = 1;
        setQty();
      })
      .catch(function () { orderMsg.textContent = ''; lastKey = ''; });
  }
  email.addEventListener('change', load); order.addEventListener('change', load); order.addEventListener('blur', load);
  product.addEventListener('change', setQty); setQty();
  if (email.value && order.value && product.length <= 1) load();

  var drop = form.querySelector('[data-drop]'), input = document.getElementById('nvr-photos'), list = form.querySelector('[data-files]');
  function show() { var names = [].map.call(input.files || [], function (f) { return f.name; }); list.textContent = names.length ? names.length + ' foto(’s): ' + names.join(', ') : ''; }
  input.addEventListener('change', show);
  ['dragenter', 'dragover'].forEach(function (t) { drop.addEventListener(t, function (ev) { ev.preventDefault(); drop.classList.add('is-over'); }); });
  ['dragleave', 'drop'].forEach(function (t) { drop.addEventListener(t, function () { drop.classList.remove('is-over'); }); });
  drop.addEventListener('drop', function (ev) { ev.preventDefault(); if (ev.dataTransfer && ev.dataTransfer.files.length) { try { input.files = ev.dataTransfer.files; } catch (err) {} show(); } });

  form.addEventListener('submit', function () {
    var btn = form.querySelector('.nvr-submit');
    setTimeout(function () { btn.disabled = true; btn.lastChild.textContent = 'Bezig met aanmelden…'; }, 0);
  });
})();
