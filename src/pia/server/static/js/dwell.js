// Reader time, for learning evidence only (SPEC 5.8). Pure logic, no DOM: the reader gives it a clock and says when text is on screen and
// when the tab is visible; time while either is false is not counted. The server decides what to do with the number (at least 45 seconds,
// one `read` a day per item); this only measures and sends once. It never marks anything read: PIA's own read state is a different thing.

export const MIN_SECONDS = 45;

export function createDwell({ now, send, minSeconds = MIN_SECONDS }) {
  let total = 0;        // milliseconds counted so far
  let since = null;     // when the clock last started, or null while stopped
  let readable = false; // text (brief, source text or page text) is showing
  let visible = true;   // the tab is visible
  let sent = false;     // one report per opening of an item

  const settle = () => {
    if (since !== null) { total += Math.max(0, now() - since); since = null; }
  };
  const update = () => {
    if (readable && visible && !sent) { if (since === null) since = now(); } else settle();
  };
  const seconds = () => (total + (since !== null ? Math.max(0, now() - since) : 0)) / 1000;

  return {
    setReadable(value) { settle(); readable = Boolean(value); update(); },
    setVisible(value) { settle(); visible = Boolean(value); update(); },
    seconds,
    // Report the time counted so far when it reaches the minimum (once). Under the minimum nothing is sent and counting carries on.
    flush() {
      settle();
      const whole = Math.floor(total / 1000);
      let reported = false;
      if (!sent && whole >= minSeconds) { sent = true; reported = true; send(whole); }
      update();
      return reported;
    },
    stop() { settle(); sent = true; },
  };
}
