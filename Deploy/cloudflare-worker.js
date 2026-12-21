// Serves the CommentVibe frontend (hosted on Cloudflare Pages) at nikhilsharma.space/commentvibe/
//
// Deploy: Cloudflare dashboard -> Workers & Pages -> Create -> Worker, paste this file,
// then add the route  nikhilsharma.space/commentvibe*  to the worker.
// Set PAGES_ORIGIN to the *.pages.dev address Cloudflare gave the Pages project.

const PAGES_ORIGIN = "https://commentvibe.pages.dev";
const PREFIX = "/commentvibe";

export default {
  async fetch(request) {
    const url = new URL(request.url);

    if (url.pathname === PREFIX) {
      url.pathname = `${PREFIX}/`;
      return Response.redirect(url.toString(), 301);
    }
    // The route pattern also matches paths like /commentvibeXYZ; those aren't ours.
    if (!url.pathname.startsWith(`${PREFIX}/`)) {
      return new Response("Not found", { status: 404 });
    }

    const target = new URL(PAGES_ORIGIN);
    target.pathname = url.pathname.slice(PREFIX.length);
    target.search = url.search;

    const response = await fetch(new Request(target, request), { redirect: "manual" });

    // Keep any redirect from Pages inside /commentvibe on this domain.
    const location = response.headers.get("Location");
    if (location) {
      let rewritten = location;
      if (location.startsWith(PAGES_ORIGIN)) rewritten = location.slice(PAGES_ORIGIN.length) || "/";
      if (rewritten.startsWith("/")) {
        const headers = new Headers(response.headers);
        headers.set("Location", `${PREFIX}${rewritten}`);
        return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
      }
    }
    return response;
  },
};
