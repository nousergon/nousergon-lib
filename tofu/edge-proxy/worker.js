// Sends each request to the origin set for its public host. main.tf sets both bindings.
export default {
  async fetch(request, { ORIGINS, PROBE }) {
    const url = new URL(request.url);
    const publicHost = url.hostname;
    if (!Object.hasOwn(ORIGINS, publicHost)) return new Response("No origin for this host\n", { status: 404 });
    url.hostname = ORIGINS[publicHost];
    // A URL silently keeps its old host when the new one is not valid, which would send the request back here.
    if (url.hostname !== ORIGINS[publicHost]) return new Response("The origin is not a valid host\n", { status: 500 });
    // Proves that a route reaches this Worker, whether or not the app behind it is up.
    if (request.headers.get(PROBE.header) === PROBE.value) return new Response(null, { status: 204, headers: { [PROBE.header]: PROBE.value } });
    // fetch() takes Host from the URL, so the origin learns the public host from this header.
    // Next.js refuses a Server Action whose Origin header does not match it.
    const forwarded = new Request(url, request);
    forwarded.headers.set("X-Forwarded-Host", publicHost);
    return fetch(forwarded);
  },
};
