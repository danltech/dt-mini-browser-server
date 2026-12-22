# Changelog

## 1.0-beta-r4
- Security: all browser traffic goes through a local filtering proxy, so redirects, WebSockets and DNS rebinding can no longer reach internal addresses
- Security: no access log (query strings contained typed text), constant-time token check
- New `MINI_DEBUG` (default off): URLs, setup string, debug files and screenshots only when enabled
- Downloads: direct download links work, retry is possible, files are removed with the session
- Fixed duplicate sessions on parallel requests and wrong "external link" detection
- DNS cache entries expire after 60 seconds

## 1.0-beta-r3
- Missing icons fixed: transparent images/sprites are sent as PNG; SVG images, inline SVG, icon fonts and CSS mask icons are now rendered
- Cookie blocking added
- Google pages fixed (separate, consistent user agent)
- Overlays, cookie banners and dialogs are drawn on top; covered links can no longer be tapped by mistake
- Taps on links inside overlays are real clicks, so buttons like "No thanks" work
- Animations are finished and clipped overlays expanded before the page is read
- "No thanks" popups are closed automatically (`MINI_AUTOCLOSE`, `MINI_AUTOCLOSE_HOSTS`, default: willhaben.at)
- Docker images for the `dev` branch (tags `dev`, `dev-<sha>`)
- Docs: Docker is the only supported installation method

## 1.0-beta
- Docker image (amd64/arm64) and hardened `docker-compose.yml` (non-root, dropped capabilities, resource limits)
- Token authentication and optional HTTPS with self-signed certificate
- Auto-generated setup QR code and `setup.txt` for the app
- Server messages translated: en, de, es, fr, it, tr, ru, ja, zh
- Safe defaults: internal-network protection on, no personal addresses in the sample config
- README rewritten
