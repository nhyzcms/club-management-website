const here = new URL(window.location.href);
const landingPaths = ["/old-browser/", "/static/legacy/old-browser.html"];
const destination = new URL(here.href);
destination.protocol = "https:";
destination.port = "";
if (landingPaths.includes(here.pathname)) {
    destination.pathname = "/";
}
// Optional chaining also gates automatic entry on a feature used by the main site.
document.getElementById("full-site")?.setAttribute("href", destination.href);

if (here.protocol === "http:") {
    const probe = new Image();
    const timeout = window.setTimeout(() => {
        probe.onload = null;
    }, 3000);
    probe.onload = () => {
        window.clearTimeout(timeout);
        window.location.replace(destination.href);
    };
    probe.onerror = () => window.clearTimeout(timeout);
    probe.src = new URL(`/static/legacy/blank.gif?probe=${Date.now()}`, destination.origin).href;
}
