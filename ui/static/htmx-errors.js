// htmx does not swap 4xx/5xx responses, so a failed request (for example the 503 returned when a
// job could not be queued) would leave the page looking as if nothing happened. Say so instead.
document.addEventListener("htmx:responseError", function (event) {
  var xhr = event.detail.xhr;
  var message = "";
  try {
    message = JSON.parse(xhr.responseText).detail || "";
  } catch (ignored) { /* not JSON */ }
  alert(message || "Request failed (" + xhr.status + ")");
});

// A request that never reached the server at all — uvicorn restarting (routine here, since the
// Celery workers have to be restarted for code changes anyway), a dropped connection, DNS. Without
// these, clicking Save changes, Approve or Publish did nothing whatsoever: no alert, no change in
// the page, no way to tell "saved" from "the request never left the browser".
document.addEventListener("htmx:sendError", function () {
  alert("Could not reach the server — the change was not saved. Is the app still running?");
});
document.addEventListener("htmx:timeout", function () {
  alert("The server did not answer in time — the change may not have been saved. Reload the page to check.");
});
