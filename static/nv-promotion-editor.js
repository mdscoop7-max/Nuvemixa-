(() => {
  const form = document.querySelector('.pm form');
  if (!form) return;
  const localImages = new Map();
  function update(card) {
    const id = card.dataset.promotionEditor;
    const value = key => form.elements.namedItem(`r${id}_${key}`)?.value || '';
    document.querySelectorAll(`[data-promotion-id="${id}"]`).forEach(banner => {
      banner.style.setProperty('--promo-bg', value('background'));
      banner.style.setProperty('--promo-color', value('color'));
      const assign = (selector, text) => { const el = banner.querySelector(selector); if (el) el.textContent = text; };
      if (banner.classList.contains('nv-deal')) {
        assign('.nv-deal-title', `${id === '0' ? '◷' : '◇'} ${value('title')}`);
        const amount = Number(value('amount') || 0);
        const labels = {percent: `−${amount}%`, fixed: `€ ${amount.toFixed(2)} korting`, price: `€ ${amount.toFixed(2)}`, bogo: '1+1 GRATIS', three_two: '2+1 GRATIS'};
        assign('.nv-deal-claim', labels[value('kind')] || '');
        assign('.nv-deal-button', value('button') + ' ›');
        let description = banner.querySelector('.nv-deal-copy>span:not(.nv-deal-button)');
        if (!description) { description = document.createElement('span'); banner.querySelector('.nv-deal-copy').insertBefore(description, banner.querySelector('.nv-deal-button')); }
        description.textContent = [value('subtitle'), value('description')].filter(Boolean).join(' · ');
      } else {
        assign('.nv-sponsor-copy>strong', value('name'));
        assign('.nv-sponsor-copy>span', value('description'));
        assign('.nv-sponsor-copy>b', value('offer_text'));
      }
      for (const [key, className] of [['image', banner.classList.contains('nv-deal') ? 'nv-deal-image' : 'nv-sponsor-scene'], ['logo', 'nv-sponsor-logo']]) {
        const url = localImages.get(`${id}_${key}`) || value(key);
        if (!url || !(url.startsWith('/static/') || url.startsWith('/img/extra/') || url.startsWith('https://') || url.startsWith('blob:'))) continue;
        let img = banner.querySelector(`.${className}`);
        if (!img) { img = document.createElement('img'); img.className = className; img.alt = ''; (key === 'logo' ? banner.querySelector('.nv-sponsor-copy') : banner).prepend(img); }
        img.src = url;
      }
    });
    document.querySelectorAll('.pm-preview .nv-offers,.pm-preview .nv-sponsor-strip').forEach(strip => {
      [...strip.querySelectorAll('[data-promotion-id]')].sort((a,b) => {
        const pos = el => Number(form.elements.namedItem(`r${el.dataset.promotionId}_position`)?.value || 0);
        return pos(a)-pos(b);
      }).forEach(banner=>strip.appendChild(banner));
    });
  }
  form.addEventListener('input', event => {
    const card = event.target.closest('[data-promotion-editor]');
    if (card) update(card);
  });
  form.addEventListener('change', event => {
    const card = event.target.closest('[data-promotion-editor]');
    if (!card) return;
    if (event.target.type === 'file' && event.target.files[0]) {
      const key = event.target.name.replace(/^r/, '').replace(/_file$/, '');
      const previous = localImages.get(key);
      if (previous) URL.revokeObjectURL(previous);
      localImages.set(key, URL.createObjectURL(event.target.files[0]));
    }
    update(card);
  });
})();
