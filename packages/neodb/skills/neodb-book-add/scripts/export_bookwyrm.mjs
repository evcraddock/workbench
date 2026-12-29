#!/usr/bin/env node
// Read-only export of an authenticated BookWyrm shelf. No cookies/tokens are exported.
import {createRequire} from 'node:module';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const toolsDir = process.env.BROWSER_TOOLS_DIR || path.join(os.homedir(), '.pi/agent/git/github.com/evcraddock/todu-workflow/skills/browser-tools');
const require = createRequire(path.join(toolsDir, 'package.json'));
const puppeteer = require('puppeteer-core');
const shelfName = process.argv[2] || 'read';
if (!['read', 'stopped-reading'].includes(shelfName) || process.argv.length > 3) throw new Error('Usage: export_bookwyrm.mjs [read|stopped-reading]');
const folder = path.join(os.homedir(), '.cache/neodb-book-add/bookwyrm-' + shelfName);
const file = path.join(folder, 'shelf.json');
const shelf = 'https://bookwyrm.social/user/evcraddock/books/' + shelfName;
const deadline = Date.now() + 100000;
fs.mkdirSync(folder, {recursive:true, mode:0o700});
let state = fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, 'utf8')) : {source:shelf, pages:{}, complete:false};
if (state.source !== shelf) throw new Error('Unexpected export source');
if (Object.values(state.pages).flat().some(r=>!Object.hasOwn(r,'shelved_text'))) {
 const backup=file+'.before-shelved-backfill.json';
 if (!fs.existsSync(backup)) fs.writeFileSync(backup,JSON.stringify(state,null,2),{mode:0o600});
}
const save = () => {
 const tmp = file + '.tmp';
 fs.writeFileSync(tmp, JSON.stringify(state,null,2), {mode:0o600});
 fs.renameSync(tmp,file);
};
const browser = await puppeteer.connect({browserURL:'http://localhost:9222',defaultViewport:null});
try {
 const page = (await browser.pages()).find(p => {
  const u = new URL(p.url());
  return u.origin === 'https://bookwyrm.social' && u.pathname === new URL(shelf).pathname;
 });
 if (!page) throw new Error('Open the requested shelf in logged-in Chromium first');
 await page.bringToFront();
 const metadata = await page.evaluate(async url => {
  const r=await fetch(url,{headers:{Accept:'application/activity+json'}});
  if(!r.ok) throw new Error('Shelf API HTTP '+r.status);
  const d=await r.json();
  return {total:d.totalItems,last:d.last};
 },shelf);
 const last = Number(new URL(metadata.last).searchParams.get('page'));
 if (!Number.isInteger(last) || last<1 || last>1000 || !Number.isInteger(metadata.total)) throw new Error('Invalid shelf counts');
 if (state.total !== undefined && state.total !== metadata.total) throw new Error('Shelf changed during export; review saved snapshot before restarting');
 state.total=metadata.total;
 state.last_page=last;
 for(let n=1;n<=last;n++) {
  if(state.pages[n]?.every(r=>Object.hasOwn(r,'shelved_text'))) continue;
  if(Date.now()>deadline-12000) break;
  const url=shelf+'?page='+n;
  const response=await page.goto(url,{waitUntil:'domcontentloaded',timeout:20000});
  if(response && response.status()===429) throw new Error('BookWyrm rate limited; stop and retry later');
  const result=await page.evaluate(async url => {
   const heads=Array.from(document.querySelectorAll('thead th')).map(e=>e.textContent.trim());
   const shelved=heads.findIndex(h=>/^Shelved\b/.test(h));
   const started=heads.findIndex(h=>h==='Started');
   const finished=heads.findIndex(h=>h==='Finished');
   const stopped=heads.findIndex(h=>h==='Until');
   const isStopped=new URL(url).pathname.endsWith('/stopped-reading');
   if(shelved<0 || started<0 || (isStopped ? stopped<0 : finished<0)) throw new Error('Source date columns absent; sign into BookWyrm in this Chromium tab');
   const rows=Array.from(document.querySelectorAll('tr.book-preview')).map(row=>{
    const cells=Array.from(row.querySelectorAll('td'));
    const titleCell=cells.find(c=>c.getAttribute('data-title')==='Title');
    const authorCell=cells.find(c=>c.getAttribute('data-title')==='Author');
    const link=titleCell?.querySelector('a[href*="/book/"]');
    if(!link || !authorCell) throw new Error('Incomplete shelf row');
    return {bookwyrm_url:link.href,title:link.textContent.trim(),authors:Array.from(authorCell.querySelectorAll('a')).map(a=>a.textContent.trim()),shelved_text:cells[shelved].textContent.trim(),start_text:cells[started].textContent.trim(),finish_text:finished<0 ? '' : cells[finished].textContent.trim(),...(isStopped ? {stopped_text:cells[stopped].textContent.trim()} : {})};
   });
   const r=await fetch(url,{headers:{Accept:'application/activity+json'}});
   if(!r.ok) throw new Error('Shelf page API HTTP '+r.status);
   const data=await r.json();
   const items=data.orderedItems || data.items;
   if(!Array.isArray(items)) throw new Error('No shelf items in JSON');
   for(const row of rows) {
    const id=new URL(row.bookwyrm_url).pathname.match(/^\/book\/(\d+)/)?.[1];
    let item=items.find(x=>new URL(x.id).pathname.match(/^\/book\/(\d+)/)?.[1]===id);
    // Old shelf additions can share timestamps; HTML/AP tie ordering differs.
    // Keep the authenticated HTML row/dates and fetch its edition explicitly.
    if(!item) {
     await new Promise(resolve=>setTimeout(resolve,500));
     const edition=await fetch('https://bookwyrm.social/book/'+id,{headers:{Accept:'application/activity+json'},signal:AbortSignal.timeout(20000)});
     if(!edition.ok) throw new Error('Edition API HTTP '+edition.status);
     item=await edition.json();
     if(item.type!=='Edition' || item.title.toLocaleLowerCase()!==row.title.toLocaleLowerCase()) throw new Error('Edition identity mismatch');
    }
    row.id=id;
    row.isbns=[item.isbn13,item.isbn10].filter(Boolean);
    row.subtitle=item.subtitle || null;
    row.language=item.languages || [];
   }
   if(rows.length!==items.length) throw new Error('HTML/API row count differs');
   return rows;
  },url);
  if (state.pages[n] && JSON.stringify(state.pages[n].map(r=>r.id).sort())!==JSON.stringify(result.map(r=>r.id).sort())) throw new Error('Shelf page identities changed; source snapshot requires review');
  state.pages[n]=result;
  state.exported_at=new Date().toISOString();
  save();
  console.log(JSON.stringify({page:n,last_page:last,books:result.length}));
  await new Promise(resolve=>setTimeout(resolve,1000));
 }
 const rows=Object.values(state.pages).flat();
 const unique=new Set(rows.map(r=>r.id));
 state.complete=Object.keys(state.pages).length===last && rows.length===state.total && unique.size===rows.length;
 if(Object.keys(state.pages).length===last && !state.complete) throw new Error('Export count/uniqueness validation failed');
 save();
 console.log(JSON.stringify({file,total:state.total,exported:rows.length,pages:Object.keys(state.pages).length,complete:state.complete}));
} catch(error) {
 console.error(JSON.stringify({error:error.message}));
 process.exitCode=1;
} finally {await browser.disconnect();}
