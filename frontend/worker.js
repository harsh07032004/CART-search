// Cloudflare Worker: serves the built frontend and forwards API calls to the AWS server.
// The browser talks HTTPS to this Worker; the Worker talks plain HTTP to API_ORIGIN
// (the server's public DNS name; Workers cannot fetch a bare IP address).
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    // /products is both a page of the app and an API path: page loads get the app.
    const isPageLoad =
      request.method === "GET" &&
      (request.headers.get("sec-fetch-mode") === "navigate" ||
        (request.headers.get("accept") || "").includes("text/html"));
    if (isPageLoad) return env.ASSETS.fetch(request);

    const target = new URL(url.pathname + url.search, env.API_ORIGIN);
    const upstream = new Request(target, request);
    upstream.headers.delete("cf-connecting-ip");
    return fetch(upstream);
  },
};
