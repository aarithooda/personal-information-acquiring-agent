// A server-sent-events parser with no DOM and no network, so Node can test it (tests/test_discuss_web.py).
// The server streams `event: name` / `data: json` blocks separated by a blank line (docs/discussions/SPEC.md, 7).
// Chunks from a network stream can end anywhere, even between the two characters of a line break, so the parser
// keeps what it has not finished and completes it when more arrives.

export function createSseParser(onEvent) {
  let buffer = "";
  let eventName = "";
  let dataLines = [];

  const dispatch = () => {
    if (dataLines.length || eventName) {
      onEvent({ event: eventName || "message", data: dataLines.join("\n") });
    }
    eventName = "";
    dataLines = [];
  };

  const line = (text) => {
    if (text === "") return dispatch();
    if (text.startsWith(":")) return undefined;  // a comment: the server's keep-alive
    const colon = text.indexOf(":");
    const field = colon === -1 ? text : text.slice(0, colon);
    let value = colon === -1 ? "" : text.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") eventName = value;
    else if (field === "data") dataLines.push(value);
    return undefined;
  };

  return {
    push(chunk) {
      buffer += chunk;
      // Lines end in \n, \r\n or a lone \r. A trailing \r might be half of \r\n, so it waits for the next chunk.
      let start = 0;
      for (let index = 0; index < buffer.length; index += 1) {
        const char = buffer[index];
        if (char === "\n") {
          line(buffer.slice(start, index));
          start = index + 1;
        } else if (char === "\r") {
          if (index === buffer.length - 1) break;
          line(buffer.slice(start, index));
          start = buffer[index + 1] === "\n" ? index + 2 : index + 1;
          index = start - 1;
        }
      }
      buffer = buffer.slice(start);
    },
    // The stream ended: a final event without its blank line is still delivered.
    end() {
      if (buffer) line(buffer.replace(/\r$/, ""));
      buffer = "";
      dispatch();
    },
  };
}

// The JSON in an event's data, or null if it is not JSON (a malformed event is ignored, never thrown).
export function eventData(event) {
  try {
    return JSON.parse(event.data);
  } catch {
    return null;
  }
}
