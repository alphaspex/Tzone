(() => {
"use strict";
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

function create({container, format}) {
  const A = window.LoopiterAnimation;
  const ai = document.createElement("div");
  ai.className = "ai pop";
  const icon = document.createElement("div");
  icon.className = "icon";
  icon.innerHTML = A.neuronSvg();
  ai.appendChild(icon);
  container.appendChild(ai);

  // The root animation completes before the first beam is allowed to leave.
  const rootReady = wait(2100);
  let queue = rootReady;
  let tipIndex = 0;
  let answerRow = null;
  let answerMark = null;
  let answerText = "";
  let finalText = null;
  let answerSettled = false;
  let closed = false;

  function paintAnswer() {
    if (!answerRow || !answerSettled) return;
    if (finalText !== null) answerRow.innerHTML = format(finalText);
    else answerRow.textContent = answerText;
    container.scrollTop = container.scrollHeight;
  }

  function fly(source, marker, big) {
    const ar = ai.getBoundingClientRect();
    const sr = source.getBoundingClientRect();
    const mr = marker.getBoundingClientRect();
    const sx = sr.left + sr.width / 2;
    const sy = sr.top + sr.height / 2;
    const dx = mr.left + mr.width / 2 - sx;
    const dy = mr.top + mr.height / 2 - sy;
    const beam = A.mkLight();
    beam.classList.add("fly");
    beam.style.left = (sx - ar.left) + "px";
    beam.style.top = (sy - ar.top) + "px";
    ai.appendChild(beam);
    source.style.visibility = "hidden";

    const animation = beam.animate(
      [
        { transform: "translate(0,0) scale(.55)" },
        { transform: "translate(" + dx + "px," + dy + "px) scale(" + (big ? 1.8 : 1) + ")" }
      ],
      { duration: 750, easing: "ease-in-out", fill: "forwards" }
    );

    return animation.finished.catch(() => {}).then(() => {
      beam.remove();
      marker.style.visibility = "visible";
      const settledLight = A.mkLight();
      settledLight.classList.add("arrive");
      if (big) settledLight.classList.add("big");
      marker.appendChild(settledLight);
      if (big) {
        const rect = marker.getBoundingClientRect();
        A.haki(rect.left + rect.width / 2, rect.top + rect.height / 2);
      }
    });
  }

  function enqueue(label, big) {
    const row = document.createElement("div");
    row.className = "srow";
    const marker = document.createElement("div");
    marker.className = "mk";
    marker.style.visibility = "hidden";
    const output = document.createElement("div");
    output.className = big ? "ans" : "think";
    row.append(marker, output);
    ai.appendChild(row);

    const tip = A.tips[tipIndex++ % A.tips.length];
    const source = A.mkLight();
    source.style.left = tip[0] + "px";
    source.style.top = tip[1] + "px";
    source.style.opacity = "0";
    icon.appendChild(source);

    queue = queue.then(async () => {
      source.style.opacity = "1";
      await wait(180);
      await fly(source, marker, big);
      if (big) {
        answerSettled = true;
        paintAnswer();
      } else {
        output.textContent = label;
      }
    });
    container.scrollTop = container.scrollHeight;
    return output;
  }

  function ensureAnswer() {
    if (!answerRow) answerRow = enqueue("", true);
    return answerRow;
  }

  function closeRoot() {
    if (closed) return;
    closed = true;
    icon.classList.add("gone");
  }

  return {
    stage(label) { enqueue(label || "Reasoning", false); },
    tool(label) { enqueue("Using " + (label || "tool"), false); },
    append(delta) {
      ensureAnswer();
      answerText += delta || "";
      paintAnswer();
    },
    finish(value) {
      ensureAnswer();
      if (value !== undefined && value !== null && value !== "") {
        finalText = value;
        answerText = value;
      }
      return queue.then(() => {
        paintAnswer();
        closeRoot();
      });
    },
    error(value) {
      ensureAnswer();
      finalText = "Error: " + (value || "Request failed.");
      answerText = finalText;
      return queue.then(() => {
        paintAnswer();
        closeRoot();
      });
    }
  };
}

window.LoopiterAnimationBridge = { create };
})();
