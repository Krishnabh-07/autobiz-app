const CACHE_NAME = "autobiz-v2";
const STATIC_ASSETS = [
    "/",
    "/dashboard.html",
    "/explore.html",
    "/customer_portal.html",
    "/manifest.json"
];

const BYPASS_PREFIXES = [
    "/auth/",
    "/gyms/",
    "/members",
    "/leads",
    "/payments",
    "/invoices",
    "/billing/",
    "/ai/",
    "/whatsapp/",
    "/superadmin/",
    "/businesses/",
    "/public/",
    "/locations/"
];

self.addEventListener("install", (event) => {
    event.waitUntil(
        caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS))
    );
    self.skipWaiting();
});

self.addEventListener("fetch", (event) => {
    if (event.request.method !== "GET") return;
    const url = new URL(event.request.url);
    if (url.origin !== self.location.origin) return;
    if (BYPASS_PREFIXES.some((prefix) => url.pathname.startsWith(prefix))) return;

    event.respondWith(
        caches.match(event.request).then((response) => {
            if (response) return response;
            return fetch(event.request);
        })
    );
});

self.addEventListener("activate", (event) => {
    event.waitUntil(
        caches.keys().then((keys) =>
            Promise.all(
                keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key))
            )
        )
    );
    self.clients.claim();
});
