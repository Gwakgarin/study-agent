// Google Analytics 4. Loads only in a production build that has VITE_GA_ID set,
// so local dev and tests send nothing. Page views are sent by hand because the
// app changes screens without reloading.
const GA_ID = import.meta.env.PROD ? import.meta.env.VITE_GA_ID : "";

let started = false;

export function startAnalytics() {
  if (!GA_ID || started) return;
  started = true;
  const script = document.createElement("script");
  script.async = true;
  script.src = `https://www.googletagmanager.com/gtag/js?id=${GA_ID}`;
  document.head.appendChild(script);
  window.dataLayer = window.dataLayer || [];
  window.gtag = function gtag() {
    // gtag expects the arguments object itself, not an array copy.
    window.dataLayer.push(arguments);
  };
  window.gtag("js", new Date());
  window.gtag("config", GA_ID, { send_page_view: false });
}

export function track(name: string, params: Record<string, unknown> = {}) {
  if (!started) return;
  window.gtag("event", name, params);
}

// Subject ids differ per user, so every subject screen is reported as one page.
export function trackPage(pathname: string) {
  const path = pathname.startsWith("/app/") ? "/app/subject" : pathname;
  track("page_view", { page_path: path, page_location: window.location.origin + path, page_title: document.title });
}

// Passes the value through, so a call can be tracked without changing what it returns.
export function tap(name: string, params?: Record<string, unknown>) {
  return <T>(value: T): T => {
    track(name, params);
    return value;
  };
}
