// Sends each request to the origin set for its public host. main.tf sets every binding.
export default {
  async fetch(request, { ORIGINS, PROBE_HEADER, PROBE_PREFIX }) {
    const url = new URL(request.url);
    const publicHost = url.hostname;
    if (!Object.hasOwn(ORIGINS, publicHost)) return new Response("No origin for this host\n", { status: 404 });
    // Proves that this address reaches this Worker, whether or not the app behind it is up.
    if (request.headers.has(PROBE_HEADER)) return new Response(null, { status: 204, headers: { [PROBE_HEADER]: `${PROBE_PREFIX}${publicHost}${url.pathname}` } });
    url.hostname = ORIGINS[publicHost];
    // fetch() takes Host from the URL, so the origin learns the public host from this header.
    // Next.js refuses a Server Action whose Origin header does not match it.
    const forwarded = new Request(url, request);
    forwarded.headers.set("X-Forwarded-Host", publicHost);
    return fetch(forwarded);
  },
};
