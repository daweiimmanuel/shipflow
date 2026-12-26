// The page works without this file: links jump to the quote and forms submit normally.

// Pointing at a value, or moving the keyboard focus to it, marks its quote in the source.
const light = (link, on) => {
  for (const mark of document.querySelectorAll("mark")) {
    if (mark.dataset.ev.split(" ").includes(link.dataset.ev)) mark.classList.toggle("active", on);
  }
};
for (const link of document.querySelectorAll("a.quote")) {
  for (const name of ["focus", "pointerenter"]) link.addEventListener(name, () => light(link, true));
  for (const name of ["blur", "pointerleave"]) link.addEventListener(name, () => light(link, false));
}

// Opening "Reject…" puts the cursor in the reason field.
for (const box of document.querySelectorAll(".reject")) {
  box.addEventListener("toggle", () => box.open && box.querySelector("textarea").focus());
}

// One click is one decision.
for (const form of document.querySelectorAll("form")) {
  form.addEventListener("submit", () => {
    for (const button of document.querySelectorAll("form button")) button.disabled = true;
  });
}
addEventListener("pageshow", (event) => event.persisted && location.reload());
