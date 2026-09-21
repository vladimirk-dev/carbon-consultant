"use strict";
const $ = (id) => document.getElementById(id);
const state = { files: [], uploading: false, fingerprint: "", config: {max_document_mb:25,max_batch_files:20,max_documents:100}, busy: new Set() };
const statuses = {queued:"В очереди", processing:"Обработка", ready:"Готов", error:"Ошибка", deleting:"Удаление"};
let noticeTimer;
function notice(text, error=false) {
  clearTimeout(noticeTimer);
  $("notice").textContent = text;
  $("notice").className = "notice" + (error ? " error" : "");
  $("notice").hidden = false;
  if (!error) noticeTimer = setTimeout(() => { $("notice").hidden = true; }, 8000);
}
async function api(url, options={}) {
  const response = await fetch(url, options);
  const body = await response.json();
  if (!response.ok) throw new Error(typeof body.detail === "string" ? body.detail : "Не удалось выполнить действие.");
  return body;
}
function bytes(size) {
  return size < 1024*1024 ? `${Math.max(1,Math.round(size/1024))} КБ` : `${(size/1024/1024).toFixed(1)} МБ`;
}
function element(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}
function selection() {
  $("selection").replaceChildren();
  state.files.forEach((file, index) => {
    const chip = element("div", "file-chip");
    chip.append(element("span", "", `${file.name} · ${bytes(file.size)}`));
    const remove = element("button", "", "×");
    remove.type = "button";
    remove.disabled = state.uploading;
    remove.setAttribute("aria-label", `Убрать ${file.name} из загрузки`);
    remove.onclick = () => { state.files.splice(index, 1); selection(); };
    chip.append(remove);
    $("selection").append(chip);
  });
  $("selection-count").textContent = `Выбрано файлов: ${state.files.length}`;
  $("upload-actions").hidden = state.files.length === 0;
}
function selectFiles(files) {
  if (state.uploading) return;
  const errors = [];
  for (const file of files) {
    if (!/\.(pdf|txt|doc|docx)$/i.test(file.name)) {errors.push(`${file.name}: поддерживаются PDF, TXT, DOC и DOCX.`);continue;}
    if (!file.size || file.size > state.config.max_document_mb*1024*1024) {errors.push(`${file.name}: нужен непустой файл до ${state.config.max_document_mb} МБ.`);continue;}
    if (state.files.length >= state.config.max_batch_files) {errors.push(`За один раз можно загрузить до ${state.config.max_batch_files} файлов.`);break;}
    if (!state.files.some(f => f.name===file.name && f.size===file.size && f.lastModified===file.lastModified)) state.files.push(file);
  }
  selection();
  if (errors.length) notice(errors.join("\n"), true);
}
$("file-input").onchange = (event) => {selectFiles(event.target.files); event.target.value="";};
for (const name of ["dragenter", "dragover"]) $("drop-zone").addEventListener(name, event => {event.preventDefault();if (!state.uploading) $("drop-zone").classList.add("dragging");});
for (const name of ["dragleave", "drop"]) $("drop-zone").addEventListener(name, event => {event.preventDefault();$("drop-zone").classList.remove("dragging");});
$("drop-zone").addEventListener("drop", event => selectFiles(event.dataTransfer.files));
window.addEventListener("dragover", event => event.preventDefault());
window.addEventListener("drop", event => event.preventDefault());
function upload(form) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/documents");
    xhr.timeout = 180000;
    xhr.upload.onprogress = event => {if(event.lengthComputable) $("upload-progress").value = event.loaded/event.total*100;};
    xhr.onload = () => {
      try {
        const body = JSON.parse(xhr.responseText);
        if(xhr.status < 200 || xhr.status >= 300) reject(new Error(typeof body.detail === "string" ? body.detail : "Ошибка загрузки."));
        else resolve(body);
      } catch { reject(new Error("Сервер вернул некорректный ответ.")); }
    };
    xhr.onerror = () => reject(new Error("Связь с сервером потеряна. Обновите список документов перед повторной загрузкой."));
    xhr.ontimeout = () => reject(new Error("Загрузка заняла слишком много времени. Проверьте список перед повторной загрузкой."));
    xhr.send(form);
  });
}
$("upload-form").onsubmit = async event => {
  event.preventDefault();
  if (!state.files.length || state.uploading) return;
  state.uploading = true;
  $("upload-button").disabled = true;
  $("file-input").disabled = true;
  $("upload-button").textContent = "Загрузка…";
  $("upload-progress").hidden = false;
  $("upload-progress").value = 0;
  selection();
  const form = new FormData();
  state.files.forEach(file => form.append("files", file));
  try {
    const body = await upload(form);
    const successful = body.results.filter(result => result.ok).length;
    const failed = body.results.filter(result => !result.ok);
    notice([successful ? `Загружено документов: ${successful}. Обработка началась.` : "", ...failed.map(result => `${result.name}: ${result.error}`)].filter(Boolean).join("\n"), failed.length>0);
    state.files = state.files.filter((file,index) => !body.results[index]?.ok);
    await refresh();
  } catch(error) {notice(error.message,true);}
  finally {
    state.uploading=false; $("upload-button").disabled=false; $("file-input").disabled=false;
    $("upload-button").textContent="Загрузить документы ↗"; $("upload-progress").hidden=true; selection();
  }
};
async function change(doc, action, button) {
  if (state.busy.has(doc.id)) return;
  if (action === "delete" && !window.confirm(`Удалить «${doc.name}» из общей базы знаний для всех пользователей?`)) return;
  state.busy.add(doc.id);button.disabled=true;
  try {
    const url = `/api/documents/${encodeURIComponent(doc.id)}`;
    if (action === "active") await api(url, {method:"PATCH",headers:{"Content-Type":"application/json"},body:JSON.stringify({active:!doc.active})});
    else if (action === "delete") await api(url,{method:"DELETE"});
    else await api(url+"/retry",{method:"POST"});
    await refresh();
  } catch(error) {notice(error.message,true);}
  finally {state.busy.delete(doc.id);button.disabled=false;}
}
function render(docs) {
  $("total-count").textContent=docs.filter(doc=>doc.status!=="deleting").length;
  $("active-count").textContent=docs.filter(doc=>doc.active).length;
  $("processing-count").textContent=docs.filter(doc=>["queued","processing"].includes(doc.status)).length;
  $("library-count").textContent=docs.length;
  $("empty-state").hidden=docs.length>0;
  $("documents").replaceChildren();
  for(const doc of docs) {
    const row=element("tr");
    const nameCell=element("td");
    const layout=element("div","document-cell");
    layout.append(element("span","document-icon",doc.name.split(".").pop().toUpperCase()));
    const details=element("div");details.append(element("div","document-name",doc.name),element("div","document-size",bytes(doc.size)));
    layout.append(details);nameCell.append(layout);
    const date=element("td","",new Date(doc.created_at*1000).toLocaleDateString("ru-RU",{day:"2-digit",month:"short",year:"numeric"}));
    const status=element("td");status.append(element("span",`status ${doc.status}`,statuses[doc.status]||doc.status));
    if(doc.error) status.append(element("div","row-error",doc.error));
    if(doc.status==="error") {
      const retry=element("button","retry-button","Повторить обработку");retry.onclick=()=>change(doc,"retry",retry);status.append(retry);
    }
    const active=element("td");const toggle=element("button","switch"+(doc.active?" on":""));
    toggle.type="button";toggle.setAttribute("role","switch");toggle.setAttribute("aria-checked",String(doc.active));
    toggle.setAttribute("aria-label",`${doc.active?"Отключить":"Включить"} ${doc.name}`);toggle.disabled=doc.status!=="ready";
    toggle.onclick=()=>change(doc,"active",toggle);active.append(toggle);
    const actions=element("td");const remove=element("button","delete-button","×");remove.type="button";
    remove.setAttribute("aria-label",`Удалить ${doc.name}`);remove.disabled=doc.status==="deleting";
    remove.onclick=()=>change(doc,"delete",remove);actions.append(remove);
    row.append(nameCell,date,status,active,actions);$("documents").append(row);
  }
}
let refreshing=false;
async function refresh() {
  if(refreshing) return;
  refreshing=true;
  try {
    const body=await api("/api/documents");const fingerprint=JSON.stringify(body.documents);
    if(fingerprint!==state.fingerprint){state.fingerprint=fingerprint;render(body.documents);}
  } catch(error) {notice("Не удалось обновить документы. Проверяем соединение…",true);}
  finally {refreshing=false;}
}
async function init() {
  try {state.config=await api("/api/config");$("limits").textContent=`PDF, TXT, DOC, DOCX · до ${state.config.max_document_mb} МБ на файл`;}
  catch {notice("Не удалось подключиться к серверу.",true);}
  await refresh();
  try {const health=await api("/health");if(!health.worker_recent) notice("Обработчик документов пока не запущен. Загруженные файлы будут ожидать обработки.");} catch { /* next refresh retries the connection */ }
  setInterval(refresh,3000);
}
init();
