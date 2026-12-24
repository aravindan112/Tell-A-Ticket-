"use strict";
// Opened with the Dashboard button in Telegram: the address holds who it is, signed by Telegram. The server checks it.
(async () => {
  const given = new URLSearchParams(location.hash.slice(1)), proof = given.get("tgWebAppData"), ticket = /^\d+$/.exec(given.get("tgWebAppStartParam") || "")?.[0];
  const say = (text) => (document.querySelector("p").textContent = text);
  if (!proof) return say("Tap Dashboard in your chat with the bot, or send it /dashboard for a link.");
  try {
    const answer = await fetch("/telegram", { method: "POST", headers: { "content-type": "application/json", "x-board": "1" }, body: JSON.stringify({ proof }) });
    if (answer.ok) return location.replace(ticket ? `/?ticket=${ticket}` : "/");
    say((await answer.json()).detail);
  } catch {
    say("Can't reach the dashboard right now. Close this and try again in a moment.");
  }
})();
