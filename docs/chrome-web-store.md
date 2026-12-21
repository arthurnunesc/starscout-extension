# Chrome Web Store Listing

This document tracks the published Chrome Web Store listing content and values.

Published listing:
https://chromewebstore.google.com/detail/starscout-see-suspected-n/ddnenpmampfmhlndeebggeoaehjmdmnb

## Extension Name

StarScout - See Suspected Non-Legit Stars on GitHub repos

## Short Description (max 132 characters)

Shows suspected non-legit stars on public GitHub repositories.

## Full Description

StarScout - See Suspected Non-Legit Stars on GitHub repos adds a neutral badge near GitHub's native star count on
public repository pages. When a repository has been analyzed by the StarScout
dataset, the badge shows the estimated percentage of suspected non-legit stars.
Clicking, focusing, or hovering the badge opens a
popover with aggregate metrics, including current GitHub stars when available,
estimated legitimate stars, breakdown categories, and dataset attribution.

The extension does not prove that stars are fake, does not expose suspected
actor identities, and does not support private repositories or GitHub Enterprise
Server. Missing data is shown as "not analyzed," not as zero suspected stars.

This extension sends only the public `owner/repo` identifier of a recognized
public repository page to the StarScout API. It does not send GitHub
credentials, account identity, extension-specific user IDs, or private
repository names or contents to the StarScout API. To confirm that a repository
is public, it can send an anonymous request for the repository to GitHub's own
API. See the privacy policy for full details.

Data and methodology attribution: StarScout, ICSE 2026 paper, and Zenodo DOI
10.5281/zenodo.17009694.

## Single-Purpose Statement

The extension has a single purpose: to display a suspected non-legit stars
badge on public GitHub repository pages.

## Permission Justification

The extension does not request any `permissions` in the manifest. All
functionality is implemented through `host_permissions` and content scripts.

## Host-Permission Justification

- `https://github.com/*` — Required to inject the badge and popover on public
  GitHub repository pages. The content script matches `https://github.com/*/*`
  and parses the URL to detect repository pages.
- `https://starscout-extension-api.arthurnun.es/*` — Required to call the
  StarScout API and retrieve aggregate star-integrity metrics for the
  repository being viewed.

## Remote Code Answer

Answer **No**.

The packaged MV3 extension does not load or execute JavaScript or WebAssembly
from remote URLs. Its background service worker, content script, popup script,
and popup stylesheet are local files included in the extension package. The
extension does not use `eval`, `new Function`, WebAssembly, remote dynamic
imports, or external `<script>` URLs.

The `https://starscout-extension-api.arthurnun.es/*` host permission is used for
HTTPS API data requests only. The Zenodo DOI URL shown in the popover is a
normal external attribution link, not executable code.

## Data Usage Answers (Chrome Web Store questionnaire)

- **Do you transmit user data?** Yes — the public `owner/repo` identifier for a
  recognized public repository page and standard browser request metadata (IP,
  user agent) are sent to the StarScout API.
- **Is the data transmitted secure?** Yes — the API uses HTTPS.
- **Is the data transmitted user-identifiable?** No — the extension does not
  send GitHub identity, credentials, or extension-specific user IDs, and it
  sends no private repository data to the StarScout API.
- **Do you sell user data?** No.
- **Do you use user data for purposes other than the extension's single purpose?**
  No.
- **Does the extension contact other services?** When the GitHub page does not
  say whether a repository is public, the content script sends an anonymous
  request (no cookies or credentials) for that `owner/repo` to GitHub's own REST
  API at `https://api.github.com`. This `owner/repo` can be the name of a
  private repository that the user is viewing on GitHub; the request goes to
  GitHub only. Nothing is sent to StarScout unless the repository is confirmed
  public.
- **Do you transfer user data to third parties?** The service does not sell user
  data or share account identity. The backend tries to query GitHub for public
  repository metadata needed to provide the feature.

## Privacy Policy URL

https://arthurnun.es/projects/starscout-extension/privacy

## Support / Contact URL

https://github.com/arthurnunesc/starscout-extension/issues

## Category

Developer Tools

## Language

English

## Screenshot Requirements

- At least one screenshot showing the analyzed repository badge and popover.
- At least one screenshot showing a not-analyzed repository state.
- Recommended dimensions: 1280x800 or 640x400.
- Screenshots must not imply proof of fake stars, fake users, or fake
  repositories.

Store screenshots are stored in `docs/store-assets/screenshots/`.

## Promotional Image Requirements

- Upload `docs/store-assets/promotional/small-promo-tile.png` as the small
  promotional tile.
- Required dimensions: 440x280.
- Promotional imagery must not imply proof of fake stars, fake users, or fake
  repositories.

## Publish an update to the existing listing

1. Check that the package manifest version is `0.1.3` and is greater than the
   currently published version. Each new Store package must have a higher
   version and include all extension files, changed and unchanged.
2. In the [Chrome Developer Dashboard](https://chrome.google.com/webstore/devconsole),
   open the existing StarScout item, ID `ddnenpmampfmhlndeebggeoaehjmdmnb`.
   Do not create a new item. On **Package**, select **Upload New Package** and
   upload `extension/.output/starscout-extension-0.1.3-chrome.zip`.
3. Check the listing and distribution settings. If **Percentage rollout** is
   available, select 100% before submitting. Google currently offers partial
   rollout only for eligible existing items with over 10,000 seven-day active
   users. Submit for review. If automatic publishing is disabled, publish the
   approved update from the Dashboard. Submission alone does not update users.
   See Google's [update instructions](https://developer.chrome.com/docs/webstore/update).

A [GitHub release](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases)
can provide release notes and downloadable files, but it does not upload or
publish the Chrome Web Store item. Complete the Dashboard steps separately.

## Update installed extensions

After Store publication, Chrome and Brave normally update installed extensions
automatically, but not instantly or on a guaranteed schedule. The developer
cannot force an immediate update for all users. Chrome checks periodically and
may wait until the extension is idle before installing an update; new permission
warnings can also require user approval. See Google's [update lifecycle](https://developer.chrome.com/docs/extensions/develop/concepts/extensions-update-lifecycle)
and [Store update guide](https://developer.chrome.com/docs/webstore/update).

To check manually after publication, open `chrome://extensions` in Chrome or
`brave://extensions` in Brave, enable **Developer mode**, and click **Update**.
This checks all installed extensions; it does not guarantee immediate installation.
Check that StarScout shows version `0.1.3`, then refresh any open GitHub tabs.
See [Chrome's manual update steps](https://developer.chrome.com/docs/extensions/develop/concepts/extensions-update-lifecycle#update-extensions-manually)
and this [Brave community guidance](https://community.brave.app/t/how-to-get-chrome-extension-up-to-date/43177/2).

Do not add `runtime.requestUpdateCheck()` for routine releases: Chrome already
checks automatically and [discourages its use](https://developer.chrome.com/docs/extensions/reference/api/runtime#method-requestUpdateCheck)
outside limited cases.
