// Voice input for the AI bar: tap the mic, talk, and your words appear in the
// box (check them, then send). Uses the speech-to-text built into the browser:
// Edge's in the desktop app, Safari's on iPhone. Where that isn't available,
// the button points you to the keyboard's own dictation instead.
import { icon } from "./icons.js";
import { toast } from "./ui.js";

const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
const IOS = /iP(hone|ad|od)/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
const WINDOWS = /Windows/.test(navigator.userAgent);

function keyboardDictation(input, why = "") {
  input.focus();
  const how = IOS ? "tap the 🎤 on your keyboard and talk"
    : WINDOWS ? "press Windows + H and talk" : "use your keyboard's dictation";
  toast(`${why ? `${why} ` : ""}To speak instead, ${how}.`, 6000);
}

export function setupVoice(button, input, form) {
  button.innerHTML = icon("mic");
  let rec = null;

  const stopUI = () => {
    form.classList.remove("listening");
    button.setAttribute("aria-pressed", "false");
    button.title = "Speak instead of typing";
    rec = null;
  };

  button.addEventListener("click", () => {
    if (rec) { rec.stop(); return; } // tap again to finish
    if (!SR) return keyboardDictation(input);

    const base = input.value.trim();
    let started = false, heard = false, failed = false;
    rec = new SR();
    rec.lang = navigator.language || "en-US";
    rec.interimResults = true;
    rec.continuous = false; // one sentence or request at a time; stops when you pause
    rec.maxAlternatives = 1;

    rec.onstart = () => {
      started = true;
      form.classList.add("listening");
      button.setAttribute("aria-pressed", "true");
      button.title = "Listening… tap to stop";
      input.placeholder = "Listening… say what happened or what to add";
    };
    rec.onresult = (e) => {
      heard = true;
      const said = Array.from(e.results, (r) => r[0].transcript).join("").trim();
      input.value = [base, said].filter(Boolean).join(" ");
    };
    rec.onerror = (e) => {
      failed = true;
      if (e.error === "aborted") return;
      if (e.error === "no-speech") toast("Didn't hear anything. Tap the mic and try again.");
      else if (e.error === "not-allowed") {
        toast(IOS ? "Microphone access is off for this app. Allow it in Settings → Safari → Microphone (or tap “Allow” when asked)."
          : "Microphone access is blocked. Click the lock/mic icon in the address area (or the window's site settings) and allow the microphone.", 8000);
      } else if (e.error === "service-not-allowed" || e.error === "language-not-supported") {
        keyboardDictation(input, IOS ? "Speech recognition isn't available here (it needs Siri & Dictation turned on)." : "Speech recognition isn't available here.");
      } else if (e.error === "network") toast("Couldn't reach the speech service. Voice input needs an internet connection.");
      else if (e.error === "audio-capture") toast("No microphone found.");
      else toast(`Voice input stopped (${e.error}).`);
    };
    rec.onend = () => {
      stopUI();
      input.placeholder = "Tell the AI what happened, or what to add…";
      if (heard) {
        input.focus();
        input.setSelectionRange(input.value.length, input.value.length);
      } else if (!failed && started) toast("Didn't catch that. Tap the mic and try again.");
    };

    try {
      rec.start();
    } catch (err) {
      stopUI();
      return keyboardDictation(input, "Voice input couldn't start here.");
    }
    // Some phones accept start() but never begin listening (e.g. the iPhone Home Screen app on some versions).
    setTimeout(() => {
      if (rec && !started && !failed) {
        try { rec.abort(); } catch (e) { /* already stopped */ }
        stopUI();
        keyboardDictation(input, "Voice input didn't start on this device.");
      }
    }, 4000);
  });

  // Ctrl+Shift+Space (desktop): start or stop talking from anywhere.
  document.addEventListener("keydown", (e) => {
    if (e.ctrlKey && e.shiftKey && e.code === "Space" && !document.querySelector("dialog[open]")) {
      e.preventDefault();
      button.click();
    }
  });
}
