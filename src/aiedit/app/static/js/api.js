// Клиент к локальному API VOLUMED. Все ошибки становятся ApiError с понятным русским текстом.

const token = document.querySelector('meta[name="volumed-token"]')?.content || "";

export class ApiError extends Error {
  constructor(message, status = 0) { super(message); this.status = status; }
}

export async function api(path, { method = "GET", body, signal } = {}) {
  let res;
  try {
    res = await fetch(path, {
      method, signal,
      headers: { ...(body !== undefined ? { "Content-Type": "application/json" } : {}), ...(method !== "GET" ? { "X-Volumed-Token": token } : {}) },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (e) {
    if (e.name === "AbortError") throw e;
    throw new ApiError("Нет связи с VOLUMED: приложение закрыто или перезапускается. Откройте его заново.");
  }
  let data = null;
  const text = await res.text();
  try { data = text ? JSON.parse(text) : null; } catch { /* не JSON */ }
  if (!res.ok) {
    const msg = data?.error || (Array.isArray(data?.detail) ? "Запрос составлен неверно: " + data.detail.map((d) => d.msg).join("; ") : null) || `Ошибка сервера (${res.status}).`;
    throw new ApiError(msg, res.status);
  }
  return data;
}

export const get = (p) => api(p);
export const post = (p, body = {}) => api(p, { method: "POST", body });
export const put = (p, body) => api(p, { method: "PUT", body });
export const patch = (p, body) => api(p, { method: "PATCH", body });
export const del = (p) => api(p, { method: "DELETE" });
