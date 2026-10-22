# xterm.js

The Terminal tab draws the shell with [xterm.js](https://github.com/xtermjs/xterm.js) (MIT).
These files are unmodified copies from the npm packages. They live in `static/` so the page
loads them from its own server, with no CDN and no npm, under `script-src 'self'`.
`static/term.js` loads them only when the Terminal tab is first opened.

| File in `static/` | From | Package checksum (npm `dist.integrity`) |
|---|---|---|
| `xterm.js`, `xterm.css` | `@xterm/xterm` 6.0.0: `lib/xterm.js`, `css/xterm.css` | `sha512-TQwDdQGtwwDt+2cgKDLn0IRaSxYu1tSUjgKarSDkUM0ZNiSRXFpjxEsvc/Zgc5kq5omJ+V0a8/kIM2WD3sMOYg==` |
| `xterm-addon-fit.js` | `@xterm/addon-fit` 0.11.0: `lib/addon-fit.js` | `sha512-jYcgT6xtVYhnhgxh3QgYDnnNMYTcf8ElbxxFzX0IZo+vabQqSPAjC3c1wJrKB5E19VwQei89QCiZZP86DCPF7g==` |

SHA-256 of the copied files:

```
14903579ff54664cd72f8e8699e6961a6272c21863ec1c3b118cdc8af5d4a972  static/xterm.js
854a7c0fb70e8b1a083c16797ab827299fb18744f5ad34f227b48337e33293c6  static/xterm.css
ba3ea256ce0620a0992a197d6c9baea64823fc93d8da07a9e366ca9943c18527  static/xterm-addon-fit.js
```

To update: download the two tarballs from `https://registry.npmjs.org/`, check them against
the registry's `dist.integrity`, copy the same three files, and update this table and the
checksums. Licenses: `LICENSE-xterm`, `LICENSE-addon-fit`.
