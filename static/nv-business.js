(() => {
  const search = document.querySelector('[data-integration-search]');
  for (const button of document.querySelectorAll('main button')) {
    const text = button.textContent.trim().toLocaleLowerCase('nl');
    const kind = /verwijder|annuleer|uitschakel/.test(text) ? 'danger'
      : /toevoeg|opslaan|bevestig|afrond|publiceer|publiceren/.test(text) ? 'success'
      : /ai|onderzoek|concept/.test(text) ? 'research'
      : /koppel|informeer|verstuur/.test(text) ? 'connect'
      : /controle|behandel|beoordeel/.test(text) ? 'review' : 'view';
    button.classList.add('nv-button-' + kind);
  }
  if (!search) return;
  const cards = [...document.querySelectorAll('[data-integration-card]')];
  const empty = document.querySelector('[data-integration-empty]');
  search.addEventListener('input', () => {
    const query = search.value.trim().toLocaleLowerCase('nl');
    cards.forEach(card => { card.hidden = !card.textContent.toLocaleLowerCase('nl').includes(query); });
    empty.hidden = cards.some(card => !card.hidden);
  });
})();
