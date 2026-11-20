# Third-party files shipped with the web app

PIA's web app loads nothing from other sites. These files are vendored here unmodified and remain under their
own licences.

| File | What it is | Version | Licence |
|---|---|---|---|
| `vendor/preact-htm.js` | htm with Preact and its hooks, as one ES module (`htm/preact/standalone.module.js`) | htm 3.1.1 | htm: Apache-2.0 (`vendor/LICENSE-htm.txt`). Preact, bundled inside it: MIT (below) |
| `fonts/source-serif-4-latin-opsz-*.woff2` | Source Serif 4, variable weight and optical size, Latin subset, upright and italic (from `@fontsource-variable/source-serif-4`) | 5.3.1 | SIL Open Font License 1.1 (`fonts/LICENSE-Source-Serif-4.txt`) |
| `fonts/instrument-sans-latin-wdth-normal.woff2` | Instrument Sans, variable weight and width, Latin subset (from `@fontsource-variable/instrument-sans`) | 5.3.0 | SIL Open Font License 1.1 (`fonts/LICENSE-Instrument-Sans.txt`) |
| `vendor/katex/katex.min.js` | KaTeX, the maths typesetter, as its UMD build (loaded with a script tag; used only for MathML output, so no KaTeX stylesheet or fonts are shipped). Byte-identical to `dist/katex.min.js` in the npm package `katex-0.16.47.tgz` (sha1 0a13a42c2deb4f74e61f162d440b9165a548030f, sha512 verified against the npm registry) | 0.16.47 | MIT (`vendor/katex/LICENSE.txt`) |

## Preact (MIT)

The MIT License (MIT)

Copyright (c) 2015-present Jason Miller

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and
to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of
the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO
THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF
CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS
IN THE SOFTWARE.
