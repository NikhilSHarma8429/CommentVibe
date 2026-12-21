// Runs only when no built file matches the request (static files are served before this).
// Handles the bare /commentvibe address and React Router pages such as /commentvibe/analyze.
const PREFIX = "/commentvibe";

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (url.pathname === PREFIX) {
      url.pathname = `${PREFIX}/`;
      return Response.redirect(url.toString(), 301);
    }

    // Not this app (the route also matches e.g. /commentvibeXYZ), or a missing file such as a stale asset
    const lastSegment = url.pathname.split("/").pop();
    if (!url.pathname.startsWith(`${PREFIX}/`) || lastSegment.includes(".")) {
      return new Response("Not found", { status: 404 });
    }

    // A page of the single-page app: serve index.html and let React Router pick the page
    return env.ASSETS.fetch(new Request(new URL(`${PREFIX}/`, url), request));
  },
};
