/* Optional browser acceptance test: npm install playwright, then node tests/ui_smoke.cjs.
   PYTHON_BINARY, PLAYWRIGHT_MODULE and BROWSER_EXECUTABLE can override local tooling. */
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { spawn, spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..');
const python = process.env.PYTHON_BINARY || path.join(root, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const tempRoot = fs.realpathSync(os.tmpdir());
const data = fs.mkdtempSync(path.join(tempRoot, 'knowledge-ui-'));
const base = 'http://127.0.0.1:18080';
const env = {...process.env, DATA_DIR:data};
const server = spawn(python, ['-m','app','web','--port','18080'], {cwd:root,env,windowsHide:true,stdio:'ignore'});
let browser;
(async () => {
  for(let attempt=0;attempt<100;attempt++) {
    try { const response=await fetch(base+'/health'); if(response.ok) break; } catch {}
    if(server.exitCode!==null || attempt===99) throw new Error('Test server did not start');
    await new Promise(resolve=>setTimeout(resolve,100));
  }
  browser=await chromium.launch({headless:true,...(process.env.BROWSER_EXECUTABLE ? {executablePath:process.env.BROWSER_EXECUTABLE}: {})});
  const page=await browser.newPage({viewport:{width:1360,height:1000}});
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  await page.goto(base);
  await page.getByRole('heading',{name:'Здесь появятся ваши документы'}).waitFor();
  await page.locator('#file-input').setInputFiles([
    {name:'Инструкция.txt',mimeType:'text/plain',buffer:Buffer.from('Стоимость проекта: 42 рубля.')},
    {name:'Справочник.txt',mimeType:'text/plain',buffer:Buffer.from('Проект завершён в сентябре.')},
  ]);
  await page.getByRole('button',{name:/Загрузить документы/}).click();
  await page.locator('.document-name').filter({hasText:'Инструкция.txt'}).waitFor();
  assert.equal(await page.locator('.document-name').count(),2);
  assert.equal(await page.locator('#processing-count').innerText(),'2');
  const docs=(await (await fetch(base+'/api/documents')).json()).documents;
  const prepare = spawnSync(python,['-c',
    'from app.config import Settings; from app.db import Database; d=Database(Settings().data_dir); [(d.record_file(x["id"], "file-"+x["id"]), d.mark_ready(x["id"])) for x in d.documents()]'
  ],{cwd:root,env,windowsHide:true,encoding:'utf8'});
  assert.equal(prepare.status,0,prepare.stderr);
  await page.waitForFunction(()=>document.getElementById('active-count').textContent==='2');
  const toggle=page.getByRole('switch',{name:'Отключить Инструкция.txt'});
  await toggle.click();
  await page.waitForFunction(()=>document.getElementById('active-count').textContent==='1');
  const current=(await (await fetch(base+'/api/documents')).json()).documents;
  assert.equal(current.find(doc=>doc.name==='Инструкция.txt').active,false);
  fs.mkdirSync(path.join(root,'.cache'),{recursive:true});
  await page.screenshot({path:path.join(root,'.cache','ui-desktop.png'),fullPage:true});
  await page.setViewportSize({width:390,height:844});
  await page.screenshot({path:path.join(root,'.cache','ui-mobile.png'),fullPage:true});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth),JSON.stringify(await page.evaluate(()=>[...document.querySelectorAll('body *')].filter(node=>node.getBoundingClientRect().right>window.innerWidth && getComputedStyle(node).position!=='absolute').map(node=>({tag:node.tagName,className:node.className,width:node.getBoundingClientRect().width})))));
  page.once('dialog',dialog=>dialog.dismiss());
  await page.getByRole('button',{name:'Удалить Инструкция.txt'}).click();
  assert.equal((await (await fetch(base+'/api/documents')).json()).documents.find(doc=>doc.name==='Инструкция.txt').status,'ready');
  page.once('dialog',dialog=>dialog.accept());
  await page.getByRole('button',{name:'Удалить Инструкция.txt'}).click();
  await page.waitForFunction(()=>[...document.querySelectorAll('.status')].some(node=>node.textContent==='Удаление'));
  assert.equal((await (await fetch(base+'/api/documents')).json()).documents.find(doc=>doc.name==='Инструкция.txt').status,'deleting');
  assert.equal(docs.length,2);
  assert.deepEqual(errors,[]);
  console.log('Browser acceptance passed: batch upload, statuses, activity, confirmation, deletion, desktop/mobile, no script errors.');
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{
  if(browser) await browser.close();
  if(server.exitCode===null) {
    server.kill();
    await new Promise(resolve=>server.once('exit',resolve));
  }
  const resolved=fs.realpathSync(data);
  if(path.dirname(resolved)===tempRoot && path.basename(resolved).startsWith('knowledge-ui-')) fs.rmSync(resolved,{recursive:true,force:true});
});
