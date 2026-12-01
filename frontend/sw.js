// AttendTrax Service Worker
const CACHE_NAME = 'attendtrax-v2';
const STATIC_ASSETS = [
  '/style.css',
  '/api.js',
  '/manifest.json'
];

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS))
  );
  self.skipWaiting();
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys.map((key) => {
          if (key !== CACHE_NAME) return caches.delete(key);
        })
      )
    )
  );
  self.clients.claim();
});

self.addEventListener('fetch', (e) => {
  if (e.request.method !== 'GET') return;
  if (
    e.request.mode === 'navigate' ||
    e.request.url.endsWith('.html') ||
    e.request.url.includes('/api/') ||
    e.request.url.includes('/auth/') ||
    e.request.url.includes('onrender.com')
  ) {
    return;
  }

  e.respondWith(
    fetch(e.request).catch(() => caches.match(e.request))
  );
});
