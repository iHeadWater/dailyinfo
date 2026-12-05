// MOST (科技部) 通知公告 — private RSSHub route.
//
// Upstream RSSHub has no MOST route (verified against all 9528 route files).
// This lives outside the image: mount the directory UNDER /app and set
// USER_ROUTES_PATH, e.g.
//   -v ./deploy/rsshub-routes:/app/user-routes:ro
//   -e USER_ROUTES_PATH=/app/user-routes
// Mounting elsewhere (e.g. /routes) fails: Node resolves node_modules upward
// from the file, so only a path under /app can see the image's dependencies.
//
// Only external npm packages are importable. The internal `@/utils/*` aliases
// are TypeScript build-time mappings and the compiled dist uses hashed
// filenames, so a private .mjs cannot use them. Available here: cheerio,
// ofetch, iconv-lite. (`got` is NOT installed.)
//
// The namespace must not collide with a built-in one, so it is `dailyinfo`,
// not `gov`.
//
// List markup verified 2026-11-29 against https://www.most.gov.cn/tztg/ :
//   ul.info_list2 > li
//     a[title]            full title (link text can be ellipsized)
//     a[href]             detail URL, sometimes ../kjbgz/... (cross-column)
//     span.date.mhide     YYYY-MM-DD  (also duplicated as .pchide — take one)

import { load } from 'cheerio';
import { ofetch } from 'ofetch';

const LIST_URL = 'https://www.most.gov.cn/tztg/';

export const namespace = {
    name: 'DailyInfo 私有路由',
    url: 'www.most.gov.cn',
    categories: ['government'],
    lang: 'zh-CN',
};

export const routes = [
    {
        path: '/most/tztg',
        name: '通知公告',
        example: '/dailyinfo/most/tztg',
        parameters: {},
        maintainers: ['dailyinfo'],
        handler: async () => {
            const html = await ofetch(LIST_URL, { responseType: 'text' });
            const $ = load(html);

            const items = $('ul.info_list2 > li')
                .toArray()
                .map((element) => {
                    const $item = $(element);
                    const $a = $item.find('a[href]').first();
                    const title = ($a.attr('title') || $a.text()).trim();
                    const href = $a.attr('href');
                    if (!title || !href) {
                        return null;
                    }
                    // Two date spans per row (.mhide / .pchide); first() takes one.
                    const dateText = $item.find('span.date').first().text().trim();
                    return {
                        title,
                        link: new URL(href, LIST_URL).href,
                        ...(dateText && { pubDate: `${dateText}T00:00:00+08:00` }),
                    };
                })
                .filter(Boolean);

            const withBody = await Promise.all(
                items.map(async (item) => {
                    try {
                        const detail = await ofetch(item.link, { responseType: 'text' });
                        const $detail = load(detail);
                        const body =
                            $detail('.text.html-content-fun').html() ||
                            $detail('.details').html() ||
                            $detail('#zoom').html();
                        return { ...item, description: body || item.title };
                    } catch {
                        // A detail page that 404s must not empty the whole feed.
                        return { ...item, description: item.title };
                    }
                })
            );

            return {
                title: '中华人民共和国科学技术部 - 通知公告',
                link: LIST_URL,
                language: 'zh-CN',
                item: withBody,
            };
        },
    },
];