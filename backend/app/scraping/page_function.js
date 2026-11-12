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
// tests/test_page_function.py executes this file in a real browser against
// a context with exactly the documented properties.
async function pageFunction(context) {
    const { request, log } = context;

    // innerText is the text as rendered: hidden elements and the contents of
    // <script>/<style> are left out and block elements become line breaks.
    const body = document.body;
    const text = body ? body.innerText || '' : '';

    log.info(`Captured ${text.length} characters from ${request.url}`);

    return {
        url: request.url,
        loadedUrl: window.location.href,
        title: document.title || '',
        text,
    };
}
