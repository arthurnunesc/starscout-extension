const API_BASE_URL =
  import.meta.env.WXT_PUBLIC_STARSCOUT_API_BASE_URL ?? 'https://starscout-extension-api.arthurnun.es';
const BADGE_ID = 'starscout-integrity-badge';
const POPOVER_ID = 'starscout-integrity-popover';
let popoverRemovalTimer: number | undefined;

export default defineContentScript({
  matches: ['https://github.com/*/*'],
  main() {
    installBadgeUpdater();
  },
});

type GitHubRepo = {
  owner: string;
  repo: string;
};

type StarIntegrityResponse = {
  repo: string;
  analyzed: boolean;
  currentStars: number | null;
  suspectedNonLegitStars: number | null;
  estimatedLegitStars: number | null;
  suspectedNonLegitPercent: number | null;
  breakdown: {
    lowActivity: number;
    lockstep: number;
    overlap: number;
  } | null;
  analyzedThrough: string | null;
  warnings: string[];
};

type BadgePlacement =
  | { mode: 'desktop-border-grid' | 'desktop-react-sidebar'; starStat: HTMLElement }
  | { mode: 'mobile-responsive-meta'; container: HTMLElement; repo: GitHubRepo };

// 'pending': the page is not ready to decide (stale SPA metadata, or no star
// count yet). Retry on a later DOM mutation without asking the GitHub API.
// 'private': definitely not public, or not visible to an anonymous request.
// 'unknown': inconclusive (network error, rate limit). Retried later.
type RepositoryVisibility = 'public' | 'private' | 'unknown' | 'pending';

// Retry an inconclusive GitHub API visibility check only after this delay, so
// DOM mutations do not cause a request loop.
const UNKNOWN_VISIBILITY_RETRY_MS = 60_000;
// A not-public result is rechecked on a later visit after this delay, in case
// the repository was made public. Repeat checks on the same visit stop earlier,
// through notPublicHref.
const PRIVATE_VISIBILITY_RECHECK_MS = 5 * 60_000;
const GITHUB_API_TIMEOUT_MS = 5_000;
const DESKTOP_LABEL_CLASS = 'starscout-badge-label';
const DESKTOP_ICON_INDENT_PX = 24;
const STAR_COUNT_TEXT = /^[\d.,]+\s*[kmb]?\s+stars?$/i;

const visibilityCache = new Map<string, { result: Promise<RepositoryVisibility>; expiresAt: number }>();
const starIntegrityCache = new Map<string, Promise<StarIntegrityResponse>>();
let githubApiRateLimitedUntil = 0;
let refreshGeneration = 0;
let refreshInFlightHref: string | null = null;
let notPublicHref: string | null = null;

function installBadgeUpdater() {
  let retryTimer: number | undefined;

  const update = () => {
    // Forget a not-public result once the user leaves that URL, also for pages
    // that are not repositories (such as the repository settings).
    if (notPublicHref !== null && window.location.href !== notPublicHref) {
      notPublicHref = null;
    }
    // After SPA navigation, remove the previous page's badge at once instead
    // of after the refresh delay.
    const staleBadge = document.getElementById(BADGE_ID);
    if (staleBadge && staleBadge.dataset.starscoutHref !== window.location.href) {
      removeBadge();
    }
    // Do not reset a pending timer: frequent DOM mutations would postpone the
    // refresh forever. refreshBadge() reads the URL and DOM when it runs.
    if (retryTimer !== undefined || !needsRefresh(window.location.href, parseGitHubRepo(window.location))) {
      return;
    }

    retryTimer = window.setTimeout(() => {
      retryTimer = undefined;
      void refreshBadge();
    }, 150);
  };

  update();
  new MutationObserver(update).observe(document.documentElement, {
    childList: true,
    subtree: true,
  });
  // Back and forward can change the URL before GitHub changes the DOM.
  window.addEventListener('popstate', update);
  // GitHub switches between its narrow and wide layouts with CSS only, which
  // causes no DOM mutation.
  window.addEventListener('resize', update);
}

// True when the page does not show the correct badge for this URL. A pending
// timer re-checks this before it does any work, so a finished refresh is never
// repeated.
function needsRefresh(href: string, repo: GitHubRepo | null): boolean {
  const badge = document.getElementById(BADGE_ID);
  if (!repo) {
    return !!badge;
  }
  if (notPublicHref === href) {
    // Remove a badge left from another URL, then stay idle.
    return !!badge;
  }
  if (refreshInFlightHref === href) {
    return false;
  }
  if (!badge || badge.dataset.starscoutHref !== href) {
    return true;
  }
  // A hidden badge sits in a layout copy that GitHub hid after a resize. Move
  // it only when a visible star count exists, to prevent a loop.
  return !isVisible(badge) && hasVisiblePlacement(repo);
}

async function refreshBadge() {
  const href = window.location.href;
  const repo = parseGitHubRepo(window.location);
  if (!needsRefresh(href, repo)) {
    return;
  }

  const generation = ++refreshGeneration;
  const isCurrent = () => generation === refreshGeneration && window.location.href === href;

  if (!repo) {
    removeBadge();
    return;
  }
  if (notPublicHref === href) {
    removeBadge();
    return;
  }
  if (document.getElementById(BADGE_ID)?.dataset.starscoutHref !== href) {
    removeBadge();
  }

  // Keep the current badge in place while visibility resolves. Remove and
  // insert in the same synchronous turn, so the MutationObserver never sees
  // an empty state that schedules another refresh.
  let badge: HTMLElement;
  let spaceAfterIcon: boolean;
  refreshInFlightHref = href;
  try {
    const visibility = await getRepositoryVisibility(repo);
    if (!isCurrent()) {
      return;
    }
    if (visibility !== 'public') {
      if (visibility === 'private') {
        notPublicHref = href;
      }
      removeBadge();
      return;
    }

    const placement = findBadgePlacement(repo);
    if (!placement) {
      return;
    }

    removeBadge();
    // The React sidebar puts the label directly after the icon's margin.
    spaceAfterIcon = placement.mode !== 'desktop-react-sidebar';
    badge = insertBadge(placement, 'StarScout checking', null, spaceAfterIcon);
    document.getElementById(BADGE_ID)!.dataset.starscoutHref = href;
  } finally {
    if (refreshInFlightHref === href) {
      refreshInFlightHref = null;
    }
  }

  try {
    const result = await fetchStarIntegrity(repo);
    if (!isCurrent() || !badge.isConnected) {
      return;
    }
    updateBadgeText(badge, formatBadgeText(result), result.suspectedNonLegitPercent, spaceAfterIcon);
    badge.title = 'StarScout suspected non-legit stars';

    installPopoverInteractions(badge, result);
  } catch (error) {
    console.warn('[StarScout] API request failed', error);
    if (!isCurrent() || !badge.isConnected) {
      return;
    }
    updateBadgeText(badge, 'StarScout: unavailable', null, spaceAfterIcon);
  }
}

function parseGitHubRepo(location: Location): GitHubRepo | null {
  if (location.hostname !== 'github.com') {
    return null;
  }

  const [owner, repo, ...rest] = location.pathname.split('/').filter(Boolean);
  if (!owner || !repo || rest.length > 0) {
    return null;
  }
  if (owner.startsWith('orgs') || owner === 'topics' || owner === 'marketplace') {
    return null;
  }

  return { owner, repo };
}

function repoKey(repo: GitHubRepo): string {
  return `${repo.owner}/${repo.repo}`.toLowerCase();
}

// Only public repositories may be sent to the StarScout API. Each source below
// must positively identify this repository; anything else is 'unknown', and
// 'unknown' never shows a badge.
async function getRepositoryVisibility(repo: GitHubRepo): Promise<RepositoryVisibility> {
  const fromPage =
    getVisibilityFromMeta(repo) ?? getVisibilityFromEmbeddedData(repo) ?? getVisibilityFromHeader(repo);
  if (fromPage) {
    return fromPage;
  }

  // Ask the GitHub API only on a page that is a repository page for this URL.
  // This skips stale metadata during SPA navigation and two-segment pages
  // that are not repositories, such as /settings/profile.
  const repositoryNwo = getMetaContent('octolytics-dimension-repository_nwo')?.toLowerCase();
  if ((repositoryNwo && repositoryNwo !== repoKey(repo)) || !hasVisiblePlacement(repo)) {
    return 'pending';
  }

  return getVisibilityFromGitHubApi(repo);
}

function getMetaContent(name: string): string | undefined {
  return document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`)?.content.trim();
}

// GitHub omits the repository_public meta tag for logged-in users.
function getVisibilityFromMeta(repo: GitHubRepo): RepositoryVisibility | null {
  const repositoryNwo = getMetaContent('octolytics-dimension-repository_nwo')?.toLowerCase();
  if (repositoryNwo !== repoKey(repo)) {
    return null;
  }

  const repositoryPublic = getMetaContent('octolytics-dimension-repository_public')?.toLowerCase();
  if (repositoryPublic === 'true') {
    return 'public';
  }
  if (repositoryPublic === 'false') {
    return 'private';
  }
  return null;
}

// The logged-out React payload contains
// {"id":…,"name":"repo","ownerLogin":"owner",…,"public":true,"private":false}.
function getVisibilityFromEmbeddedData(repo: GitHubRepo): RepositoryVisibility | null {
  const expectedRepo = repoKey(repo);
  const repositoryId = getMetaContent('octolytics-dimension-repository_id');
  const scripts = document.querySelectorAll<HTMLScriptElement>(
    'script[type="application/json"][data-target$="embeddedData"]',
  );

  for (const script of scripts) {
    let data: unknown;
    try {
      data = JSON.parse(script.textContent ?? '');
    } catch {
      continue;
    }

    const match = findRepoVisibilityObject(data, expectedRepo, 0);
    if (!match) {
      continue;
    }
    if (repositoryId && typeof match.id === 'number' && String(match.id) !== repositoryId) {
      continue;
    }
    if (match.public === true && match.private !== true) {
      return 'public';
    }
    if (match.private === true || match.public === false) {
      return 'private';
    }
  }

  return null;
}

type RepoVisibilityObject = { id?: unknown; public?: unknown; private?: unknown };

function findRepoVisibilityObject(
  value: unknown,
  expectedRepo: string,
  depth: number,
): RepoVisibilityObject | null {
  if (depth > 12 || typeof value !== 'object' || value === null) {
    return null;
  }

  const record = value as Record<string, unknown>;
  if (
    typeof record.ownerLogin === 'string' &&
    typeof record.name === 'string' &&
    `${record.ownerLogin}/${record.name}`.toLowerCase() === expectedRepo &&
    (typeof record.public === 'boolean' || typeof record.private === 'boolean')
  ) {
    return record;
  }

  for (const child of Object.values(record)) {
    const match = findRepoVisibilityObject(child, expectedRepo, depth + 1);
    if (match) {
      return match;
    }
  }
  return null;
}

// Last resort: an anonymous GitHub REST API request. It sends no cookies, so a
// private repository returns 404, which is cached as 'private'.
function getVisibilityFromGitHubApi(repo: GitHubRepo): Promise<RepositoryVisibility> {
  const key = repoKey(repo);
  const cached = visibilityCache.get(key);
  if (cached && cached.expiresAt > Date.now()) {
    return cached.result;
  }

  const result = requestVisibilityFromGitHubApi(repo);
  visibilityCache.set(key, { result, expiresAt: Number.POSITIVE_INFINITY });
  void result.then((visibility) => {
    if (visibility === 'unknown') {
      const retryAt = Math.max(Date.now() + UNKNOWN_VISIBILITY_RETRY_MS, githubApiRateLimitedUntil);
      visibilityCache.set(key, { result, expiresAt: retryAt });
    } else if (visibility === 'private') {
      visibilityCache.set(key, { result, expiresAt: Date.now() + PRIVATE_VISIBILITY_RECHECK_MS });
    }
  });
  return result;
}

async function requestVisibilityFromGitHubApi(repo: GitHubRepo): Promise<RepositoryVisibility> {
  if (Date.now() < githubApiRateLimitedUntil) {
    return 'unknown';
  }

  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), GITHUB_API_TIMEOUT_MS);
  try {
    const response = await fetch(
      `https://api.github.com/repos/${encodeURIComponent(repo.owner)}/${encodeURIComponent(repo.repo)}`,
      {
        credentials: 'omit',
        headers: { Accept: 'application/vnd.github+json' },
        signal: controller.signal,
      },
    );
    if (response.status === 404) {
      return 'private';
    }
    if (response.status === 403 || response.status === 429) {
      recordGitHubApiRateLimit(response);
      return 'unknown';
    }
    if (!response.ok) {
      return 'unknown';
    }

    const data: { private?: unknown; visibility?: unknown } = await response.json();
    if (data.private === false && (data.visibility === undefined || data.visibility === 'public')) {
      return 'public';
    }
    return data.private === true ? 'private' : 'unknown';
  } catch (error) {
    console.warn('[StarScout] GitHub visibility check failed', error);
    return 'unknown';
  } finally {
    window.clearTimeout(timeout);
  }
}

// The anonymous limit is per IP address. After a 403 or 429, stop all GitHub
// API requests until GitHub says the limit resets.
function recordGitHubApiRateLimit(response: Response): void {
  const now = Date.now();
  const retryAfter = response.headers.get('Retry-After')?.trim() ?? '';
  const retryAfterSeconds = Number(retryAfter);
  const retryAfterDate =
    retryAfter && !Number.isFinite(retryAfterSeconds) ? Date.parse(retryAfter) : Number.NaN;
  const resetEpochSeconds = Number(response.headers.get('X-RateLimit-Reset'));
  let until = 0;
  if (retryAfter && Number.isFinite(retryAfterSeconds) && retryAfterSeconds > 0) {
    until = now + retryAfterSeconds * 1000;
  } else if (Number.isFinite(retryAfterDate) && retryAfterDate > now) {
    until = retryAfterDate;
  } else if (
    response.headers.get('X-RateLimit-Remaining') === '0' &&
    Number.isFinite(resetEpochSeconds) &&
    resetEpochSeconds * 1000 > now
  ) {
    until = resetEpochSeconds * 1000;
  }
  if (response.status === 429 && until <= now) {
    // A secondary rate limit can come without a usable future reset time.
    until = now + UNKNOWN_VISIBILITY_RETRY_MS;
  }
  githubApiRateLimitedUntil = Math.max(githubApiRateLimitedUntil, until);
}

function getVisibilityFromHeader(repo: GitHubRepo): RepositoryVisibility | null {
  const expectedRepo = repoKey(repo);
  const repoHeader = document.getElementById('repository-container-header');
  if (!repoHeader || !repoHeaderMatches(repoHeader, expectedRepo)) {
    return null;
  }

  const labels = Array.from(repoHeader.querySelectorAll<HTMLElement>('.Label')).map((element) =>
    element.textContent?.trim().toLowerCase(),
  );
  if (labels.includes('private')) {
    return 'private';
  }
  if (labels.includes('public')) {
    return 'public';
  }

  return null;
}

function repoHeaderMatches(repoHeader: HTMLElement, expectedRepo: string): boolean {
  return Array.from(repoHeader.querySelectorAll<HTMLAnchorElement>('a[href]')).some((link) => {
    const pathname = new URL(link.href, window.location.origin).pathname.replace(/^\/+|\/+$/g, '');
    return pathname.toLowerCase() === expectedRepo;
  });
}

function findBadgePlacement(repo: GitHubRepo): BadgePlacement | null {
  const responsiveMeta = findResponsiveMetaContainer();
  if (responsiveMeta && isVisible(responsiveMeta)) {
    return { mode: 'mobile-responsive-meta', container: responsiveMeta, repo };
  }

  const borderGridStarStat = findBorderGridStarStat(repo);
  if (borderGridStarStat) {
    return { mode: 'desktop-border-grid', starStat: borderGridStarStat };
  }

  return findSidebarBadgePlacement(repo);
}

function findResponsiveMetaContainer(): HTMLElement | null {
  return (
    document.querySelector<HTMLElement>('ul[aria-label="Repository details"]') ??
    document.querySelector<HTMLElement>('.responsive-meta-container')
  );
}

function stargazersLinkSelector(repo: GitHubRepo): string {
  // GitHub URLs are case-insensitive, so match the link in any letter case.
  return `a[href="/${CSS.escape(repo.owner)}/${CSS.escape(repo.repo)}/stargazers" i]`;
}

function findBorderGridStarStat(repo: GitHubRepo): HTMLElement | null {
  const borderGridRows = document.querySelectorAll<HTMLElement>('.BorderGrid-row');
  for (const row of borderGridRows) {
    const starLink = row.querySelector<HTMLElement>(stargazersLinkSelector(repo));
    const stat = starLink?.closest<HTMLElement>('.mt-2, li, div');
    if (stat && isVisible(stat)) {
      return stat;
    }
  }

  return null;
}

// GitHub can render both a narrow and a wide sidebar, and hides one with CSS.
// Every sidebar lookup uses only the visible copy.
function findSidebarBadgePlacement(repo: GitHubRepo): BadgePlacement | null {
  const links = document.querySelectorAll<HTMLElement>(stargazersLinkSelector(repo));
  for (const link of links) {
    const stat = link.closest<HTMLElement>('.mt-2');
    if (stat && !stat.closest('#repository-details-container') && isVisible(stat)) {
      return { mode: 'desktop-border-grid', starStat: stat };
    }
  }

  // GitHub's React sidebar renders stars as a span instead of a stargazers link.
  const starIcons = document.querySelectorAll<SVGElement>('main .mt-2 > span > svg.octicon-star');
  for (const icon of starIcons) {
    const stat = icon.closest<HTMLElement>('.mt-2');
    if (stat && stat.querySelector('strong') && isVisible(stat)) {
      return { mode: 'desktop-react-sidebar', starStat: stat };
    }
  }

  // Fallback that does not depend on icons or hashed class names: a sidebar
  // item whose whole text is "<count> stars", such as "52.3k stars".
  const candidates = document.querySelectorAll<HTMLElement>('main .mt-2, main [class*="insightItem"]');
  for (const stat of candidates) {
    if (
      stat.querySelector('strong') &&
      STAR_COUNT_TEXT.test(stat.textContent?.trim() ?? '') &&
      !stat.closest(`#${BADGE_ID}`) &&
      isVisible(stat)
    ) {
      return { mode: 'desktop-react-sidebar', starStat: stat };
    }
  }

  return null;
}

function hasVisiblePlacement(repo: GitHubRepo): boolean {
  const placement = findBadgePlacement(repo);
  if (!placement) {
    return false;
  }
  return isVisible(placement.mode === 'mobile-responsive-meta' ? placement.container : placement.starStat);
}

function isVisible(element: HTMLElement): boolean {
  return !!(element.offsetWidth || element.offsetHeight || element.getClientRects().length);
}

// Match the neighboring sidebar stats (stars, watching, forks). Logged-in
// React pages do not always load the Primer Link--muted styles, and the badge
// then falls back to the blue link color. Inline styles do not depend on them.
function applyMutedLinkStyle(badge: HTMLElement): void {
  badge.style.color = 'var(--fgColor-muted, var(--color-fg-muted, #59636e))';
  badge.style.textDecoration = 'none';
}

function percentColor(percent: number | null): string {
  if (percent === null) return '';
  if (percent < 20) return 'color:var(--color-fg-success, #1a7f37)';
  if (percent < 35) return 'color:var(--color-fg-attention, #9a6700)';
  if (percent < 50) return 'color:var(--color-fg-severe, #bc4c00)';
  return 'color:var(--color-fg-danger, #cf222e)';
}

function insertBadge(
  placement: BadgePlacement,
  text: string,
  percent: number | null,
  spaceAfterIcon: boolean,
): HTMLElement {
  if (placement.mode !== 'mobile-responsive-meta') {
    const container = document.createElement('div');
    container.id = BADGE_ID;
    container.className = 'mt-2';
    const badge = createDesktopBadge(text, percent, spaceAfterIcon);
    container.append(badge);
    placement.starStat.insertAdjacentElement('afterend', container);
    return badge;
  }

  // Mobile: create <a> matching GitHub stat link styling with icon + bold value + label
  const badge = document.createElement('a');
  badge.id = BADGE_ID;
  badge.className = 'Link--secondary no-underline d-block mr-2';
  applyMutedLinkStyle(badge);
  badge.role = 'listitem';
  badge.href = '#';

  // Search icon SVG
  badge.innerHTML = `<svg aria-hidden="true" height="16" viewBox="0 0 16 16" version="1.1" width="16" fill="currentColor" data-view-component="true" class="octicon octicon-search mr-1 tmp-mr-1">
    <path d="M10.68 11.74a6 6 0 0 1-7.922-8.982 6 6 0 0 1 8.982 7.922l3.04 3.04a.749.749 0 0 1-.326 1.275.749.749 0 0 1-.734-.215ZM11.5 7a4.499 4.499 0 1 0-8.997 0A4.499 4.499 0 0 0 11.5 7Z"></path>
  </svg>`;
  if (spaceAfterIcon) badge.append(' ');

  // Split text into bold part and rest
  const match = text.match(/^(.+?)\s+-\s+(.+)$/);
  if (match) {
    const boldPart = document.createElement('span');
    boldPart.className = percent !== null ? 'text-bold' : 'text-bold color-fg-default';
    boldPart.textContent = match[1];
    if (percent !== null) boldPart.style.cssText = percentColor(percent);
    badge.append(boldPart, ` - ${match[2]}`);
  } else {
    badge.append(text);
  }

  // Insert between Stars and Forks
  const starsLink = placement.container.querySelector<HTMLElement>(
    stargazersLinkSelector(placement.repo),
  );
  if (starsLink) {
    starsLink.insertAdjacentElement('afterend', badge);
  } else {
    placement.container.append(badge);
  }

  return badge;
}

function createDesktopBadge(
  text: string,
  percent: number | null,
  spaceAfterIcon: boolean,
): HTMLAnchorElement {
  const badge = document.createElement('a');
  badge.setAttribute('data-view-component', 'true');
  badge.className = 'Link Link--muted';
  applyMutedLinkStyle(badge);
  // Hanging indent: a wrapped label starts under the text, not under the
  // icon. 24px is the 16px icon plus its 8px mr-2 margin. The icon stays
  // inline, so it keeps GitHub's own vertical alignment.
  badge.style.display = 'inline-block';
  badge.style.paddingLeft = `${DESKTOP_ICON_INDENT_PX}px`;
  badge.style.textIndent = `-${DESKTOP_ICON_INDENT_PX}px`;
  badge.href = '#';

  // Search icon SVG
  badge.innerHTML = `<svg aria-hidden="true" height="16" viewBox="0 0 16 16" version="1.1" width="16" fill="currentColor" data-view-component="true" class="octicon octicon-search mr-2 tmp-mr-2">
    <path d="M10.68 11.74a6 6 0 0 1-7.922-8.982 6 6 0 0 1 8.982 7.922l3.04 3.04a.749.749 0 0 1-.326 1.275.749.749 0 0 1-.734-.215ZM11.5 7a4.499 4.499 0 1 0-8.997 0A4.499 4.499 0 0 0 11.5 7Z"></path>
  </svg>`;
  if (spaceAfterIcon) badge.append(' ');

  badge.append(createDesktopLabel(text, percent));
  return badge;
}

function createDesktopLabel(text: string, percent: number | null): HTMLSpanElement {
  const label = document.createElement('span');
  label.className = DESKTOP_LABEL_CLASS;
  const match = text.match(/^(.+?)\s+-\s+(.+)$/);
  if (match) {
    const strong = document.createElement('strong');
    strong.textContent = match[1];
    if (percent !== null) strong.style.cssText = percentColor(percent);
    label.append(strong, ` - ${match[2]}`);
  } else {
    label.append(text);
  }
  return label;
}

function installPopoverInteractions(badge: HTMLElement, result: StarIntegrityResponse): void {
  badge.addEventListener('mouseenter', () => {
    clearPopoverRemovalTimer();
    showPopover(badge, result);
  });
  badge.addEventListener('mouseleave', () => {
    schedulePopoverRemoval();
  });
  badge.addEventListener('focus', () => {
    clearPopoverRemovalTimer();
    showPopover(badge, result);
  });
  badge.addEventListener('blur', () => {
    schedulePopoverRemoval();
  });
  badge.addEventListener('click', (event) => {
    event.preventDefault();
    clearPopoverRemovalTimer();
    showPopover(badge, result);
  });
  badge.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' && event.key !== ' ') {
      return;
    }

    event.preventDefault();
    clearPopoverRemovalTimer();
    showPopover(badge, result);
  });
}

function removeBadge() {
  document.getElementById(BADGE_ID)?.remove();
  removePopover();
}

// Cache per repo so that moving the badge after a resize sends no new request.
// A failed request is not cached.
function fetchStarIntegrity(repo: GitHubRepo): Promise<StarIntegrityResponse> {
  const key = repoKey(repo);
  const cached = starIntegrityCache.get(key);
  if (cached) {
    return cached;
  }

  const result = requestStarIntegrity(repo);
  starIntegrityCache.set(key, result);
  result.catch(() => starIntegrityCache.delete(key));
  return result;
}

async function requestStarIntegrity(repo: GitHubRepo): Promise<StarIntegrityResponse> {
  const response = await fetch(
    `${API_BASE_URL}/repos/${encodeURIComponent(repo.owner)}/${encodeURIComponent(repo.repo)}/star-integrity`,
    { headers: { Accept: 'application/json' } },
  );
  if (!response.ok) {
    throw new Error(`StarScout API returned ${response.status}`);
  }
  return response.json();
}

function formatBadgeText(result: StarIntegrityResponse): string {
  if (!result.analyzed || result.suspectedNonLegitPercent === null) {
    return 'Not analyzed - StarScout';
  }

  return `${result.suspectedNonLegitPercent}% suspected - StarScout`;
}

function updateBadgeText(
  badge: HTMLElement,
  text: string,
  percent: number | null,
  spaceAfterIcon: boolean,
): void {
  const svg = badge.querySelector('svg');
  badge.innerHTML = '';
  if (svg) {
    badge.append(svg);
    if (spaceAfterIcon) badge.append(' ');
  }

  const match = text.match(/^(.+?)\s+-\s+(.+)$/);
  if (match) {
    if (badge.classList.contains('Link--secondary')) {
      const boldPart = document.createElement('span');
      boldPart.className = percent !== null ? 'text-bold' : 'text-bold color-fg-default';
      boldPart.textContent = match[1];
      if (percent !== null) boldPart.style.cssText = percentColor(percent);
      badge.append(boldPart, ` - ${match[2]}`);
    } else {
      badge.append(createDesktopLabel(text, percent));
    }
  } else if (badge.classList.contains('Link--secondary')) {
    badge.append(text);
  } else {
    badge.append(createDesktopLabel(text, percent));
  }
}

function showPopover(anchor: HTMLElement, result: StarIntegrityResponse) {
  removePopover();

  const popover = createPopover(result);
  document.body.append(popover);

  // Keep the popover inside the visible page width, so it adds no
  // horizontal scrollbar.
  const margin = 8;
  const rect = anchor.getBoundingClientRect();
  const viewportWidth = document.documentElement.clientWidth;
  const maxLeft = viewportWidth - popover.offsetWidth - margin;
  const left = Math.max(margin, Math.min(rect.left, maxLeft));
  popover.style.top = `${Math.round(rect.bottom + window.scrollY + 8)}px`;
  popover.style.left = `${Math.round(left + window.scrollX)}px`;
}

function createPopover(result: StarIntegrityResponse): HTMLDivElement {
  const popover = document.createElement('div');
  popover.id = POPOVER_ID;
  popover.style.cssText = [
    'position:absolute',
    'z-index:2147483647',
    'box-sizing:border-box',
    'width:320px',
    'max-width:calc(100vw - 16px)',
    'padding:12px',
    'border:1px solid var(--borderColor-default, #d0d7de)',
    'border-radius:8px',
    'background:var(--bgColor-default, #ffffff)',
    'box-shadow:0 8px 24px rgba(140,149,159,0.2)',
    'color:var(--fgColor-default, #24292f)',
    'font:13px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif',
  ].join(';');
  popover.addEventListener('click', (event) => event.stopPropagation());
  popover.innerHTML = result.analyzed ? analyzedPopoverHtml(result) : notAnalyzedPopoverHtml(result);

  popover.addEventListener('mouseenter', () => {
    clearPopoverRemovalTimer();
  });
  popover.addEventListener('mouseleave', () => {
    schedulePopoverRemoval();
  });

  return popover;
}

function analyzedPopoverHtml(result: StarIntegrityResponse): string {
  const breakdown = result.breakdown;
  return `
    <strong style="display:block;margin-bottom:8px;">StarScout integrity signal</strong>
    <p style="margin:0 0 10px;color:var(--fgColor-muted, #57606a);">
      Suspected non-legit stars are estimates. Results may include false positives
      and are not proof that any star or account is fake.
    </p>
    ${metricRows([
      ['Current stars', formatNullableNumber(result.currentStars)],
      ['Suspected non-legit stars', formatNullableNumber(result.suspectedNonLegitStars)],
      ['Estimated legitimate stars', formatNullableNumber(result.estimatedLegitStars)],
      ['Suspected percentage', `${result.suspectedNonLegitPercent ?? 0}%`],
      ['Low-activity', formatNullableNumber(breakdown?.lowActivity ?? null)],
      ['Lockstep', formatNullableNumber(breakdown?.lockstep ?? null)],
      ['Overlap', formatNullableNumber(breakdown?.overlap ?? null)],
      ['Analyzed through', escapeHtml(result.analyzedThrough ?? 'unknown')],
    ])}
    ${warningsHtml(result.warnings)}
    ${attributionHtml()}
  `;
}

function notAnalyzedPopoverHtml(result: StarIntegrityResponse): string {
  return `
    <strong style="display:block;margin-bottom:8px;">StarScout integrity signal</strong>
    <p style="margin:0 0 10px;color:var(--fgColor-muted, #57606a);">
      This repository is not present in the current StarScout aggregate dataset. That is
      not a claim of zero suspected non-legit stars.
    </p>
    ${warningsHtml(result.warnings)}
    ${attributionHtml()}
  `;
}

function metricRows(rows: [string, string][]): string {
  return `
    <dl style="display:grid;grid-template-columns:1fr auto;gap:6px 12px;margin:0 0 10px;">
      ${rows
        .map(
          ([label, value]) => `
            <dt style="color:var(--fgColor-muted, #57606a);">${escapeHtml(label)}</dt>
            <dd style="margin:0;font-weight:600;">${value}</dd>
          `,
        )
        .join('')}
    </dl>
  `;
}

function warningsHtml(warnings: string[]): string {
  if (warnings.length === 0) {
    return '';
  }

  return `
    <div style="margin:10px 0;padding:8px;border-radius:6px;background:#fff8c5;color:#7d4e00;">
      ${warnings.map((warning) => `<div>${escapeHtml(warning)}</div>`).join('')}
    </div>
  `;
}

function attributionHtml(): string {
  return `
    <p style="margin:10px 0 0;color:var(--fgColor-muted, #57606a);font-size:12px;">
      Data and methodology attribution: StarScout, ICSE 2026 paper, and Zenodo DOI
      <a href="https://doi.org/10.5281/zenodo.17009694" target="_blank" rel="noreferrer">10.5281/zenodo.17009694</a>.
    </p>
  `;
}

function formatNullableNumber(value: number | null): string {
  return value === null ? 'unknown' : value.toLocaleString();
}

function escapeHtml(value: string): string {
  return value.replace(/[&<>"]/g, (char) => {
    const entities: Record<string, string> = {
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
    };
    return entities[char];
  });
}

function removePopover() {
  clearPopoverRemovalTimer();
  document.getElementById(POPOVER_ID)?.remove();
}

function schedulePopoverRemoval() {
  clearPopoverRemovalTimer();
  popoverRemovalTimer = window.setTimeout(() => {
    removePopover();
  }, 150);
}

function clearPopoverRemovalTimer() {
  window.clearTimeout(popoverRemovalTimer);
  popoverRemovalTimer = undefined;
}
