// Единая очередь загрузки миниатюр кадров: не забивает HTTP/1.1 и пул ffmpeg, отменяет ушедшие за экран запросы.

import { onCleanup } from "./util.js";

const MAX_CONCURRENT = 3;
const MAX_CACHE = 240;

const _cache = new Map();       // url -> objectUrl
const _queue = [];              // [{ img, url }]
const _inflight = new Map();    // img -> AbortController
let _active = 0;

function touchCache(url, objUrl) {
  if (_cache.has(url)) {
    const old = _cache.get(url);
    _cache.delete(url);
    _cache.set(url, old);
    return old;
  }
  _cache.set(url, objUrl);
  while (_cache.size > MAX_CACHE) {
    const oldestKey = _cache.keys().next().value;
    const oldestUrl = _cache.get(oldestKey);
    _cache.delete(oldestKey);
    try { URL.revokeObjectURL(oldestUrl); } catch { /* ignore */ }
  }
  return objUrl;
}

const _io = typeof IntersectionObserver === "function"
  ? new IntersectionObserver((entries) => {
      for (const rec of entries) {
        const img = rec.target;
        if (rec.isIntersecting) {
          enqueue(img);
        } else {
          abortImg(img);
        }
      }
    }, { rootMargin: "220px 0px" })
  : null;

function enqueue(img) {
  const url = img.dataset.thumbUrl;
  if (!url || !img.isConnected) return;
  const cached = _cache.get(url);
  if (cached) {
    if (img.src !== cached) img.src = cached;
    _io?.unobserve(img);
    return;
  }
  if (_inflight.has(img) || _queue.some((x) => x.img === img)) return;
  _queue.push({ img, url });
  pump();
}

function abortImg(img) {
  const idx = _queue.findIndex((x) => x.img === img);
  if (idx >= 0) _queue.splice(idx, 1);
  const ac = _inflight.get(img);
  if (ac) {
    ac.abort();
    _inflight.delete(img);
  }
}

async function pump() {
  while (_active < MAX_CONCURRENT && _queue.length) {
    const job = _queue.shift();
    if (!job.img.isConnected) continue;
    const cached = _cache.get(job.url);
    if (cached) {
      job.img.src = cached;
      _io?.unobserve(job.img);
      continue;
    }
    _active++;
    const ac = new AbortController();
    _inflight.set(job.img, ac);
    fetch(job.url, { signal: ac.signal, priority: "low" })
      .then((res) => (res.ok ? res.blob() : null))
      .then((blob) => {
        if (!blob || ac.signal.aborted || !job.img.isConnected) return;
        const objUrl = touchCache(job.url, URL.createObjectURL(blob));
        job.img.src = objUrl;
        _io?.unobserve(job.img);
      })
      .catch(() => { /* AbortError или сеть */ })
      .finally(() => {
        if (_inflight.get(job.img) === ac) _inflight.delete(job.img);
        _active--;
        pump();
      });
  }
}

export function observeThumb(img, url) {
  if (!url) return;
  img.dataset.thumbUrl = url;
  const cached = _cache.get(url);
  if (cached) {
    img.src = cached;
    return;
  }
  if (_io) {
    _io.observe(img);
  } else {
    enqueue(img);
  }
  onCleanup(img, () => {
    _io?.unobserve(img);
    abortImg(img);
  });
}
