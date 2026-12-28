const endpoints = new Map([
  ["/v1/forecast", "https://api.open-meteo.com/v1/forecast"],
  ["/v1/archive", "https://archive-api.open-meteo.com/v1/archive"],
]);

function authorized(request, token) {
  const encoder = new TextEncoder();
  const actual = encoder.encode(request.headers.get("Authorization") || "");
  const expected = encoder.encode("Bearer " + token);
  return actual.length === expected.length && crypto.subtle.timingSafeEqual(actual, expected);
}

export default {
  async fetch(request, env) {
    if (!env.WEATHER_PROXY_TOKEN) {
      return new Response("Worker secret missing", { status: 503 });
    }
    if (!authorized(request, env.WEATHER_PROXY_TOKEN)) {
      return new Response("Unauthorized", { status: 401 });
    }
    if (request.method !== "GET") {
      return new Response("Method not allowed", { status: 405, headers: { Allow: "GET" } });
    }
    const url = new URL(request.url);
    const endpoint = endpoints.get(url.pathname);
    if (!endpoint) {
      return new Response("Not found", { status: 404 });
    }

    // 新建请求，仅将天气参数发给上游。原样返回响应流和限流头。
    try {
      const response = await fetch(endpoint + url.search, {
        headers: { "User-Agent": "update-strava-weather/1.0" },
        redirect: "manual",
      });
      if (response.status >= 300 && response.status < 400) {
        return new Response("Unexpected upstream redirect", { status: 502 });
      }
      return response;
    } catch {
      return new Response("Weather upstream unavailable", { status: 502 });
    }
  },
};
