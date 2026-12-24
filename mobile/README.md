# Tessera mobile

A native client for a Tessera control plane, built with Expo and React Native for iOS and Android.
It holds no research authority of its own: every decision is made, checked and recorded by the
control plane.

```sh
npm ci
npm start          # open the QR code in Expo Go
npm run verify     # typecheck and tests
```

Setup, EAS builds, remote connections, the security model, feature parity and the manual device
checklist are in [docs/mobile-app.md](../docs/mobile-app.md). If something fails, start with its
[Troubleshooting](../docs/mobile-app.md#troubleshooting) section.
