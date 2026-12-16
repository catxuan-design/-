"use strict";

const $ = id => document.getElementById(id);
const ui = {};
let currentState = null;
let selectedPreview = "";
let pollTimer = 0;
let previewZoom = 1;
let previewFitScale = 1;

async function jsonRequest(url, options = {}) {
  const config = {...options};
  if (config.body && typeof config.body !== "string") {
    config.headers = {...config.headers, "Content-Type": "application/json"};
    config.body = JSON.stringify(config.body);
  }
  const response = await fetch(url, config);
  const data = await response.json();
  if (!response.ok || data.ok === false) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function toast(message) {
  ui.toast.textContent = message;
  ui.toast.classList.add("show");
  window.clearTimeout(ui.toastTimer);
  ui.toastTimer = window.setTimeout(() => ui.toast.classList.remove("show"), 3500);
}

function selected(name) { return document.querySelector(`input[name="${name}"]:checked`).value; }
function outputDirectory() { return selected("outputMode") === "custom" ? ui.outputPath.value.trim() : ""; }
function escapeHtml(text) { const div = document.createElement("div"); div.textContent = String(text); return div.innerHTML; }

function renderState(state) {
  currentState = state;
  const active = state.queue.length > 0;
  ui.dropPanel.classList.toggle("hidden", active);
  ui.workArea.classList.toggle("hidden", !active);
  ui.startButton.disabled = state.processing;
  ui.progressText.textContent = state.progressText;
  ui.progress.value = state.processing ? state.progressValue : (active ? state.progressValue : 0);
  ui.queueBody.innerHTML = state.queue.map(item => `<tr data-id="${item.id}"><td title="${escapeHtml(item.path)}">${escapeHtml(item.name)}</td><td>${item.status}</td><td>${item.progress}</td><td>${item.gridType}</td><td>${item.resolution}</td><td>${item.status === "完成" && item.gridPath ? `<span class="preview-link" data-preview="${item.id}">点击预览</span>` : ""}</td></tr>`).join("");
  ui.logText.innerHTML = state.logs.map(log => `<div class="log-${log.level}">[${log.time}] [${log.level.toUpperCase()}] ${escapeHtml(log.message)}</div>`).join("");
  ui.logText.scrollTop = ui.logText.scrollHeight;
  document.querySelectorAll("[data-preview]").forEach(node => node.addEventListener("click", () => openImage(node.dataset.preview)));
}

async function refreshState() {
  try {
    const state = await jsonRequest("/api/state");
    renderState(state);
    window.clearTimeout(pollTimer);
    if (state.processing) pollTimer = window.setTimeout(refreshState, 200);
  } catch (error) { window.clearTimeout(pollTimer); pollTimer = window.setTimeout(refreshState, 600); }
}

async function addPaths(paths) {
  if (!paths || !paths.length) return;
  try {
    const data = await jsonRequest("/api/add", {method: "POST", body: {paths, gridType: selected("grid"), resolution: selected("resolution"), outputDir: outputDirectory()}});
    renderState(data.state);
    refreshState();
  } catch (error) { toast(`添加失败：${error.message}`); }
}

// 由 pywebview 原生 Drop 事件调用。普通 WebView2 File 对象不会公开 Windows 绝对路径。
window.handleNativeDrop = paths => addPaths(Array.isArray(paths) ? paths : []);

async function chooseVideos() {
  if (window.pywebview?.api?.choose_videos) return addPaths(await window.pywebview.api.choose_videos());
  toast("请将视频拖入窗口。桌面 EXE 中也可点击选择文件。");
}

async function chooseOutput() {
  if (!window.pywebview?.api?.choose_output) return toast("请直接输入输出目录。");
  const path = await window.pywebview.api.choose_output();
  if (path) { ui.customDir.checked = true; ui.outputPath.value = path; }
}

async function loadPreviews() {
  try {
    const data = await jsonRequest(`/api/previews?q=${encodeURIComponent(ui.searchInput.value)}`);
    selectedPreview = "";
    ui.previewBody.innerHTML = data.items.map(item => `<tr data-item-id="${item.id}"><td>${escapeHtml(item.name)}</td><td title="${escapeHtml(item.path)}">${escapeHtml(item.path)}</td><td>${item.size}</td><td>${item.date}</td></tr>`).join("");
    ui.previewBody.querySelectorAll("tr").forEach(row => {
      row.addEventListener("click", () => { ui.previewBody.querySelectorAll("tr").forEach(other => other.classList.remove("selected")); row.classList.add("selected"); selectedPreview = row.dataset.itemId; });
      row.addEventListener("dblclick", () => openImage(row.dataset.itemId));
    });
  } catch (error) { toast(`刷新失败：${error.message}`); }
}

function openImage(itemId) {
  selectedPreview = itemId;
  previewZoom = 1;
  ui.previewImage.src = `/api/preview/${encodeURIComponent(itemId)}?t=${Date.now()}`;
  ui.imageDialog.showModal();
}

function layoutPreviewImage() {
  if (!ui.previewImage.naturalWidth || !ui.previewImage.naturalHeight) return;
  const availableWidth = Math.max(1, ui.imageStage.clientWidth - 14);
  const availableHeight = Math.max(1, ui.imageStage.clientHeight - 14);
  previewFitScale = Math.min(1, availableWidth / ui.previewImage.naturalWidth, availableHeight / ui.previewImage.naturalHeight);
  const width = Math.max(1, Math.round(ui.previewImage.naturalWidth * previewFitScale * previewZoom));
  ui.previewImage.style.width = `${width}px`;
  ui.previewImage.style.height = "auto";
  ui.zoomText.textContent = `${Math.round(previewZoom * 100)}%`;
}

function setPreviewZoom(value) {
  previewZoom = Math.min(8, Math.max(.25, value));
  layoutPreviewImage();
}

async function deleteItem(mode, fromImage = false) {
  if (!selectedPreview) return toast("请选择一个预览文件");
  const prompts = {grid: "确定要删除宫格文件吗？\n\n此操作不可撤销！", video: "确定要删除相关视频吗？\n\n此操作不可撤销！", both: "确定要删除宫格图及相关视频吗？\n\n此操作不可撤销！"};
  if (!window.confirm(prompts[mode])) return;
  try {
    await jsonRequest("/api/delete", {method: "POST", body: {id: selectedPreview, mode}});
    if (fromImage) ui.imageDialog.close();
    await refreshState();
    await loadPreviews();
  } catch (error) { toast(`删除失败：${error.message}`); }
}

async function initialize() {
  ["manageButton","dropPanel","dropButton","workArea","queueBody","startButton","logText","progressText","progress","browseOutput","outputPath","customDir","manageDialog","searchInput","searchButton","refreshButton","previewBody","previewSelected","deleteGrid","deleteBoth","imageDialog","imageStage","previewImage","zoomOut","zoomText","zoomIn","zoomFit","zoomActual","imageDeleteGrid","imageDeleteVideo","imageDeleteBoth","toast"].forEach(id => ui[id] = $(id));
  ui.dropButton.addEventListener("click", chooseVideos);
  ui.browseOutput.addEventListener("click", chooseOutput);
  ui.outputPath.addEventListener("focus", () => ui.customDir.checked = true);
  ui.startButton.addEventListener("click", async () => { await jsonRequest("/api/start", {method: "POST", body: {}}); refreshState(); });
  ui.manageButton.addEventListener("click", async () => { ui.manageDialog.showModal(); await loadPreviews(); });
  ui.searchButton.addEventListener("click", loadPreviews);
  ui.refreshButton.addEventListener("click", loadPreviews);
  ui.searchInput.addEventListener("keydown", event => { if (event.key === "Enter") { event.preventDefault(); loadPreviews(); } });
  ui.previewSelected.addEventListener("click", () => selectedPreview ? openImage(selectedPreview) : toast("请选择一个预览文件"));
  ui.deleteGrid.addEventListener("click", () => deleteItem("grid"));
  ui.deleteBoth.addEventListener("click", () => deleteItem("both"));
  ui.imageDeleteGrid.addEventListener("click", () => deleteItem("grid", true));
  ui.imageDeleteVideo.addEventListener("click", () => deleteItem("video", true));
  ui.imageDeleteBoth.addEventListener("click", () => deleteItem("both", true));
  ui.previewImage.addEventListener("load", () => { previewZoom = 1; layoutPreviewImage(); });
  ui.zoomOut.addEventListener("click", () => setPreviewZoom(previewZoom / 1.25));
  ui.zoomIn.addEventListener("click", () => setPreviewZoom(previewZoom * 1.25));
  ui.zoomFit.addEventListener("click", () => setPreviewZoom(1));
  ui.zoomActual.addEventListener("click", () => { layoutPreviewImage(); setPreviewZoom(1 / previewFitScale); });
  ui.imageStage.addEventListener("wheel", event => { if (!event.ctrlKey) return; event.preventDefault(); setPreviewZoom(previewZoom * (event.deltaY < 0 ? 1.15 : 1 / 1.15)); }, {passive: false});
  window.addEventListener("resize", layoutPreviewImage);
  document.addEventListener("dragover", event => { event.preventDefault(); ui.dropPanel.classList.add("dragging"); });
  document.addEventListener("dragleave", event => { if (!event.relatedTarget) ui.dropPanel.classList.remove("dragging"); });
  document.addEventListener("drop", event => {
    event.preventDefault();
    ui.dropPanel.classList.remove("dragging");
    if (window.__nativeDropReady) return;
    const paths = Array.from(event.dataTransfer.files || []).map(file => file.path).filter(Boolean);
    if (paths.length) addPaths(paths); else toast("无法取得拖入文件路径，请使用点击选择。");
  });
  const state = await jsonRequest("/api/state");
  renderState(state);
  document.documentElement.dataset.firstFrameReady = "true";
  window.dispatchEvent(new CustomEvent("FirstFrameReady", {detail: {sessionId: state.sessionId}}));
  await jsonRequest("/api/first-frame", {method: "POST", body: {sessionId: state.sessionId}});
}

window.addEventListener("DOMContentLoaded", () => initialize().catch(error => toast(`界面初始化失败：${error.message}`)));
