const $ = selector => document.querySelector(selector);
const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
}[char]));
const kindLabel = kind => kind === 'JOB' ? 'SCRIPT' : kind;

function setTheme(theme) {
  const light = theme === 'light';
  document.documentElement.dataset.theme = light ? 'light' : 'dark';
  localStorage.setItem('studio-sync-theme', light ? 'light' : 'dark');
  const toggle = $('#theme-toggle');
  toggle.setAttribute('aria-pressed', String(light));
  toggle.setAttribute('aria-label', light ? 'Ativar modo escuro' : 'Ativar modo claro');
  toggle.title = light ? 'Ativar modo escuro' : 'Ativar modo claro';
  toggle.querySelector('span').textContent = light ? '☾' : '☀';
  document.querySelector('meta[name="theme-color"]').content = light ? '#ffffff' : '#11131c';
  $('.mark').src = light ? 'studio-sync-light.png' : 'studio-sync.png';
  document.querySelector('link[rel="icon"]').href = light ? 'studio-sync-light.png' : 'studio-sync.png';
}

let busy = false;
let authenticated = false;
let folderParent = '';
let changes = [];
let selectedChanges = new Set();
let currentPage = 1;
let pageSize = 20;
let toastTimer;
let actionController;
let folderController;
let currentStep = 1;
let analysisReady = false;

const stepDescriptions = {
  1: 'Entre com sua conta Betha para iniciar.',
  2: 'Selecione a entidade e o sistema de origem.',
  3: 'Escolha a pasta local e os tipos de artefato.',
  4: 'Revise as diferenças e sincronize os itens selecionados.'
};

const versionLabels = {
  current: ['Versão atual', 'A ferramenta está na versão mais recente disponível no GitHub.'],
  unavailable: ['Verificação indisponível', 'Não foi possível confirmar a versão no GitHub. A versão local foi iniciada.'],
  local: ['Versão local', 'A ferramenta não foi iniciada a partir de um clone Git verificável.']
};

function updateVersionStatus(status) {
  const element = $('#version-status');
  const normalized = Object.hasOwn(versionLabels, status) ? status : 'unavailable';
  const [label, description] = versionLabels[normalized];
  element.className = `version-tag ${normalized}`;
  element.textContent = label;
  element.title = description;
}

function contextSelected() {
  return authenticated && Boolean($('#entity').value) && Boolean($('#access').value) && !$('#access').disabled;
}

function availableStep() {
  if (!authenticated) return 1;
  if (analysisReady) return 4;
  if (contextSelected()) return 3;
  return 2;
}

function updateWizard() {
  const maximum = availableStep();
  if (currentStep > maximum) currentStep = maximum;
  document.querySelectorAll('[data-panel]').forEach(panel => {
    panel.hidden = Number(panel.dataset.panel) !== currentStep;
  });
  document.querySelectorAll('.wizard-step').forEach(step => {
    const number = Number(step.dataset.step);
    step.disabled = busy || number > maximum;
    step.classList.toggle('active', number === currentStep);
    step.classList.toggle('complete', number < currentStep || number < maximum);
    step.setAttribute('aria-current', number === currentStep ? 'step' : 'false');
  });
  $('#step-description').textContent = stepDescriptions[currentStep];
  $('#context-next').disabled = busy || !contextSelected();
  $('#auto-open').disabled = busy || !contextSelected();
  updateAnalyzeAvailability();
}

function goToStep(step) {
  if (step > availableStep()) return;
  currentStep = step;
  updateWizard();
  document.querySelector(`[data-panel="${step}"]`)?.querySelector('.entity-select-trigger:not(:disabled), select:not([hidden]), input, button:not(:disabled)')?.focus();
  window.scrollTo({top: 0, behavior: 'smooth'});
}

function invalidateAnalysis() {
  if (!analysisReady && !changes.length) return;
  analysisReady = false;
  changes = [];
  selectedChanges.clear();
  currentPage = 1;
  renderChanges();
  updateWizard();
}

function toast(message) {
  const element = $('#toast');
  clearTimeout(toastTimer);
  element.className = 'toast';
  element.textContent = message;
  element.classList.add('show');
  toastTimer = setTimeout(() => element.classList.remove('show'), 3500);
}

function synchronizationToast(result) {
  const element = $('#toast');
  const items = Array.isArray(result.items) ? result.items : [];
  const visible = items.slice(0, 5);
  const remaining = Math.max(0, items.length - visible.length);
  clearTimeout(toastTimer);
  element.className = 'toast sync-toast';
  element.innerHTML = `
    <div class="toast-head">
      <span class="toast-success" aria-hidden="true">✓</span>
      <div><strong>Sincronização concluída</strong><small>${result.written} arquivo(s) gravado(s)</small></div>
      <button type="button" class="toast-close" aria-label="Fechar notificação">×</button>
    </div>
    <div class="toast-totals">
      <span><b>${result.created || 0}</b> criado(s)</span>
      <span><b>${result.updated || 0}</b> atualizado(s)</span>
    </div>
    <ul class="toast-items">${visible.map(item => `
      <li title="${esc(item.path)}">
        <span class="toast-action ${esc(item.action)}">${item.action === 'CRIAR' ? 'CRIADO' : 'ATUALIZADO'}</span>
        <div><strong>${esc(item.title)}</strong><small>${esc(kindLabel(item.kind))}</small></div>
      </li>`).join('')}
    </ul>
    ${remaining ? `<p class="toast-more">e mais ${remaining} arquivo(s).</p>` : ''}`;
  element.querySelector('.toast-close').onclick = () => element.classList.remove('show');
  element.classList.add('show');
  toastTimer = setTimeout(() => element.classList.remove('show'), 9000);
}

function confirmAction({eyebrow, title, description, acceptLabel, icon = '✓', count = null}) {
  return new Promise(resolve => {
    const modal = $('#confirm-modal');
    const accept = $('#confirm-accept');
    const cancel = $('#confirm-cancel');
    const summary = $('#confirm-summary');
    const previousFocus = document.activeElement;
    $('#confirm-eyebrow').textContent = eyebrow;
    $('#confirm-title').textContent = title;
    $('#confirm-description').textContent = description;
    $('#confirm-icon').textContent = icon;
    accept.textContent = acceptLabel;
    summary.hidden = count === null;
    if (count !== null) $('#confirm-count').textContent = count;
    modal.hidden = false;
    document.body.classList.add('modal-open');

    const finish = confirmed => {
      modal.hidden = true;
      document.body.classList.remove('modal-open');
      document.removeEventListener('keydown', onKeydown);
      previousFocus?.focus();
      resolve(confirmed);
    };
    const onKeydown = event => {
      if (event.key === 'Escape') finish(false);
    };
    accept.onclick = () => finish(true);
    cancel.onclick = () => finish(false);
    modal.onclick = event => { if (event.target === modal) finish(false); };
    document.addEventListener('keydown', onKeydown);
    requestAnimationFrame(() => accept.focus());
  });
}

function confirmSynchronization(count, directoryChanges = []) {
  const folderNotice = directoryChanges.length
    ? ` Também serão feitas estas alterações de pastas: ${directoryChanges.join(' ')}`
    : '';
  return confirmAction({
    eyebrow: 'CONFIRMAR SINCRONIZAÇÃO',
    title: 'Sincronizar arquivos selecionados?',
    description: `Os arquivos locais serão criados ou atualizados com o conteúdo do Studio Extensões.${folderNotice}`,
    acceptLabel: 'Sincronizar agora →',
    count
  });
}

async function request(url, options = {}) {
  const response = await fetch(url, {headers: {'Content-Type': 'application/json'}, ...options});
  const data = await response.json();
  if (!response.ok) throw Error(data.error || 'A operação falhou');
  return data;
}

function searchedChanges() {
  const query = $('#script-search').value.trim().toLocaleLowerCase('pt-BR');
  if (!query) return changes;
  return changes.filter(change => [change.title, kindLabel(change.kind), change.message, change.path]
    .some(value => String(value || '').toLocaleLowerCase('pt-BR').includes(query)));
}

function selectedStatuses() {
  const statuses = new Set(
    [...document.querySelectorAll('.status-filter:checked')]
      .flatMap(input => input.value.split(','))
  );
  return statuses;
}

function filteredChanges() {
  const statuses = selectedStatuses();
  return searchedChanges().filter(change => change.status === 'PENDENTE' || statuses.has(change.status));
}

function currentPageSourceChanges() {
  const filtered = filteredChanges();
  const pageCount = Math.max(1, Math.ceil(filtered.length / pageSize));
  currentPage = Math.min(Math.max(1, currentPage), pageCount);
  const start = (currentPage - 1) * pageSize;
  return filtered.slice(start, start + pageSize);
}

function currentPageChanges() {
  return currentPageSourceChanges();
}

function showLoading(visible, message = 'Aguarde um momento...') {
  $('#loading').hidden = !visible;
  $('#loading-message').textContent = message;
  $('#loading-cancel').disabled = !visible || !actionController;
}

function updateGuidance() {
  updateWizard();
}

function updateSelection() {
  const validIndexes = new Set(changes.filter(change => change.actionable).map(change => change.index));
  selectedChanges = new Set([...selectedChanges].filter(index => validIndexes.has(index)));
  const pageActionable = currentPageChanges().filter(change => change.actionable);
  const selectedOnPage = pageActionable.filter(change => selectedChanges.has(change.index)).length;
  const toggle = $('#select-page');
  toggle.checked = pageActionable.length > 0 && selectedOnPage === pageActionable.length;
  toggle.indeterminate = selectedOnPage > 0 && selectedOnPage < pageActionable.length;
  const allActionable = changes.filter(change => change.actionable);
  const allLoaded = changes.length > 0 && changes.every(change => change.loaded);
  const allSelected = allLoaded && allActionable.length > 0 && allActionable.every(change => selectedChanges.has(change.index));
  $('#select-all').textContent = allSelected ? 'Limpar seleção' : `Selecionar todos (${changes.length})`;
  $('#selection-count').textContent = `${selectedChanges.size} selecionado(s)`;
  $('#sync').disabled = busy || selectedChanges.size === 0;
  updateGuidance();
}

function updateAnalyzeAvailability() {
  $('#analyze').disabled = busy || !contextSelected() || !$('#folder').value.trim();
}

function renderChanges() {
  const searched = searchedChanges();
  const filtered = filteredChanges();
  const rows = currentPageChanges();
  let emptyMessage = 'Analise o repositório para visualizar as diferenças.';
  if (changes.length && !searched.length) emptyMessage = 'Nenhum script corresponde à pesquisa.';
  else if (searched.length && !filtered.length) emptyMessage = 'Nenhum item corresponde às situações selecionadas.';
  $('#rows').innerHTML = rows.length ? rows.map(change => {
    const folderDetail = (change.directoryChanges || []).join(' ');
    const detail = [change.message, folderDetail, change.path].filter(Boolean).join(' • ');
    const displayedKind = kindLabel(change.kind);
    const problem = change.status === 'CONFLITO' || change.status === 'ERRO';
    const checkbox = change.actionable
      ? `<input class="change-check" type="checkbox" data-index="${change.index}" ${selectedChanges.has(change.index) ? 'checked' : ''} aria-label="Selecionar ${esc(change.title)}">`
      : '<span class="not-actionable" title="Este item precisa ser revisado">—</span>';
    return `<tr class="${problem ? 'problem-row' : ''}">
      <td class="select-column">${checkbox}</td>
      <td class="status-cell"><span class="badge ${esc(change.status)}">${esc(change.status)}</span></td>
      <td class="type-cell" title="${esc(displayedKind)}">${esc(displayedKind)}</td>
      <td class="file-name" title="${esc(change.title)}">
        <span class="file-title">${esc(change.title)}</span>
        <small class="mobile-kind">${esc(displayedKind)}</small>
        ${detail ? `<small class="mobile-detail ${problem ? 'problem-detail' : ''}">${esc(detail)}</small>` : ''}
      </td>
      <td class="detail ${problem ? 'problem-detail' : ''}">${esc(detail)}</td>
    </tr>`;
  }).join('') : `<tr class="empty"><td colspan="5">${emptyMessage}</td></tr>`;
  document.querySelectorAll('.change-check').forEach(checkbox => {
    checkbox.onchange = () => {
      const index = Number(checkbox.dataset.index);
      checkbox.checked ? selectedChanges.add(index) : selectedChanges.delete(index);
      updateSelection();
    };
  });
  const pageCount = Math.max(1, Math.ceil(filtered.length / pageSize));
  const first = filtered.length ? (currentPage - 1) * pageSize + 1 : 0;
  const last = Math.min(currentPage * pageSize, filtered.length);
  $('#page-summary').textContent = filtered.length ? `${first}–${last} de ${filtered.length} item(ns)` : 'Nenhum item';
  $('#page-indicator').textContent = `Página ${currentPage} de ${pageCount}`;
  $('#first-page').disabled = busy || currentPage <= 1;
  $('#previous-page').disabled = busy || currentPage <= 1;
  $('#next-page').disabled = busy || currentPage >= pageCount;
  $('#last-page').disabled = busy || currentPage >= pageCount;
  updateSelection();
}

async function loadChanges(clearSelection = false, resetPage = true) {
  changes = await request('/api/changes');
  if (clearSelection) selectedChanges.clear();
  if (resetPage) currentPage = 1;
  renderChanges();
}

async function loadRows(rows) {
  const missing = rows.filter(change => !change.loaded).map(change => change.index);
  if (!missing.length) return;
  await action(async signal => {
    await request('/api/page', {
      method: 'POST', signal, body: JSON.stringify({changes: missing})
    });
    await loadChanges(false, false);
  });
}

async function loadCurrentPage() {
  renderChanges();
  await loadRows(currentPageSourceChanges());
}

async function refresh() {
  const state = await request('/api/state');
  busy = state.busy;
  authenticated = state.authenticated;
  $('#status').textContent = state.status;
  updateVersionStatus(state.versionStatus);
  $('#account').textContent = state.authenticated ? state.user : 'Nenhuma sessão conectada';
  $('#login').textContent = state.authenticated ? 'Trocar conta ↗' : 'Entrar no Studio Extensões ↗';
  $('#create').textContent = state.counts.CRIAR;
  $('#update').textContent = state.counts.ATUALIZAR;
  $('#unchanged').textContent = state.counts.INALTERADO;
  $('#pending').textContent = state.counts.PENDENTE || 0;
  $('#problems').textContent = state.counts.CONFLITO + state.counts.ERRO;
  document.querySelectorAll('button').forEach(button => button.disabled = busy);
  $('#undo').disabled = busy || !state.canUndo;
  showLoading(busy, state.status);
  renderChanges();
  updateWizard();
}

async function waitUntilIdle() {
  for (let attempt = 0; attempt < 100; attempt++) {
    const state = await request('/api/state');
    if (!state.busy) return;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
}

async function action(callback) {
  busy = true;
  actionController = new AbortController();
  document.querySelectorAll('button').forEach(button => button.disabled = true);
  showLoading(true, 'Preparando a operação...');
  try { await callback(actionController.signal); }
  catch (error) { if (error.name !== 'AbortError') toast(error.message); }
  finally {
    if (actionController.signal.aborted) await waitUntilIdle();
    actionController = undefined;
    busy = false;
    showLoading(false);
    await refresh();
  }
}

$('#loading-cancel').onclick = async () => {
  if (!actionController) return;
  actionController.abort();
  $('#loading-cancel').disabled = true;
  $('#loading-message').textContent = 'Cancelando operação...';
  try { await request('/api/cancel', {method: 'POST'}); }
  catch (_) { toast('A aplicação foi atualizada. Feche-a e abra novamente para habilitar o cancelamento.'); }
};

$('#login').onclick = () => action(async signal => {
  await request('/api/authenticate', {
    method: 'POST', signal, body: JSON.stringify({resetSession: authenticated})
  });
  authenticated = true;
  analysisReady = false;
  currentStep = 2;
});

async function browseFolder(path = '') {
  folderController?.abort();
  folderController = new AbortController();
  const message = $('#folder-message');
  message.textContent = 'Carregando...';
  try {
    const data = await request('/api/folders', {method: 'POST', signal: folderController.signal, body: JSON.stringify({path})});
    folderParent = data.parent;
    $('#folder-current').value = data.path;
    $('#folder-up').disabled = !data.parent;
    $('#folder-list').innerHTML = data.directories.length
      ? data.directories.map(item => `<button data-path="${esc(item.path)}"><span>📁</span>${esc(item.name)}</button>`).join('')
      : '<p>Esta pasta não contém subpastas.</p>';
    $('#folder-list').querySelectorAll('button').forEach(button => button.onclick = () => browseFolder(button.dataset.path));
    message.textContent = `${data.directories.length} pasta(s)`;
  } catch (error) { if (error.name !== 'AbortError') message.textContent = error.message; }
}

$('#choose').onclick = () => {
  $('#folder-modal').hidden = false;
  document.body.classList.add('modal-open');
  browseFolder($('#folder').value);
};
function closeFolderDialog() {
  folderTarget = '';
  folderController?.abort();
  $('#folder-modal').hidden = true;
  if ($('#auto-modal').hidden) document.body.classList.remove('modal-open');
  $('#choose').focus();
}
$('#folder-cancel').onclick = closeFolderDialog;
$('#folder-modal').onclick = event => {
  if (event.target === $('#folder-modal')) closeFolderDialog();
};
$('#folder-up').onclick = () => folderParent && browseFolder(folderParent);
$('#folder-go').onclick = () => browseFolder($('#folder-current').value);
$('#folder-current').onkeydown = event => { if (event.key === 'Enter') browseFolder(event.currentTarget.value); };
$('#folder-select').onclick = () => {
  if (folderTarget === 'auto') {
    folderTarget = '';
    $('#auto-folder').value = $('#folder-current').value;
    $('#folder-modal').hidden = true;
    savePrefs({folder: $('#auto-folder').value});
    return;
  }
  const changed = $('#folder').value !== $('#folder-current').value;
  $('#folder').value = $('#folder-current').value;
  $('#folder-modal').hidden = true;
  document.body.classList.remove('modal-open');
  if (changed) invalidateAnalysis();
  savePrefs({folder: $('#folder').value});
  loadFilterCount();
  updateWizard();
};

// ---- Filtros (.studio-sync.json) ----
const FILTER_FIELDS = ['ignorarPalavras', 'ignorarAtributos', 'somentePalavras', 'somenteAtributos'];
const ATTRIBUTE_FILTERS = new Set(['ignorarAtributos', 'somenteAtributos']);
const filterValues = Object.fromEntries(FILTER_FIELDS.map(field => [field, []]));

function showFilterCount(active) {
  $('#filters-count').hidden = !active;
  $('#filters-count').textContent = active;
  $('#filters-open').title = active
    ? `${active} regra(s) de filtro ativa(s) nesta pasta`
    : 'Escolha quais artefatos buscar e sincronizar';
}

async function fetchFilters() {
  return request('/api/filters', {method: 'POST', body: JSON.stringify({folder: $('#folder').value})});
}

async function loadFilterCount() {
  if (!$('#folder').value.trim()) return showFilterCount(0);
  try { showFilterCount((await fetchFilters()).active); } catch (_) { showFilterCount(0); }
}

const attributeText = rule => rule.valor == null ? rule.chave : `${rule.chave}=${rule.valor}`;

function parseAttribute(text) {
  const separator = text.indexOf('=');
  return separator < 0 ? {chave: text.trim()} : {chave: text.slice(0, separator).trim(), valor: text.slice(separator + 1).trim()};
}

const chipBox = field => $(`.chip-input[data-field="${field}"]`);

function renderFilterField(field) {
  const box = chipBox(field);
  const input = box.querySelector('input');
  box.querySelectorAll('.chip, .chip-or').forEach(node => node.remove());
  filterValues[field].forEach((value, index) => {
    if (index) {
      const separator = document.createElement('span');
      separator.className = 'chip-or';
      separator.textContent = 'ou';
      input.before(separator);
    }
    const chip = document.createElement('span');
    chip.className = 'chip';
    chip.innerHTML = `<span title="${esc(value)}">${esc(value)}</span><button type="button" aria-label="Remover ${esc(value)}">×</button>`;
    chip.querySelector('button').onclick = event => {
      event.stopPropagation();
      filterValues[field].splice(index, 1);
      renderFilterField(field);
      input.focus();
    };
    input.before(chip);
  });
  input.placeholder = filterValues[field].length ? 'adicionar outro...' : box.dataset.placeholder;
  updateFiltersSummary();
}

// Crava o texto digitado como um novo valor do campo (Enter ou ao sair dele).
function commitFilterInput(field) {
  const input = chipBox(field).querySelector('input');
  const text = input.value.trim();
  if (!text) return true;
  const value = ATTRIBUTE_FILTERS.has(field) ? parseAttribute(text) : text;
  if (ATTRIBUTE_FILTERS.has(field) && !value.chave) {
    $('#filters-message').textContent = 'Informe a chave do atributo, ex.: centralExtensoesPadrao=Sim';
    return false;
  }
  const label = ATTRIBUTE_FILTERS.has(field) ? attributeText(value) : value;
  if (!filterValues[field].some(item => item.toLocaleLowerCase('pt-BR') === label.toLocaleLowerCase('pt-BR'))) {
    filterValues[field].push(label);
  }
  input.value = '';
  $('#filters-message').textContent = '';
  renderFilterField(field);
  return true;
}

function updateFiltersSummary() {
  const quoted = values => values.map(value => `<q>${esc(value)}</q>`).join(' ou ');
  const sentence = (verb, words, attributes) => {
    const parts = [];
    if (words.length) parts.push(`cujo nome contém ${quoted(words)}`);
    if (attributes.length) parts.push(`que tenham o atributo ${quoted(attributes)}`);
    return parts.length ? `${verb} artefatos ${parts.join(' <b>e</b> ')}.` : '';
  };
  const text = [
    sentence('Ignora', filterValues.ignorarPalavras, filterValues.ignorarAtributos),
    sentence('Busca somente', filterValues.somentePalavras, filterValues.somenteAtributos)
  ].filter(Boolean).join(' ');
  $('#filters-summary').innerHTML = text || 'Sem filtros: todos os artefatos dos tipos marcados são buscados.';
}

function fillFilters(filters) {
  FILTER_FIELDS.forEach(field => {
    const items = filters[field] || [];
    filterValues[field] = ATTRIBUTE_FILTERS.has(field) ? items.map(attributeText) : [...items];
    chipBox(field).querySelector('input').value = '';
    renderFilterField(field);
  });
}

function collectFilters() {
  if (!FILTER_FIELDS.every(commitFilterInput)) return null;
  return Object.fromEntries(FILTER_FIELDS.map(field => [
    field, ATTRIBUTE_FILTERS.has(field) ? filterValues[field].map(parseAttribute) : [...filterValues[field]]
  ]));
}

FILTER_FIELDS.forEach(field => {
  const box = chipBox(field);
  const input = box.querySelector('input');
  box.onclick = () => input.focus();
  input.onblur = () => commitFilterInput(field);
  input.onkeydown = event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      commitFilterInput(field);
    } else if (event.key === 'Backspace' && !input.value && filterValues[field].length) {
      filterValues[field].pop();
      renderFilterField(field);
    }
  };
});

function closeFiltersDialog() {
  $('#filters-modal').hidden = true;
  document.body.classList.remove('modal-open');
  $('#filters-open').focus();
}

$('#filters-open').onclick = async () => {
  const folder = $('#folder').value.trim();
  if (!folder) return toast('Escolha a pasta local antes de configurar os filtros.');
  try { fillFilters((await fetchFilters()).filters); } catch (error) { return toast(error.message); }
  $('#filters-file').textContent = `${folder.replace(/[\\/]+$/, '')}/.studio-sync.json`;
  $('#filters-message').textContent = '';
  $('#filters-modal').hidden = false;
  document.body.classList.add('modal-open');
  $('#filter-ignore-words').focus();
};
$('#filters-cancel').onclick = closeFiltersDialog;
$('#filters-close').onclick = closeFiltersDialog;
$('#filters-modal').onclick = event => {
  if (event.target === $('#filters-modal')) closeFiltersDialog();
};
$('#filters-save').onclick = async () => {
  const filters = collectFilters();
  if (!filters) return;
  try {
    const data = await request('/api/saveFilters', {
      method: 'POST', body: JSON.stringify({folder: $('#folder').value, filters})
    });
    showFilterCount(data.active);
    closeFiltersDialog();
    invalidateAnalysis();
    updateWizard();
    toast(data.active
      ? 'Filtros salvos. Clique em Analisar diferenças para aplicá-los.'
      : 'Filtros removidos. Clique em Analisar diferenças para buscar todos os artefatos.');
  } catch (error) { $('#filters-message').textContent = error.message; }
};

document.addEventListener('keydown', event => {
  if (event.key !== 'Escape') return;
  if (!$('#filters-modal').hidden) {
    event.preventDefault();
    closeFiltersDialog();
  } else if (!$('#folder-modal').hidden) {
    event.preventDefault();
    closeFolderDialog();
  } else if (!$('#auto-modal').hidden && $('#loading').hidden) {
    event.preventDefault();
    closeAutoDialog();
  } else if (!$('#loading').hidden && actionController) {
    event.preventDefault();
    $('#loading-cancel').click();
  }
});

document.querySelectorAll('.wizard-step').forEach(step => {
  step.onclick = () => goToStep(Number(step.dataset.step));
});
document.querySelectorAll('.wizard-back').forEach(button => {
  button.onclick = () => goToStep(Number(button.dataset.target));
});
$('#context-next').onclick = () => goToStep(3);
$('#change-context').onclick = () => goToStep(2);
$('#entity').addEventListener('change', () => {
  invalidateAnalysis();
  updateWizard();
});
$('#access').addEventListener('change', () => {
  const system = $('#access').selectedOptions[0]?.textContent;
  if (!$('#access').disabled && $('#entity').value && system) savePrefs({entity: $('#entity').value, system});
  invalidateAnalysis();
  updateWizard();
});

let searchTimer;
$('#script-search').oninput = () => {
  currentPage = 1;
  renderChanges();
  clearTimeout(searchTimer);
  searchTimer = setTimeout(loadCurrentPage, 250);
};
document.querySelectorAll('.status-filter').forEach(input => {
  input.onchange = () => {
    currentPage = 1;
    renderChanges();
  };
});
$('#select-page').onchange = event => {
  currentPageChanges().filter(change => change.actionable).forEach(change => {
    event.currentTarget.checked ? selectedChanges.add(change.index) : selectedChanges.delete(change.index);
  });
  renderChanges();
};
$('#select-all').onclick = async () => {
  const loadedActionable = changes.filter(change => change.actionable);
  const allLoaded = changes.length > 0 && changes.every(change => change.loaded);
  const allSelected = allLoaded && loadedActionable.length > 0
    && loadedActionable.every(change => selectedChanges.has(change.index));
  if (!allSelected) await loadRows(changes);
  const actionable = changes.filter(change => change.actionable);
  actionable.forEach(change => allSelected ? selectedChanges.delete(change.index) : selectedChanges.add(change.index));
  renderChanges();
};
$('#page-size').onchange = async event => {
  pageSize = Number(event.currentTarget.value); currentPage = 1; await loadCurrentPage();
};
$('#first-page').onclick = async () => {
  if (currentPage > 1) { currentPage = 1; await loadCurrentPage(); }
};
$('#previous-page').onclick = async () => {
  if (currentPage > 1) { currentPage--; await loadCurrentPage(); }
};
$('#next-page').onclick = async () => {
  const pageCount = Math.max(1, Math.ceil(filteredChanges().length / pageSize));
  if (currentPage < pageCount) { currentPage++; await loadCurrentPage(); }
};
$('#last-page').onclick = async () => {
  const pageCount = Math.max(1, Math.ceil(filteredChanges().length / pageSize));
  if (currentPage < pageCount) { currentPage = pageCount; await loadCurrentPage(); }
};

$('#analyze').onclick = () => action(async signal => {
  await request('/api/analyze', {
    method: 'POST',
    signal,
    body: JSON.stringify({
      access: +$('#access').value,
      folder: $('#folder').value,
      job: $('#job').checked,
      component: $('#component').checked,
      critique: $('#critique').checked,
      dynamicSource: $('#dynamic-source').checked,
      report: $('#report').checked
    })
  });
  await loadChanges(true);
  const firstPage = currentPageSourceChanges();
  if (firstPage.length) {
    await request('/api/page', {
      method: 'POST', signal, body: JSON.stringify({changes: firstPage.map(change => change.index)})
    });
    await loadChanges(false, false);
  }
  analysisReady = true;
  currentStep = 4;
  updateWizard();
});

$('#sync').onclick = async () => {
  const indexes = [...selectedChanges];
  if (!indexes.length) return toast('Selecione ao menos um script.');
  const directoryChanges = [...new Set(
    changes
      .filter(change => indexes.includes(change.index))
      .flatMap(change => change.directoryChanges || [])
  )];
  if (!await confirmSynchronization(indexes.length, directoryChanges)) return;
  await action(async signal => {
    const data = await request('/api/apply', {
      method: 'POST', signal, body: JSON.stringify({changes: indexes})
    });
    synchronizationToast(data);
    selectedChanges.clear();
    await loadChanges();
  });
};

$('#undo').onclick = async () => {
  if (!await confirmAction({
    eyebrow: 'CONFIRMAR RESTAURAÇÃO',
    title: 'Desfazer a última sincronização?',
    description: 'Os arquivos e nomes de pastas alterados na última sincronização serão restaurados para o estado anterior.',
    acceptLabel: 'Desfazer sincronização',
    icon: '↶'
  })) return;
  await action(async signal => {
    const data = await request('/api/undo', {method: 'POST', signal});
    toast(`Última sincronização desfeita: ${data.restored} arquivo(s) restaurado(s).`);
    selectedChanges.clear();
    await loadChanges(true);
  });
};

$('#close').onclick = async () => {
  await request('/api/shutdown', {method: 'POST'});
  document.body.innerHTML = '<main><section class="page-heading"><div><span class="eyebrow">STUDIO EXTENSÕES</span><h1>Aplicação encerrada</h1><p>Esta aba já pode ser fechada.</p></div></section></main>';
};

$('#theme-toggle').onclick = () => {
  setTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light');
};

// Escolhas lembradas entre as sessões (entidade, sistema, pasta e tipos), gravadas no servidor
// porque a porta da interface muda a cada execução e o localStorage é por origem.
const KIND_INPUTS = ['job', 'component', 'critique', 'dynamic-source', 'report'];
const selectedKinds = () => KIND_INPUTS.filter(id => $(`#${id}`).checked);

function savePrefs(patch) {
  request('/api/preferences', {method: 'POST', body: JSON.stringify(patch)}).catch(() => {});
}

async function restorePrefs() {
  try {
    const prefs = await request('/api/preferences');
    if (prefs.folder) {
      $('#folder').value = prefs.folder;
      $('#folder').title = prefs.folder;
    }
    if (Array.isArray(prefs.kinds)) KIND_INPUTS.forEach(id => { $(`#${id}`).checked = prefs.kinds.includes(id); });
  } catch (_) {}
  KIND_INPUTS.forEach(id => $(`#${id}`).addEventListener('change', () => {
    savePrefs({kinds: selectedKinds()});
    invalidateAnalysis();
    updateWizard();
  }));
  loadFilterCount();
  updateWizard();
}

setTheme(document.documentElement.dataset.theme);
restorePrefs();
refresh();
setInterval(() => { if (busy) refresh(); }, 900);

// ---------------------------------------------------------------- sincronização automática
let autoProjects = [];
let folderTarget = '';

const autoKinds = () => ({
  job: $('#job').checked, component: $('#component').checked, critique: $('#critique').checked,
  dynamicSource: $('#dynamic-source').checked, report: $('#report').checked,
});

function openAutoDialog() {
  if (!$('#entity').value) return toast('Selecione uma entidade com acesso ao Orquestrador.');
  if (!$('#auto-folder').value && $('#folder').value) $('#auto-folder').value = $('#folder').value;
  autoProjects = [];
  $('#auto-projects').innerHTML = '';
  $('#auto-tokens').innerHTML = '';
  $('#auto-message').textContent = '';
  $('#auto-run').disabled = true;
  $('#auto-run').hidden = false;
  $('#auto-modal').hidden = false;
  document.body.classList.add('modal-open');
}

function closeAutoDialog() {
  $('#auto-modal').hidden = true;
  document.body.classList.remove('modal-open');
}

function autoBody(extra = {}) {
  return JSON.stringify({entity: $('#entity').value, folder: $('#auto-folder').value, ...extra});
}

function renderAutoProjects() {
  $('#auto-projects').innerHTML = autoProjects.map((project, index) => `
    <div class="auto-row">
      <input type="checkbox" data-index="${index}" ${project.problem ? 'disabled' : 'checked'}>
      <strong>${esc(project.system)}</strong>
      ${project.problem
        ? `<span class="auto-problem">${esc(project.problem)}<br><input type="text" data-folder="${index}" placeholder="Informe a pasta do projeto (repositório Git)"></span>`
        : `<span>${esc(project.base)}</span>`}
    </div>`).join('');
  const hosts = [...new Set(autoProjects.filter(project => !project.problem && project.host && !project.hasToken).map(project => project.host))];
  $('#auto-tokens').innerHTML = hosts.map(host => `
    <div class="auto-token" data-host="${esc(host)}">
      <input type="password" placeholder="Token pessoal do GitLab (${esc(host)})" autocomplete="off">
      <button class="button secondary" type="button">Salvar token</button>
      <p>Crie em <a href="https://${esc(host)}/-/user_settings/personal_access_tokens?name=Studio+Sync&scopes=api,write_repository" target="_blank" rel="noopener">${esc(host)} → Preferências → Tokens de acesso</a> com os escopos <code>api</code> e <code>write_repository</code>. Ele fica no chaveiro do sistema.</p>
    </div>`).join('');
  const savedHosts = [...new Set(autoProjects.filter(project => !project.problem && project.host && project.hasToken).map(project => project.host))];
  $('#auto-tokens').innerHTML += savedHosts.map(host => `
    <div class="auto-token saved" data-host="${esc(host)}">
      <span>Token do GitLab salvo para <strong>${esc(host)}</strong>.</span>
      <button class="quiet" type="button">Remover token</button>
    </div>`).join('');
  $('#auto-tokens').querySelectorAll('.auto-token:not(.saved)').forEach(box => {
    box.querySelector('button').onclick = () => action(async signal => {
      const data = await request('/api/gitlabToken', {
        method: 'POST', signal,
        body: JSON.stringify({host: box.dataset.host, token: box.querySelector('input').value}),
      });
      autoProjects.forEach(project => { if (project.host === box.dataset.host) project.hasToken = true; });
      renderAutoProjects();
      toast(`Token salvo para ${data.user}.${data.persisted ? '' : ' (somente nesta sessão: o chaveiro não está disponível)'}`);
    });
  });
  $('#auto-tokens').querySelectorAll('.auto-token.saved').forEach(box => {
    box.querySelector('button').onclick = () => action(async signal => {
      await request('/api/gitlabTokenRemove', {method: 'POST', signal, body: JSON.stringify({host: box.dataset.host})});
      autoProjects.forEach(project => { if (project.host === box.dataset.host) project.hasToken = false; });
      renderAutoProjects();
      toast('Token removido. Revogue-o também no GitLab se quiser invalidá-lo.');
    });
  });
  const ready = autoProjects.some(project => !project.problem);
  $('#auto-run').hidden = false;
  $('#auto-run').disabled = !ready || hosts.length > 0;
}

function autoFolderOverrides() {
  const folders = {};
  $('#auto-projects').querySelectorAll('input[data-folder]').forEach(input => {
    if (input.value.trim()) folders[autoProjects[Number(input.dataset.folder)].system] = input.value.trim();
  });
  return folders;
}

$('#auto-open').onclick = openAutoDialog;
$('#auto-close').onclick = closeAutoDialog;
$('#auto-choose').onclick = () => {
  folderTarget = 'auto';
  $('#folder-modal').hidden = false;
  browseFolder($('#auto-folder').value || $('#folder').value);
};

$('#auto-plan').onclick = () => {
  if (!$('#auto-folder').value) return toast('Escolha a pasta raiz dos projetos.');
  savePrefs({folder: $('#auto-folder').value});
  return action(async signal => {
    const data = await request('/api/autoPlan', {
      method: 'POST', signal, body: autoBody({folders: autoFolderOverrides()}),
    });
    autoProjects = data.projects;
    renderAutoProjects();
    $('#auto-message').textContent = `${autoProjects.filter(project => !project.problem).length} de ${autoProjects.length} projeto(s) localizado(s).`;
  });
};

$('#auto-run').onclick = async () => {
  const projects = [...$('#auto-projects').querySelectorAll('input[type="checkbox"]:checked')]
    .map(input => ({system: autoProjects[Number(input.dataset.index)].system, access: autoProjects[Number(input.dataset.index)].access}));
  if (!projects.length) return toast('Selecione ao menos um projeto.');
  let preview = [];
  await action(async signal => {
    preview = (await request('/api/autoPreview', {
      method: 'POST', signal, body: autoBody({projects, ...autoKinds()}),
    })).projects;
  });
  const total = preview.reduce((sum, project) => sum + project.files.length, 0);
  if (!preview.length) return;
  if (!total) return toast('Nenhum arquivo para atualizar nos projetos selecionados.');
  const review = await reviewFiles(preview);
  if (!review) return;
  const {files: chosen, branch} = review;
  const projectsToRun = projects
    .filter(project => chosen[project.system]?.length)
    .map(project => ({...project, files: chosen[project.system]}));
  await action(async signal => {
    const data = await request('/api/autoRun', {
      method: 'POST', signal, body: autoBody({branch, projects: projectsToRun, ...autoKinds()}),
    });
    $('#auto-projects').innerHTML = data.results.map(result => `
      <div class="auto-result ${esc(result.status)}">
        <strong>${esc(result.system)}</strong> — ${esc(result.message)}
        ${result.mergeRequest ? `<br><a href="${esc(result.mergeRequest)}" target="_blank" rel="noopener">${esc(result.mergeRequest)}</a>` : ''}
      </div>`).join('');
    $('#auto-run').hidden = true;
    $('#auto-message').textContent = `${data.results.filter(result => result.mergeRequest).length} MR(s) aberto(s).`;
  });
};

$('#auto-modal').onclick = event => { if (event.target === $('#auto-modal')) closeAutoDialog(); };

// Revisão dos arquivos de cada projeto, em árvore: devolve {sistema: [caminhos marcados]} ou null se cancelar.
function reviewFiles(preview) {
  return new Promise(resolve => {
    const labels = {CRIAR: 'novo', ATUALIZAR: 'atualizado'};
    const list = $('#review-list');
    list.replaceChildren();
    $('#review-description').textContent = 'Cada projeto com arquivos marcados terá a branch criada, commit, push e um MR próprio. '
      + 'A lista é uma prévia sobre a pasta atual; o git pull pode alterá-la.';
    const make = (tag, className, text) => {
      const element = document.createElement(tag);
      if (className) element.className = className;
      if (text !== undefined) element.textContent = text;
      return element;
    };
    // Grupo recolhível com caixa de seleção que marca todos os arquivos abaixo dele.
    function group(name, note, level, open) {
      const box = make('div', `tree-group level-${Math.min(level, 6)}`);
      const head = make('div', 'tree-head');
      const arrow = make('button', 'tree-arrow', open ? '▾' : '▸');
      arrow.type = 'button';
      arrow.setAttribute('aria-expanded', String(open));
      const check = make('input');
      check.type = 'checkbox';
      const label = make('label', 'tree-label');
      label.append(check, make('strong', '', name));
      const count = make('span', 'muted', note);
      head.append(arrow, label, count);
      const body = make('div', 'tree-body');
      body.hidden = !open;
      arrow.onclick = () => {
        body.hidden = !body.hidden;
        arrow.textContent = body.hidden ? '▸' : '▾';
        arrow.setAttribute('aria-expanded', String(!body.hidden));
      };
      check.onchange = () => {
        body.querySelectorAll('.tree-leaf:not([hidden]) input').forEach(input => { input.checked = check.checked; });
        refresh();
      };
      box.append(head, body);
      return {box, body, check, count};
    }
    function addFiles(parent, files, prefix, level, system) {
      const folders = new Map();
      files.forEach(file => {
        const parts = file.path.split('/');
        const depth = prefix.length;
        if (parts.length - 1 > depth) {
          const folder = parts[depth];
          if (!folders.has(folder)) folders.set(folder, []);
          folders.get(folder).push(file);
        }
      });
      [...folders.entries()].sort(([a], [b]) => a.localeCompare(b, 'pt-BR')).forEach(([folder, items]) => {
        const child = group(folder, `${items.length}`, level, false);
        child.box.dataset.folder = '1';
        addFiles(child.body, items, [...prefix, folder], level + 1, system);
        parent.append(child.box);
      });
      files.filter(file => file.path.split('/').length - 1 === prefix.length)
        .sort((a, b) => a.path.localeCompare(b.path, 'pt-BR'))
        .forEach(file => {
          const row = make('label', `tree-leaf level-${Math.min(level, 6)}`);
          row.title = file.path;
          const input = make('input');
          input.type = 'checkbox';
          input.checked = true;
          input.dataset.system = system;
          input.dataset.path = file.path;
          row.append(input, make('span', '', file.path.split('/').pop()), make('em', '', labels[file.action] || file.action));
          parent.append(row);
        });
    }
    const idle = [];
    preview.forEach(project => {
      if (!project.files.length) { idle.push(project); return; }
      const top = group(project.system,
        `${project.files.length} arquivo(s)${project.problems ? ` · ${project.problems} com conflito/erro (não alterados)` : ''}`, 0, true);
      top.box.classList.add('tree-project');
      addFiles(top.body, project.files, [], 1, project.system);
      list.append(top.box);
    });
    if (idle.length) {
      const box = make('div', 'tree-idle');
      box.append(make('strong', '', 'Sem alterações (não geram branch nem MR)'));
      idle.forEach(project => box.append(make('div', 'muted', project.error ? `${project.system} — ${project.error}` : project.system)));
      list.append(box);
    }
    const leaves = () => [...list.querySelectorAll('.tree-leaf input')];
    const TICKET = /[A-Za-z][A-Za-z0-9]*-\d+/;
    function validateBranch(checked = leaves().filter(input => input.checked).length) {
      const branch = $('#review-branch').value.trim();
      const valid = TICKET.test(branch);
      $('#review-branch-hint').textContent = !branch ? 'Informe o nome da branch para sincronizar.'
        : valid ? `Commit: #:${branch.match(TICKET)[0].toUpperCase()}: Atualiza artefatos no git`
        : 'O nome precisa conter a chave do chamado (por exemplo COM-1234).';
      $('#review-accept').disabled = checked === 0 || !valid;
    }
    $('#review-branch').oninput = () => validateBranch();
    function refresh() {
      const all = leaves();
      const checked = all.filter(input => input.checked).length;
      $('#review-count').textContent = `${checked} de ${all.length} arquivo(s) marcado(s)`;
      validateBranch(checked);
      // De baixo para cima: cada grupo reflete os arquivos dentro dele.
      [...list.querySelectorAll('.tree-group')].reverse().forEach(box => {
        const files = [...box.querySelectorAll('.tree-leaf input')];
        const check = box.querySelector(':scope > .tree-head input');
        const on = files.filter(input => input.checked).length;
        check.checked = files.length > 0 && on === files.length;
        check.indeterminate = on > 0 && on < files.length;
        box.querySelector(':scope > .tree-head .muted').textContent = box.classList.contains('tree-project')
          ? box.querySelector(':scope > .tree-head .muted').textContent
          : `${on}/${files.length}`;
      });
    }
    list.onchange = event => { if (event.target.closest('.tree-leaf')) refresh(); };
    const expandAll = open => list.querySelectorAll('.tree-group').forEach(box => {
      box.querySelector(':scope > .tree-body').hidden = !open;
      const arrow = box.querySelector(':scope > .tree-head .tree-arrow');
      arrow.textContent = open ? '▾' : '▸';
      arrow.setAttribute('aria-expanded', String(open));
    });
    $('#review-expand').onclick = () => expandAll(true);
    $('#review-collapse').onclick = () => expandAll(false);
    $('#review-search').value = '';
    $('#review-search').oninput = () => {
      const query = $('#review-search').value.trim().toLocaleLowerCase('pt-BR');
      list.querySelectorAll('.tree-leaf').forEach(row => {
        row.hidden = Boolean(query) && !row.title.toLocaleLowerCase('pt-BR').includes(query);
      });
      list.querySelectorAll('.tree-group').forEach(box => {
        const visible = box.querySelectorAll('.tree-leaf:not([hidden])').length > 0;
        box.hidden = Boolean(query) && !visible;
      });
      if (query) expandAll(true);
    };
    const setAll = value => () => {
      list.querySelectorAll('.tree-leaf:not([hidden]) input').forEach(input => { input.checked = value; });
      refresh();
    };
    $('#review-all').onclick = setAll(true);
    $('#review-none').onclick = setAll(false);
    const modal = $('#review-modal');
    const finish = result => {
      modal.hidden = true;
      document.removeEventListener('keydown', onKey, true);
      resolve(result);
    };
    const onKey = event => {
      if (event.key === 'Escape') { event.stopPropagation(); finish(null); }
    };
    $('#review-accept').onclick = () => {
      const chosen = {};
      leaves().filter(input => input.checked).forEach(input => {
        (chosen[input.dataset.system] ||= []).push(input.dataset.path);
      });
      finish({files: chosen, branch: $('#review-branch').value.trim()});
    };
    $('#review-cancel').onclick = () => finish(null);
    $('#review-close').onclick = () => finish(null);
    document.addEventListener('keydown', onKey, true);
    refresh();
    modal.hidden = false;
    $('#review-branch').focus();
  });
}

// ---------------------------------------------------------------- histórico de MRs
let historyItems = [];

function renderHistory() {
  const query = $('#history-search').value.trim().toLocaleLowerCase('pt-BR');
  const shown = historyItems.filter(item => !query
    || [item.system, item.branch, item.mergeRequest].some(value => String(value || '').toLocaleLowerCase('pt-BR').includes(query)));
  $('#history-count').textContent = `${shown.length} de ${historyItems.length} MR(s)`;
  const list = $('#history-list');
  list.replaceChildren();
  if (!shown.length) {
    const empty = document.createElement('p');
    empty.className = 'muted';
    empty.textContent = historyItems.length ? 'Nenhum MR encontrado.' : 'Nenhum MR aberto por esta ferramenta ainda.';
    list.append(empty);
    return;
  }
  shown.forEach(item => {
    const row = document.createElement('div');
    row.className = 'history-row';
    const when = document.createElement('span');
    when.className = 'muted';
    when.textContent = new Date(item.date).toLocaleString('pt-BR', {dateStyle: 'short', timeStyle: 'short'});
    const title = document.createElement('strong');
    title.textContent = item.system;
    const branch = document.createElement('code');
    branch.textContent = item.branch;
    const files = document.createElement('span');
    files.className = 'muted';
    files.textContent = `${item.files ?? 0} arquivo(s)`;
    const link = document.createElement('a');
    link.href = item.mergeRequest;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.textContent = item.mergeRequest;
    row.append(when, title, branch, files, link);
    list.append(row);
  });
}

$('#history-open').onclick = () => action(async () => {
  historyItems = (await request('/api/history')).items;
  $('#history-search').value = '';
  renderHistory();
  $('#history-modal').hidden = false;
  document.body.classList.add('modal-open');
});
$('#history-search').oninput = renderHistory;
function closeHistory() {
  $('#history-modal').hidden = true;
  if ($('#auto-modal').hidden) document.body.classList.remove('modal-open');
}
$('#history-close').onclick = closeHistory;
$('#history-modal').onclick = event => { if (event.target === $('#history-modal')) closeHistory(); };
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !$('#history-modal').hidden && $('#loading').hidden) closeHistory();
});
