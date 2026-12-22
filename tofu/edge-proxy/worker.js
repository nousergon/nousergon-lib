// Sends each request to the origin set for its public host. Hosts come from the ORIGINS binding.
export default {
  async fetch(request, { ORIGINS }) {
    const url = new URL(request.url);
    const publicHost = url.hostname;
    if (!Object.hasOwn(ORIGINS, publicHost)) return new Response("No origin for this host\n", { status: 404 });
    // main.tf sends this header to prove that a route reaches this Worker. The origin is not called.
    if (request.headers.has("X-Edge-Probe")) return new Response(null, { status: 204, headers: { "X-Edge-Probe": "ok" } });
    url.hostname = ORIGINS[publicHost];
    // fetch() takes Host from the URL, so the origin learns the public host from this header.
    // Next.js refuses a Server Action whose Origin header does not match it.
    const forwarded = new Request(url, request);
    forwarded.headers.set("X-Forwarded-Host", publicHost);
    return fetch(forwarded);
  },
};
