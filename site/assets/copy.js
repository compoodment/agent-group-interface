// Copy on the site's terminal panes: the commands only (the prompt is drawn by CSS, which innerText leaves out).
// Without JavaScript the panes stay plain text to select.
for (const pane of document.querySelectorAll(".term")) {
  const bar = pane.querySelector(".bar");
  const code = pane.querySelector("pre code");
  if (!bar || !code || !code.querySelector(".cmd") || !navigator.clipboard) continue;   // commands only
  const button = document.createElement("button");
  button.type = "button";
  button.className = "copy";
  button.textContent = "Copy";
  button.addEventListener("click", () => {
    navigator.clipboard.writeText(code.innerText.replace(/\n+$/, "")).then(
      () => { button.textContent = "Copied"; },
      () => { button.textContent = "Select it instead"; });
    setTimeout(() => { button.textContent = "Copy"; }, 2000);
  });
  bar.append(button);
}
