# Tessera web app

`web/` adapts the desktop renderer to a browser: the sign-in page, the bridge to the control plane, and
the phone and tablet layout. The web server serves a fixed list of these files. For setup and use, see
the [web interface guide](../docs/web-interface.md).

## Connection feedback

- When the device loses its network, the page says so at once. This is a hint from the browser: it does
  not change the connection state or the automatic checks.
- When the control plane cannot be reached, the page keeps what it was showing, says by what time it was
  loaded, and checks again automatically. **Retry now** checks immediately.
- After an outage, "Back online." appears for a few seconds.

## If the page fails

An unexpected error shows a short message with **Reload page** and **Dismiss**. The message never includes
the error's own text. Records on the control plane are not affected. The page keeps no offline copy, so
reloading fetches the records again and loses only form text that was not sent.

## Keyboard, screen reader and touch

- Connection changes, failed sign-outs and page errors are announced. The age of the page is not, because
  the outage itself already is.
- Keyboard focus moves to the workspace when **Reconnect**, **Retry now** or **Dismiss** disappears.
- Buttons and form fields are at least 44 pixels high on touch screens of any width.
- Animations stop when the system asks for reduced motion.

## Checks

Run these from `web/`:

```sh
npm test
npm run check
```
