import test from 'node:test';
import assert from 'node:assert/strict';
import { iworkPageAttachments, matchesAttachmentDownload } from '../../extension/lib/page-attachments.mjs';

const ticket = 'https://iwork.faw.cn/development/project/defect?businessId=1&entityId=2';
const name = '车机视频.mp4';

test('lists a button-only attachment and clicks only its exact row on the expected ticket', () => {
  let clicks = 0;
  const label = {textContent: name, getAttribute: () => null};
  const row = {querySelector: () => label};
  const button = {closest: () => row, ownerDocument: {defaultView: {getComputedStyle: () => ({visibility:'visible'})}},
    getClientRects: () => [{}], matches: () => false, click: () => { clicks++; }};
  globalThis.location = {href:ticket};
  globalThis.document = {querySelectorAll: () => [button]};
  assert.deepEqual(iworkPageAttachments(ticket).names, [name]);
  assert.equal(iworkPageAttachments(ticket.replace('entityId=2', 'entityId=3'), name).ok, false);
  assert.equal(iworkPageAttachments(ticket, '另一段视频.mp4').ok, false);
  assert.equal(iworkPageAttachments(ticket, name).ok, true);
  assert.equal(clicks, 1);
});

test('strips only iWork row metadata from filenames when name labels include the whole row', () => {
  const rows = [
    {title:`${name} | uploader@example.test | 2026-10-28 17:11:20 | 20.10MB`, textContent:name},
    {textContent:'capture.log | system-tester | 2026-10-30 09:28:03 | 43.53KB'},
    {textContent:'trace | annotated.mp4'},
  ];
  const clicks = [];
  const buttons = rows.map((row, index) => ({
    closest: () => ({querySelector: () => ({...row, getAttribute: key => row[key] || null})}),
    ownerDocument: {defaultView: {getComputedStyle: () => ({visibility:'visible'})}},
    getClientRects: () => [{}], matches: () => false, click: () => { clicks.push(index); },
  }));
  globalThis.location = {href:ticket};
  globalThis.document = {querySelectorAll: () => buttons};
  assert.deepEqual(iworkPageAttachments(ticket).names, [name, 'capture.log', 'trace | annotated.mp4']);
  assert.equal(iworkPageAttachments(ticket, name).ok, true);
  assert.deepEqual(clicks, [0]);
});

test('matches filename and ticket before assigning a managed download path', () => {
  const item = {filename:`/Downloads/${name}`, referrer:ticket};
  assert.equal(matchesAttachmentDownload(item, name, ticket), true);
  assert.equal(matchesAttachmentDownload({...item, referrer:ticket.replace('entityId=2', 'entityId=3')}, name, ticket), false);
  assert.equal(matchesAttachmentDownload({...item, referrer:'https://iwork.faw.cn/'}, name, ticket), false);
  assert.equal(matchesAttachmentDownload({...item, filename:'/Downloads/another.mp4'}, name, ticket), false);
  const blob = {filename:'/Downloads/unique.mp4', url:'blob:https://iwork.faw.cn/unique', referrer:''};
  assert.equal(matchesAttachmentDownload(blob, name, ticket, 'unique.mp4'), true);
  assert.equal(matchesAttachmentDownload(blob, name, ticket, 'another-attempt.mp4'), false);
  assert.equal(matchesAttachmentDownload({...blob, url:'blob:https://example.com/unique'}, name, ticket, 'unique.mp4'), false);
});

test('captures a signed OBS popup from the selected row and leaves unrelated popups alone', async () => {
  const link = new URL('https://devops-obs.faw.cn/test-object');
  link.searchParams.set('response-content-disposition', `attachment;filename*=UTF-8''${encodeURIComponent(name)}`);
  link.searchParams.set('Signature', 'synthetic');
  const other = new URL(link);
  other.searchParams.set('response-content-disposition', "attachment;filename*=UTF-8''other.mp4");
  const unrelated = new URL(link);
  unrelated.hostname = 'devops-obs.example.test';
  const opened = [];
  const open = url => { opened.push(String(url)); };
  globalThis.HTMLAnchorElement = class {};
  globalThis.window = {open};
  globalThis.location = {href:ticket};
  const button = {
    closest: () => ({querySelector: () => ({textContent:name, getAttribute: () => null})}),
    ownerDocument: {defaultView: {getComputedStyle: () => ({visibility:'visible'})}},
    getClientRects: () => [{}], matches: () => false,
    click: () => queueMicrotask(() => { window.open(other); window.open(unrelated); window.open(link, '_blank'); }),
  };
  globalThis.document = {querySelectorAll: () => [button]};
  assert.deepEqual(await iworkPageAttachments(ticket, name, 'attempt-marker'), {ok:true, downloadUrl:link.href});
  assert.deepEqual(opened, [other.href, unrelated.href]);
  assert.equal(window.open, open);
});
