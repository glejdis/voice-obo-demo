# Vendored third-party code

`msal-browser.min.js` is `lib/msal-browser.min.js` from the npm package **@azure/msal-browser 4.30.0** (Microsoft
Authentication Library for JavaScript, MIT license: see `MSAL-LICENSE.txt`). It is served from this site rather than a
CDN so the page loads no third-party scripts (the Content-Security-Policy only allows the site's own scripts).

Update: `npm pack @azure/msal-browser@<version>`, unpack, copy `package/lib/msal-browser.min.js` and `package/LICENSE`
here, and update this note. Version 4 is the long-term-support line and works with a plain static page; version 5 needs
a separate "redirect bridge" page.
