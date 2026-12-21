const handlers = new WeakMap();

function createRow(list, jobId) {
  const entry = document.createElement('li');
  entry.dataset.jobId = jobId;
  entry.classList.add('job-entry');
  const node = entry.appendChild(document.createElement('button'));
  node.dataset.jobId = jobId;
  node.classList.add('job-row');
  node.setAttribute('type', 'button');
  for (const name of ['row-bug', 'row-stage', 'row-count', 'row-bar', 'row-flags', 'row-title', 'row-time']) {
    const span = node.appendChild(document.createElement('span'));
    span.classList.add(name);
  }
  node.children[3].appendChild(document.createElement('span')).classList.add('row-fill');
  node.addEventListener('click', () => handlers.get(list).onSelect(jobId));
  const more = entry.appendChild(document.createElement('button'));
  more.classList.add('row-more');
  more.setAttribute('type', 'button');
  more.setAttribute('aria-haspopup', 'dialog');
  more.textContent = '⋯';
  more.addEventListener('click', () => {
    if (!more.disabled) handlers.get(list).onMore?.(jobId);
  });
  return entry;
}

function updateRow(entry, row, selectedId, options) {
  const [node, more] = Array.from(entry.children);
  const [bug, stage, count, bar, flags, title, time] = Array.from(node.children);
  entry.dataset.tone = row.tone;
  bug.textContent = 'Bug ' + row.bug_id;
  stage.textContent = row.stage;
  count.textContent = row.total ? `${row.completed} / ${row.total}` : (row.active ? '进行中' : '—');
  bar.classList.toggle('indeterminate', row.active && row.percent === null);
  bar.children[0].style.width = row.percent === null ? '' : row.percent + '%';
  bar.hidden = row.percent === null && !row.active;
  const issues = [];
  if (row.failed) issues.push(`${row.failed} 项失败`);
  if (row.waiting) issues.push(`${row.waiting} 项待浏览器`);
  flags.textContent = issues.join(' · ');
  flags.hidden = !issues.length;
  title.textContent = row.title || '';
  title.title = title.textContent;
  time.textContent = row.timeLabel || '';
  const selected = row.job_id === selectedId;
  node.classList.toggle('selected', selected);
  node.setAttribute('aria-current', String(selected));
  node.disabled = Boolean(options.loading);
  more.setAttribute('aria-label', `Bug ${row.bug_id} 更多操作`);
  more.hidden = !options.onMore;
  more.disabled = !options.online || Boolean(options.loading || options.isBusy?.(row.job_id));
}

// Keep rows keyed by job id across background refreshes.
export function syncJobRows(list, rows, selectedId, onSelect, options = {}) {
  handlers.set(list, {onSelect, onMore:options.onMore});
  const focused = document.activeElement;
  const existing = new Map(Array.from(list.children).map(node => [node.dataset.jobId, node]));
  rows.forEach((row, index) => {
    let node = existing.get(row.job_id);
    if (node) existing.delete(row.job_id);
    else node = createRow(list, row.job_id);
    updateRow(node, row, selectedId, options);
    if (list.children[index] !== node) list.insertBefore(node, list.children[index] || null);
  });
  for (const node of existing.values()) node.remove();
  if (focused && focused !== document.activeElement && list.contains(focused)) focused.focus();
}
