// Page function for the apify/web-scraper Actor.
//
// It runs inside the loaded page, so `window` and `document` are available.
// `context` is the Web Scraper context documented at
// https://apify.com/apify/web-scraper#page-function — its properties are:
//
//   customData, enqueueRequest, env, getValue, globalStore, input, jQuery,
//   log, request, response, saveSnapshot, setValue, skipLinks, waitFor
//
// There is no `context.$` (that belongs to apify/cheerio-scraper), and
// `context.jQuery` exists only when the "Inject jQuery" input is on. This
// function uses neither: plain DOM APIs are enough.
//
// What it does on every page:
//
//   1. Numbers each distinct link and writes its number into the link's
//      text as `[L12]` — at the end of its first line and, if it has more
//      lines, again behind it — then reads the page as rendered text. The
//      posting a link belongs to can then be found by position, and its URL
//      comes from the returned table — never from a model's memory of a URL.
//   2. Follows the crawl plan in `customData` (built by crawl_plan.py):
//      on listing pages it queues the next listing page and the pages of
//      individual postings, within the limits it was given.
//
// tests/test_page_function.py executes this file in a real browser against
// a context with exactly the documented properties.
async function pageFunction(context) {
    const { request, customData, log, enqueueRequest, globalStore } = context;

    const plan = customData || {};
    const userData = request.userData || {};
    const kind = userData.kind === 'detail' ? 'detail' : 'listing';
    const pageNo = Number(userData.pageNo) || 1;

    const MAX_LINKS = 1500;
    const MAX_URL_LENGTH = 2000;
    const withoutHash = (url) => url.split('#')[0];
    const here = withoutHash(window.location.href);

    // ---- 1. links -------------------------------------------------------
    const refByUrl = new Map();
    const links = [];
    const numbered = [];
    let linksOmitted = 0;
    for (const anchor of document.querySelectorAll('a[href]')) {
        const url = withoutHash(anchor.href || '');
        if (!/^https?:\/\//i.test(url) || url.length > MAX_URL_LENGTH || url === here) continue;
        let ref = refByUrl.get(url);
        if (ref === undefined) {
            if (links.length >= MAX_LINKS) {
                linksOmitted += 1;
                continue;
            }
            ref = links.length + 1;
            refByUrl.set(url, ref);
            links.push({ ref, url });
        }
        numbered.push({ anchor, ref });
    }

    // Where a link's number is written: at the end of the FIRST LINE of the
    // link's text and, when the text has more lines, once more behind the
    // link. Both halves were found by having Claude read real boards
    // (docs/test-reports/2026-11-15-haiku-assessment.md):
    //
    //   Director, Support (Bengaluru) [L2]      <- names the row's link
    //   Bangalore, India
    //   [L2]                                    <- closes the row
    //   Manager, Support Engineering (AMER) [L3]
    //
    // * On many job boards a whole row is one link: the title on its first
    //   line, location and the rest below. With the number only behind the
    //   link it stands on a line of its own, directly above the next title,
    //   and is read as the next posting's number: on a Greenhouse and an
    //   Ashby board nearly every posting was stored with its neighbour's link.
    // * With the number only on the first line nothing marks where a row
    //   ends. Where a piece of a long page started in the middle of a row,
    //   the leftover line was paired with the next title, and every location
    //   in that piece was taken from the row above.
    //
    // The first line ends where innerText breaks it: at a <br>, where a
    // block-level element starts or ends, or at a line break in text whose
    // white space is preserved. A link whose text is one line gets its number
    // once, at its end; a link without text (an icon) too.
    const textRange = document.createRange();
    const isRenderedText = (node) => {
        if (!node.nodeValue.trim()) return false;
        textRange.selectNodeContents(node);
        // No boxes: display: none, <svg><title>, fallback content of media.
        if (textRange.getClientRects().length === 0) return false;
        return getComputedStyle(node.parentElement).visibility === 'visible';
    };
    const keepsLineBreaks = (element) => {
        const style = getComputedStyle(element);
        return (
            ['preserve', 'preserve-breaks', 'break-spaces'].includes(style.whiteSpaceCollapse) ||
            /^(pre|pre-wrap|pre-line|break-spaces)$/.test(style.whiteSpace || '')
        );
    };
    const endOfFirstLine = (anchor) => {
        let seenText = false;
        let place = { parent: anchor, before: null };
        // Returns true once the place is decided.
        const walk = (element) => {
            for (const child of Array.from(element.childNodes)) {
                if (child.nodeType === Node.TEXT_NODE) {
                    let from = 0;
                    if (!seenText) {
                        if (!isRenderedText(child)) continue;
                        seenText = true;
                        from = child.nodeValue.search(/\S/);
                    }
                    const lineBreak = child.nodeValue.indexOf('\n', from);
                    if (lineBreak !== -1 && keepsLineBreaks(element)) {
                        place = { split: child, at: lineBreak };
                        return true;
                    }
                    continue;
                }
                if (child.nodeType !== Node.ELEMENT_NODE) continue;
                const display = getComputedStyle(child).display;
                if (display === 'none') continue;
                // Block-level as innerText sees it; floats, positioned boxes
                // and flex or grid items compute to a block display too.
                const block = !display.startsWith('inline') && display !== 'contents';
                if (seenText && (block || child.localName === 'br')) {
                    place = { parent: element, before: child };
                    return true;
                }
                if (walk(child)) return true;
                if (seenText && block) {
                    place = { parent: child, before: null };
                    return true;
                }
            }
            return false;
        };
        walk(anchor);
        return place;
    };
    // Everything is worked out before anything is inserted, so the page is
    // laid out once and not once per link.
    for (const entry of numbered) {
        entry.place = endOfFirstLine(entry.anchor);
        const lines = (entry.anchor.innerText || '').split('\n').filter((line) => line.trim());
        entry.closes = lines.length > 1;
    }
    for (const { anchor, ref, place, closes } of numbered) {
        const marker = () => document.createTextNode(` [L${ref}]`);
        if (place.split) {
            const rest = place.split.splitText(place.at);
            rest.parentNode.insertBefore(marker(), rest);
        } else {
            place.parent.insertBefore(marker(), place.before);
        }
        if (closes) anchor.appendChild(marker());
    }

    // innerText is the text as rendered: hidden elements and the contents of
    // <script>/<style> are left out and block elements become line breaks.
    const body = document.body;
    const text = body ? body.innerText || '' : '';

    // ---- 2. crawl plan ---------------------------------------------------
    const sameOrigin = (url) => {
        try {
            return new URL(url).origin === window.location.origin;
        } catch (e) {
            return false;
        }
    };

    // "Next", "Next page", "Older", "Next ›", "»" ...
    const looksLikeNext = (label) => {
        const words = (label || '').replace(/[\s›»→>]+/g, ' ').trim().toLowerCase();
        const arrowOnly = /^[\s›»→>]+$/.test(label || '');
        return arrowOnly || ['next', 'next page', 'older', 'older jobs', 'more jobs'].includes(words);
    };

    const findNextUrl = () => {
        let candidates;
        if (plan.nextPageSelector) {
            candidates = Array.from(document.querySelectorAll(plan.nextPageSelector));
        } else {
            candidates = Array.from(document.querySelectorAll('a[rel~="next"], link[rel~="next"]'));
            for (const anchor of document.querySelectorAll('a[href]')) {
                // Read the label without the [Ln] marker added above.
                const label = (anchor.innerText || '').replace(/\s*\[L\d+\]/g, '');
                if (looksLikeNext(label) || /^next( page)?$/i.test(anchor.getAttribute('aria-label') || '')) {
                    candidates.push(anchor);
                }
            }
        }
        for (const element of candidates) {
            if (element.getAttribute('aria-disabled') === 'true') continue;
            const url = withoutHash(element.href || '');
            // Pagination stays on the site it started on.
            if (/^https?:\/\//i.test(url) && url !== here && sameOrigin(url)) return url;
        }
        return null;
    };

    // `*` matches within one path segment, `**` across segments.
    const globToRegExp = (glob) => {
        const escaped = glob.replace(/[.+?^${}()|[\]\\]/g, '\\$&');
        return new RegExp(`^${escaped.replace(/\*\*/g, '\u0000').replace(/\*/g, '[^/]*').replace(/\u0000/g, '.*')}$`);
    };

    let nextUrl = null;
    let nextEnqueued = false;
    let detailLinksFound = 0;
    let detailLinksSkipped = 0;
    // Every URL this page queued, so the backend can check that each one was
    // actually loaded before it calls the result complete.
    const enqueued = [];

    if (kind === 'listing') {
        if (plan.detailUrlPattern) {
            const pattern = globToRegExp(plan.detailUrlPattern);
            const limit = plan.maxDetailPages || 0;
            for (const { url } of links) {
                if (!pattern.test(url)) continue;
                detailLinksFound += 1;
                // The count is shared by every page of the run.
                const seenKey = `detail:${url}`;
                if (await globalStore.get(seenKey)) continue;
                const queued = (await globalStore.get('detailCount')) || 0;
                if (queued >= limit) {
                    detailLinksSkipped += 1;
                    continue;
                }
                await globalStore.set(seenKey, true);
                await globalStore.set('detailCount', queued + 1);
                await enqueueRequest({ url, userData: { kind: 'detail' } });
                enqueued.push(url);
            }
        }

        // The next listing page is queued last, after this page has finished
        // counting posting pages: listing pages therefore never run side by
        // side, and the shared count above cannot be raced past its limit.
        nextUrl = findNextUrl();
        if (plan.followPagination && nextUrl && pageNo < (plan.maxListingPages || 1)) {
            await enqueueRequest({ url: nextUrl, userData: { kind: 'listing', pageNo: pageNo + 1 } });
            nextEnqueued = true;
            enqueued.push(nextUrl);
        }
    }

    log.info(
        `${kind} page ${request.url}: ${text.length} characters, ${links.length} links, ` +
            `${enqueued.length} page(s) queued`,
    );

    return {
        url: request.url,
        loadedUrl: window.location.href,
        title: document.title || '',
        text,
        kind,
        pageNo,
        links,
        linksOmitted,
        nextUrl,
        nextEnqueued,
        detailLinksFound,
        detailLinksSkipped,
        enqueued,
    };
}
