// "Quem é?": rostos que a câmera viu e ninguém nomeou. Um toque cadastra a pessoa (nome + relação) e ensina o rosto mais nítido.
const RELATION_LABELS = {family: 'Família', friend: 'Amigo(a)', visitor: 'Visita', service: 'Prestador(a)'};
const relationOptions = selected => Object.entries(RELATION_LABELS).map(([value, label]) => `<option value="${value}" ${value === selected ? 'selected' : ''}>${label}</option>`).join('');

let knownPeople = [];

async function loadVisitors() {
  const items = isAdmin() ? await api('/api/visitors/unknown').catch(() => []) : [];
  if (items.length) knownPeople = (await api('/api/people').catch(() => ({profiles: []}))).profiles || [];
  $('#visitors-panel').classList.toggle('hidden', !items.length);
  $('#visitors-count').textContent = `${items.length} para identificar`;
  $('#visitors-list').innerHTML = items.map(item => {
    const best = item.samples[0];
    return `<article class="learning-card" data-visitor="${item.id}"><img src="/people-media/${best.id}.jpg" alt="Rosto de uma pessoa não identificada" loading="lazy"><div><strong>${date(item.last_seen, {day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit'})}</strong><div class="reminder-row"><label class="visually-hidden" for="v-name-${item.id}">Nome</label><input id="v-name-${item.id}" type="text" maxlength="60" placeholder="Nome (ex.: Marcos)" data-visitor-name><label class="visually-hidden" for="v-rel-${item.id}">Relação</label><select id="v-rel-${item.id}" data-visitor-relation>${relationOptions('visitor')}</select><input type="text" data-visitor-hours class="hidden" maxlength="11" placeholder="08:00-17:00" aria-label="Horário permitido do prestador"></div><div class="reminder-row"><label for="v-known-${item.id}" class="small">Ou já é cadastrado(a):</label><select id="v-known-${item.id}" data-visitor-known><option value="">Escolher…</option>${knownPeople.map(p => `<option value="${p.id}" ${p.id === item.suggested_id ? 'selected' : ''}>${escapeHTML(p.name)}${p.id === item.suggested_id ? ' (palpite do sistema)' : ''}</option>`).join('')}</select><button class="button secondary compact" data-visitor-known-save="${item.id}" data-sample="${best.id}">É esta pessoa</button></div><div class="learning-actions"><button class="button primary compact" data-visitor-save="${item.id}" data-sample="${best.id}">Cadastrar como nova</button><button class="text-button" data-visitor-ignore="${item.id}">Não é ninguém</button></div></div></article>`;
  }).join('');
}

$('#visitors-list').addEventListener('change', event => {
  const select = event.target.closest('[data-visitor-relation]');
  if (select) select.closest('article').querySelector('[data-visitor-hours]').classList.toggle('hidden', select.value !== 'service');
});

$('#visitors-list').addEventListener('click', event => {
  const save = event.target.closest('[data-visitor-save]'), ignore = event.target.closest('[data-visitor-ignore]'), known = event.target.closest('[data-visitor-known-save]');
  if (known) {
    const person = known.closest('article').querySelector('[data-visitor-known]').value;
    if (!person) return toast('Escolha quem é na lista.', true);
    const name = knownPeople.find(p => p.id === person)?.name || 'a pessoa';
    return action(known, async () => {
      await api(`/api/person-tracks/${known.dataset.visitorKnownSave}`, {method: 'PATCH', body: JSON.stringify({person_id: person, sample_ids: [known.dataset.sample]})});
      toast(`Rosto ensinado a ${name}. Da próxima vez fica mais fácil reconhecer.`);
      await loadVisitors();
      if (typeof refresh === 'function') refresh();
    });
  }
  if (ignore) return action(ignore, async () => { await api(`/api/person-tracks/${ignore.dataset.visitorIgnore}`, {method: 'DELETE'}); await loadVisitors(); });
  if (!save) return;
  const card = save.closest('article'), name = card.querySelector('[data-visitor-name]').value.trim();
  if (!name) return toast('Escreva o nome da pessoa.', true);
  const relation = card.querySelector('[data-visitor-relation]').value, hours = card.querySelector('[data-visitor-hours]').value.trim();
  action(save, async () => {
    await api('/api/visitors/register', {method: 'POST', body: JSON.stringify({track_id: Number(save.dataset.visitorSave), name, relation, allowed_hours: relation === 'service' && hours ? hours : null, sample_ids: [save.dataset.sample]})});
    toast(`${name} cadastrado(a). Será reconhecido(a) pelo nome.`);
    await loadVisitors();
    if (typeof refresh === 'function') refresh();
  });
});

document.addEventListener('DOMContentLoaded', () => {
  loadVisitors().then(() => { if (new URLSearchParams(location.search).has('quem')) $('#visitors-panel').scrollIntoView({block: 'start'}); });
  setInterval(() => { if (!document.hidden) loadVisitors(); }, 60000);
});
