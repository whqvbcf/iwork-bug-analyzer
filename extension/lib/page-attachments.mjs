export function iworkPageAttachments(expectedUrl, requestedName, marker, cleanup = false) {
  const page = new URL(location.href);
  const expected = new URL(expectedUrl);
  if (page.origin !== 'https://iwork.faw.cn' || page.pathname !== '/development/project/defect' ||
    page.origin !== expected.origin || page.pathname !== expected.pathname || !page.searchParams.get('entityId') ||
    ['businessId', 'entityId'].some(key => page.searchParams.get(key) !== expected.searchParams.get(key))) {
    return {ok:false, error:'请打开原工单页面后重试附件下载'};
  }
  const activeMarker = Symbol.for('iwork-collector-attachment');
  if (cleanup) {
    const active = window[activeMarker];
    if (active?.marker === marker) active.restore();
    return {ok:true};
  }
  const controls = 'button[title="下载文件"],button[aria-label="下载文件"]';
  const metadata = /\s+\|\s+[^|]+?\s+\|\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+\|\s+\d+(?:\.\d+)?\s*(?:B|[KMGT]i?B)$/i;
  const rows = new Map();
  for (const button of document.querySelectorAll(controls)) {
    if (!button.getClientRects().length || button.ownerDocument.defaultView.getComputedStyle(button).visibility === 'hidden') continue;
    const label = button.closest('.ant-upload-span')?.querySelector('.ant-upload-list-item-name');
    const name = (label?.getAttribute('title') || label?.textContent || '').trim().replace(metadata, '').trim();
    if (!name || name === '.' || name === '..' || /[\\/\x00-\x1f]/.test(name)) continue;
    if (rows.has(name)) rows.set(name, null);
    else rows.set(name, button);
  }
  if (requestedName === undefined) return {ok:true, names:[...rows.keys()].slice(0, 100)};
  const button = rows.get(requestedName);
  if (!button || button.matches(':disabled,[aria-disabled="true"]')) {
    return {ok:false, error:'未找到唯一可用的附件下载按钮，请展开原工单页面的附件后重试'};
  }
  if (marker) {
    window[activeMarker]?.restore();
    const identifyUrl = value => {
      try {
        const url = new URL(value);
        if (url.origin !== 'https://devops-obs.faw.cn' || url.username || url.password ||
            !url.searchParams.get('Signature')) return;
        const disposition = url.searchParams.get('response-content-disposition') || '';
        const filename = disposition.match(/;\s*filename\*\s*=\s*UTF-8''([^;]+)\s*$/i)?.[1];
        if (filename && decodeURIComponent(filename) === requestedName) return url.href;
      } catch {}
    };
    const prototype = HTMLAnchorElement.prototype;
    const click = prototype.click;
    const dispatch = prototype.dispatchEvent;
    const open = window.open;
    const previous = Object.fromEntries(['click', 'dispatchEvent'].map(method => [method, Object.getOwnPropertyDescriptor(prototype, method)]));
    let finish;
    const result = new Promise(resolve => { finish = resolve; });
    let expiry;
    const restore = downloadUrl => {
      clearTimeout(expiry);
      delete window[activeMarker];
      window.open = open;
      for (const [method, descriptor] of Object.entries(previous)) {
        if (descriptor) Object.defineProperty(prototype, method, descriptor);
        else delete prototype[method];
      }
      finish(downloadUrl ? {ok:true, downloadUrl} : {ok:true});
    };
    const markedDownload = (anchor, invoke) => {
      const url = identifyUrl(anchor.href);
      if (url) {
        restore(url);
        return true;
      }
      if (anchor.download !== requestedName || !anchor.href.startsWith(`blob:${page.origin}/`)) return invoke();
      restore();
      anchor.download = marker;
      try { return invoke(); }
      finally { anchor.download = requestedName; }
    };
    prototype.click = function () { return markedDownload(this, () => click.call(this)); };
    prototype.dispatchEvent = function (event) {
      return event.type === 'click' ? markedDownload(this, () => dispatch.call(this, event)) : dispatch.call(this, event);
    };
    window.open = function (...args) {
      const url = identifyUrl(args[0]);
      if (!url) return open.apply(this, args);
      restore(url);
      return null;
    };
    window[activeMarker] = {marker, restore};
    expiry = setTimeout(restore, 14000);
    try { button.click(); }
    catch (error) { restore(); throw error; }
    return result;
  }
  button.click();
  return {ok:true};
}

export function matchesAttachmentDownload(item, name, pageUrl, marker) {
  const filename = item.filename?.split(/[\\/]/).at(-1);
  if (item.byExtensionId || !filename) return false;
  try {
    const page = new URL(pageUrl);
    if (marker && filename === marker && item.url?.startsWith(`blob:${page.origin}/`)) return true;
    if (filename !== name) return false;
    const source = new URL(item.referrer);
    return source.origin === 'https://iwork.faw.cn' && source.origin === page.origin &&
      source.pathname === '/development/project/defect' && source.pathname === page.pathname &&
      Boolean(source.searchParams.get('entityId')) &&
      ['businessId', 'entityId'].every(key => source.searchParams.get(key) === page.searchParams.get(key));
  } catch {
    return false;
  }
}
