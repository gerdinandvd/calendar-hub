document.addEventListener("htmx:afterSettle", function () {
  var node =
    document.getElementById("form-error") ||
    document.getElementById("form-notice");
  if (node) {
    node.focus();
  }
});

document.addEventListener("click", function (event) {
  var target = event.target;
  if (!(target instanceof Element)) {
    return;
  }
  var opener = target.closest("[data-dialog-open]");
  if (opener) {
    var dialog = document.getElementById(
      opener.getAttribute("data-dialog-open") || ""
    );
    if (dialog && typeof dialog.showModal === "function") {
      dialog.showModal();
    }
    return;
  }
  var closer = target.closest("[data-dialog-close]");
  if (closer) {
    var parent = closer.closest("dialog");
    if (parent && typeof parent.close === "function") {
      parent.close();
    }
  }
});
