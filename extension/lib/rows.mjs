const handlers = new WeakMap();
const actions = [['refresh', '刷新'], ['resume', '重试'], ['delete', '删除']];

function createRow(list, jobId) {
  const entry = document.createElement('li');
  entry.dataset.jobId = jobId;
  entry.classList.add('job-entry');
  const node = document.createElement('button');
  node.dataset.jobId = jobId;
  node.classList.add('job-row');
  node.setAttribute('type', 'button');
  for (const name of ['row-bug', 'row-stage', 'row-count', 'row-bar', 'row-flags']) {
    const span = document.createElement('span');
    span.classList.add(name);
    node.appendChild(span);
  }
  node.children[3].appendChild(document.createElement('span'));
  node.children[3].children[0].classList.add('row-fill');
  node.addEventListener('click', () => handlers.get(list)?.onSelect(jobId));
  entry.appendChild(node);
  const buttons = entry.appendChild(document.createElement('div'));
  buttons.classList.add('row-actions');
  for (const [action, label] of actions) {
    const button = buttons.appendChild(document.createElement('button'));
    button.setAttribute('type', 'button');
    button.classList.add('row-action');
    if (action === 'delete') button.classList.add('danger');
    button.textContent = label;
    button.addEventListener('click', () => {
      if (!button.disabled) handlers.get(list)?.onAction?.(action, jobId);
    });
  }
  return entry;
}

function updateRow(entry, row, selectedId, options) {
  const node = entry.children[0];
  node.children[0].textContent = 'Bug ' + row.bug_id;
  node.children[1].textContent = row.stage;
  node.children[2].textContent = row.total ? `${row.completed} / ${row.total}` : (row.active ? '进行中' : '—');
  const bar = node.children[3];
  bar.classList.toggle('indeterminate', row.active && row.percent === null);
  bar.children[0].style.width = row.percent === null ? '' : row.percent + '%';
  const flags = [];
  if (row.failed) flags.push(`${row.failed} 项失败`);
  if (row.waiting) flags.push(`${row.waiting} 项待浏览器`);
  node.children[4].textContent = flags.join(' · ');
  node.children[4].hidden = !flags.length;
  const selected = row.job_id === selectedId;
  node.classList.toggle('selected', selected);
  node.classList.toggle('terminal', row.terminal);
  node.classList.toggle('active', row.active);
  node.setAttribute('aria-current', String(selected));
  const buttons = entry.children[1];
  buttons.hidden = !options.onAction;
  const busy = Boolean(options.isBusy?.(row.job_id));
  actions.forEach(([action, label], index) => {
    const button = buttons.children[index];
    button.setAttribute('aria-label', `${label} Bug ${row.bug_id}`);
    button.disabled = !options.online || busy ||
      (action === 'resume' && !row.available_actions?.includes('resume')) || (action === 'delete' && Boolean(row.delete_pending));
  });
}

// Rows are keyed by job id and moved, never rebuilt, so scroll position and
// keyboard focus survive the two-second refresh.
export function syncJobRows(list, rows, selectedId, onSelect, options = {}) {
  handlers.set(list, {onSelect, onAction:options.onAction});
  const existing = new Map(Array.from(list.children).map(node => [node.dataset.jobId, node]));
  rows.forEach((row, index) => {
    let node = existing.get(row.job_id);
    if (node) existing.delete(row.job_id);
    else node = createRow(list, row.job_id);
    updateRow(node, row, selectedId, options);
    if (list.children[index] !== node) list.insertBefore(node, list.children[index] || null);
  });
  for (const node of existing.values()) node.remove();
}
